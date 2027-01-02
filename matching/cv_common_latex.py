"""Deterministic reader for common LaTeX CV layouts (``common-latex v1``).

CVs that do not use the PairRole template macros are read here into the same
``CVTemplate`` structure, so every guard, limit and renderer rule applies to
them unchanged. No model is involved.

The reader only marks as editable what it recognizes with confidence:

* bullets: ``\\item`` lists and ``\\resumeItem``-style macros that follow a role
  or project heading, outside sections such as education or languages
* the summary: one plain paragraph in a summary section or above the first section
* skill rows: ``Category: entry, entry`` lines in a skills section

Anything else is locked and copied byte for byte. A section it cannot map is
therefore left as it is, never guessed at.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .cv_template import (
    Bullet,
    Container,
    CVTemplate,
    CVTemplateError,
    CVUnit,
    Section,
    SkillRow,
    SkillsBlock,
    _find_command,
    _is_escaped,
    _skip_space,
    group_end,
    latex_plain_text,
    slug,
    split_depth0,
)

COMMON_LATEX_CONTRACT = "common-latex v1"

# Section titles, English and German.
_SUMMARY_TITLE = re.compile(r"\b(summary|profile|about( me)?|objective|profil|kurzprofil|über mich|zusammenfassung)\b", re.I)
_SKILLS_TITLE = re.compile(r"skill|competenc|expertise|technolog|tools|kenntnisse|kompetenz|fähigkeit", re.I)
_LOCKED_TITLE = re.compile(
    r"educat|certif|licen[sc]e|language|publication|reference|award|honou?r|interest|hobb|course|training|patent"
    r"|ausbildung|bildung|studium|zertifi|sprach|publikation|referenz|auszeichnung|interessen|weiterbildung", re.I,
)
_ROLE_TITLE = re.compile(r"experience|employment|work|career|history|position|erfahrung|werdegang|laufbahn|tätigkeit", re.I)

_HEADING = re.compile(r"\\(?:(?:section|cvsection)(?![A-Za-z@])\*?|begin\{rSection\})")
_ENV = re.compile(r"\\(begin|end)\s*\{([A-Za-z*@]+)\}")
_ITEM_MACRO = re.compile(r"\\(resumeItem|resumeSubItem|cvlistitem)(?![A-Za-z@])")
_NOT_LISTS = {"description", "thebibliography", "tabular", "tabularx", "tabular*", "document"}
# Entry heading macro -> brace arguments to read.
_ENTRY_ARGS = {
    "cventry": 4, "cvevent": 4, "resumeSubheading": 4, "resumeSubSubheading": 2, "resumeProjectHeading": 2,
    "subsection": 1, "subsubsection": 1, "cvsubsection": 1,
}
_ENTRY = re.compile(r"\\(" + "|".join(_ENTRY_ARGS) + r")(?![A-Za-z@])")
_YEAR = re.compile(r"\b(19|20)\d{2}\b")
_BREAK = re.compile(r"\\\\(?:\s*\[[^\]]*\])?|\\(?:par|newline|linebreak|hfill|dotfill|quad|qquad|item|medskip|smallskip|bigskip)(?![A-Za-z@])|(?<!\\)&")
_LAYOUT_ARG = r"\\(?:vspace|hspace|setlength|addtolength|needspace|fontsize|linespread)\*?\s*(?:\{[^{}]*\}\s*)+"
_LAYOUT = re.compile(
    r"(?:" + _LAYOUT_ARG + r"|\\(?:tiny|scriptsize|footnotesize|small|normalsize|large|noindent|centering|raggedright|justifying"
    r"|medskip|smallskip|bigskip|selectfont)(?![A-Za-z@])(?!\s*\{)|\s)+"
)
_TRAILING_LAYOUT = re.compile(r"(?:" + _LAYOUT_ARG + r"|\\(?:par|medskip|smallskip|bigskip|newline)(?![A-Za-z@])|\\\\(?:\[[^\]]*\])?|\s)+\Z")
_ROW_BREAK = re.compile(r"(?:\\\\(?:\[[^\]]*\])?|\\(?:par|newline)(?![A-Za-z@])|" + _LAYOUT_ARG + r"|\s)+")
_PROSE_COMMANDS = {
    "textbf", "textit", "emph", "underline", "textsc", "textasciitilde", "textasciicircum",
    "textbackslash", "textendash", "textemdash", "ldots", "dots",
}
_MIN_HEADER_SUMMARY_WORDS = 10


@dataclass(frozen=True)
class _List:
    """A flat bullet list: an environment body or a run of item macros."""

    start: int  # outer start, where the heading text ends
    end: int  # outer end
    items_start: int
    items_end: int
    bullets: tuple[tuple[str, str, int, int, int], ...]  # head, tail, start, end, text_start
    nested: bool
    args: tuple[str, ...]  # environment arguments, e.g. rSubsection{Employer}{dates}


def parse_common_latex(source: str, body_start: int, end_doc: int, preamble_end: int) -> CVTemplate:
    """Read a comment-stripped CV. Raises CVTemplateError when nothing can be tailored."""

    if re.search(r"\\iffalse(?![A-Za-z@])", source[body_start:end_doc]):
        raise CVTemplateError(["the document hides text with \\iffalse; remove that text so it is not read as part of the CV"])
    sections = _sections(source, body_start, end_doc)
    if not sections:
        raise CVTemplateError(["no \\section{…} or \\cvsection{…} headings were found"])

    header = (body_start, sections[0].start)
    units: list[CVUnit] = []
    contact = _heading_text(source[slice(*header)])
    if contact:
        units.append(CVUnit("locked.contact", "HEADER", None, "contact", contact, True, *header))

    summary_section = next((item for item in sections if _SUMMARY_TITLE.search(item.title)), None)
    summary_span = _prose_span(source, summary_section.body_start, summary_section.end) if summary_section else _header_summary(source, *header)
    if summary_span:
        units.append(CVUnit(
            "summary", summary_section.title if summary_section else "HEADER", None, "summary",
            latex_plain_text(source[slice(*summary_span)]), False, *summary_span,
        ))

    containers: list[Container] = []
    skills: SkillsBlock | None = None
    used: set[str] = set()
    for section in sections:
        if section is summary_section and summary_span:
            continue
        if skills is None and _SKILLS_TITLE.search(section.title) and not _ROLE_TITLE.search(section.title):
            skills = _skills(source, section)
            if skills:
                units += [
                    CVUnit(row.id, section.title, "skills", "skill_row", f"{_category(row.category_raw)}: {', '.join(row.entries)}",
                           False, row.start, row.end, row.entries)
                    for row in skills.rows
                ]
                continue
        found: list[tuple[Container, CVUnit]] = []
        if not (_LOCKED_TITLE.search(section.title) or _SKILLS_TITLE.search(section.title) or section is summary_section):
            found = _containers(source, section, used)
        for container, heading in found:
            containers.append(container)
            units.append(heading)
            units += [
                CVUnit(bullet.id, section.title, container.id, "bullet",
                       latex_plain_text(source[bullet.text_start:bullet.end]), False, bullet.start, bullet.end)
                for bullet in container.bullets
            ]
        if not found:
            units.append(CVUnit(
                _unique(f"locked.{slug(section.title)}", used), section.title, None, "section",
                _heading_text(source[section.body_start:section.end]), True, section.body_start, section.end,
            ))

    if not containers:
        raise CVTemplateError([
            "no bullet lists were found under a role or project heading; tailoring needs \\item bullets "
            "(or \\resumeItem) in an experience or projects section"
        ])
    template = CVTemplate(
        source=source, preamble_end=preamble_end, sections=tuple(sections), headlines=(), headline_separators=(),
        summary_span=summary_span, containers=tuple(containers), skills=skills, units=tuple(units),
        contract=COMMON_LATEX_CONTRACT,
    )
    template.by_id.update({unit.id: unit for unit in units})
    return template


# ---------------------------------------------------------------------------
# Structure


def _sections(source: str, start: int, end: int) -> list[Section]:
    heads: list[tuple[int, int, str]] = []
    for match in _HEADING.finditer(source, start, end):
        if _is_escaped(source, match.start()):
            continue
        title = _args(source, match.end(), 1, end)
        if title:
            heads.append((match.start(), title[0][1] + 1, latex_plain_text(source[slice(*title[0])])))
    return [
        Section(title or f"Section {index + 1}", at, body, heads[index + 1][0] if index + 1 < len(heads) else end)
        for index, (at, body, title) in enumerate(heads)
    ]


def _args(source: str, index: int, count: int, limit: int) -> list[tuple[int, int]] | None:
    """Inner spans of ``count`` brace groups, skipping a star and optional arguments."""

    if source.startswith("*", index):
        index += 1
    spans: list[tuple[int, int]] = []
    while len(spans) < count:
        index = _skip_space(source, index)
        if source.startswith("[", index):
            close = group_end(source, index, "[", "]")
            if close is None:
                return None
            index = close
            continue
        close = group_end(source, index)
        if close is None or close > limit:
            return None
        spans.append((index + 1, close - 1))
        index = close
    return spans


def _unique(base: str, used: set[str]) -> str:
    value, number = base, 2
    while value in used:
        value, number = f"{base}-{number}", number + 1
    used.add(value)
    return value


def _balanced(raw: str) -> bool:
    return group_end("{" + raw + "}", 0) == len(raw) + 2


def _heading_text(raw: str) -> str:
    """Visible text with layout breaks and argument boundaries kept apart."""

    raw = re.sub(_LAYOUT_ARG, " ", raw)
    raw = re.sub(r"\}\s*(?:\[[^\]]*\])?\s*\{", "} {", raw)
    parts = [latex_plain_text(part) for part in re.split(r"\x00", _BREAK.sub("\x00", raw))]
    return " · ".join(part for part in parts if part)


def _lists(source: str, start: int, end: int) -> list[_List]:
    found: list[_List] = []
    stack: list[tuple[str, int, int, bool]] = []  # name, outer start, inner start, has child
    for match in _ENV.finditer(source, start, end):
        if _is_escaped(source, match.start()):
            continue
        if match.group(1) == "begin":
            if stack:
                stack[-1] = (*stack[-1][:3], True)
            stack.append((match.group(2), match.start(), match.end(), False))
            continue
        if not stack or stack[-1][0] != match.group(2):
            continue  # closes something opened outside this section
        name, outer, inner, has_child = stack.pop()
        if has_child or name in _NOT_LISTS:
            continue
        args: list[str] = []
        while True:  # optional and brace arguments before the first item
            at = _skip_space(source, inner)
            close = group_end(source, at, "[", "]") if source.startswith("[", at) else group_end(source, at)
            if close is None or close > match.start():
                break
            if source[at] == "{":
                args.append(latex_plain_text(source[at + 1:close - 1]))
            inner = close
        bullets = _env_bullets(source, inner, match.start())
        if bullets:
            nested = any(parent[0] not in _NOT_LISTS and _find_command(source, "item", parent[2], outer) >= 0 for parent in stack)
            found.append(_List(outer, match.end(), inner, match.start(), bullets, nested, tuple(args)))
    found += _macro_lists(source, start, end)
    return sorted(found, key=lambda item: item.start)


def _env_bullets(source: str, start: int, end: int) -> tuple[tuple[str, str, int, int, int], ...]:
    starts: list[int] = []
    index = start
    while (at := _find_command(source, "item", index, end)) >= 0:
        starts.append(at)
        index = at + 1
    if not starts or _LAYOUT.sub("", source[start:starts[0]]).strip():
        return ()
    bullets = []
    for at, limit in zip(starts, [*starts[1:], end], strict=True):
        stop = at + len(source[at:limit].rstrip())
        head = at + len("\\item")
        if source.startswith("[", head) and (close := group_end(source, head, "[", "]")):
            head = close
        text = _skip_space(source, head)
        if text >= stop or not _balanced(source[at:stop]):
            return ()
        bullets.append((source[at:head], "", at, stop, text))
    return tuple(bullets)


def _macro_lists(source: str, start: int, end: int) -> list[_List]:
    runs: list[list[tuple[str, str, int, int, int]]] = []
    for match in _ITEM_MACRO.finditer(source, start, end):
        declared = re.search(r"\\(?:re)?newcommand\*?\s*\{?\\" + match.group(1) + r"\}?\s*\[(\d)\]", source)
        spans = _args(source, match.end(), int(declared.group(1)) if declared else 1, end)
        if not spans:
            continue
        text, stop = spans[-1]
        bullet = (source[match.start():text], "}", match.start(), stop + 1, text)
        if runs and not source[runs[-1][-1][3]:match.start()].strip():
            runs[-1].append(bullet)
        else:
            runs.append([bullet])
    return [_List(run[0][2], run[-1][3], run[0][2], run[-1][3], tuple(run), False, ()) for run in runs]


def _containers(source: str, section: Section, used: set[str]) -> list[tuple[Container, CVUnit]]:
    kind = "role" if _ROLE_TITLE.search(section.title) else "project"
    result: list[tuple[Container, CVUnit]] = []
    boundary = section.body_start
    previous = ""
    for found in _lists(source, section.body_start, section.end):
        at, name, text = _heading(source, boundary, found)
        region = source[boundary:found.start]
        boundary = found.end
        if found.nested and not _entry_item(region):
            continue  # sub-bullets of an ordinary bullet stay locked with it
        name = name or previous or section.title
        previous = name
        container_id = _unique(f"{kind}.{slug(name)}", used)
        bullets = []
        for position, (head, tail, start, end, text_start) in enumerate(found.bullets, 1):
            bold = re.match(r"\\textbf\{([^{}]*)\}", source[text_start:end])
            bullets.append(Bullet(
                f"{container_id}.b{position:02d}", head, start, end, text_start, tail,
                (bold.group(0), latex_plain_text(bold.group(1))) if bold else None,
            ))
        container = Container(
            id=container_id, kind=kind, name=name, section=section.title,
            items_start=found.items_start, items_end=found.items_end,
            prefix=source[found.items_start:bullets[0].start], bullets=tuple(bullets),
            separators=tuple(source[a.end:b.start] for a, b in zip(bullets, bullets[1:], strict=False)),
            suffix=source[bullets[-1].end:found.items_end],
        )
        result.append((container, CVUnit(container_id, section.title, container_id, kind, text or name, True, at, found.start)))
    return result


def _entry_item(region: str) -> bool:
    """Whether the item that opens a nested list is a role or project heading."""

    item = re.split(r"\\item(?![A-Za-z@])", region)[-1]
    if _ENTRY.search(item):
        return True
    return bool(re.search(r"\\textbf(?![A-Za-z@])", item) and (re.search(r"\\hfill(?![A-Za-z@])", item) or _YEAR.search(item)))


def _heading(source: str, start: int, found: _List) -> tuple[int, str, str]:
    """Where the heading above a list starts, its role or project name, and its text."""

    if found.args:
        return found.start, _first_part(found.args[0]), " · ".join(arg for arg in found.args if arg)
    entries = [match for match in _ENTRY.finditer(source, start, found.start) if not _is_escaped(source, match.start())]
    for match in reversed(entries):
        macro = match.group(1)
        spans = _args(source, match.end(), _ENTRY_ARGS[macro], found.start)
        if not spans:
            continue
        args = [latex_plain_text(source[slice(*span)]) for span in spans]
        if macro == "cventry":
            # moderncv: dates, title, employer, city. awesome-cv: title, employer, city, dates.
            name = args[2] if _YEAR.search(args[0]) else args[1]
        elif macro == "cvevent":
            name = args[1]
        elif macro == "resumeSubheading":
            # Title, dates, employer, city; or employer, city, title, dates.
            name = args[2] if _YEAR.search(args[1]) else args[0]
        else:
            name = args[0]
        rest = _heading_text(source[spans[-1][1] + 1:found.start])
        text = " · ".join(part for part in [*args, rest] if part)
        return match.start(), _first_part(name or next((arg for arg in args if arg), "")), text
    chunks = [part for part in re.split(r"\n\s*\n", source[start:found.start]) if _heading_text(part)]
    if not chunks:
        return start, "", ""
    text = _heading_text(chunks[-1])
    return source.rindex(chunks[-1], start, found.start), _first_part(text), text


def _first_part(text: str) -> str:
    return re.split(r"\s+[—–|·•-]\s+|\s*\|\s*", text.strip(" ·|•—–-"), maxsplit=1)[0].strip(" ,:;")[:80]


# ---------------------------------------------------------------------------
# Summary


def _header_summary(source: str, start: int, end: int) -> tuple[int, int] | None:
    """A last paragraph of prose above the first section."""

    offset = max((match.end() for match in re.finditer(r"\n\s*\n", source[start:end].rstrip())), default=0)
    for at in (start + offset, *(match.start() for match in re.finditer(r"\\(?:small|normalsize)\s*\{", source[start:end]))):
        at = at if at >= start else start + at
        span = _prose_span(source, at, end)
        if span:
            text = latex_plain_text(source[slice(*span)])
            words = re.findall(r"[^\W\d_][\w'’-]*", text)
            # Contact lines are mostly names; prose is not, in German either.
            if len(words) >= _MIN_HEADER_SUMMARY_WORDS and "@" not in text and 3 * sum(word[0].islower() for word in words) >= len(words):
                return span
    return None


def _prose_span(source: str, start: int, end: int) -> tuple[int, int] | None:
    """The one plain paragraph between two offsets, inside any layout wrapper."""

    while True:
        leading = _LAYOUT.match(source, start, end)
        start = leading.end() if leading else start
        trailing = _TRAILING_LAYOUT.search(source[start:end])
        end = start + trailing.start() if trailing else end
        if start >= end:
            return None
        environment = re.match(r"\\begin\{([A-Za-z*]+)\}(?:\[[^\]]*\])?", source[start:end])
        closing = f"\\end{{{environment.group(1)}}}" if environment else ""
        if environment and source[start:end].endswith(closing):
            start, end = start + environment.end(), end - len(closing)
            item = re.match(r"\s*\\item(?![A-Za-z@])", source[start:end])
            start += item.end() if item else 0
            continue
        if wrapper := re.match(r"\\(?:small|normalsize|footnotesize|large|textit|emph|cvparagraph)\s*(?=\{)|\\cvitem\s*\{\s*\}\s*(?=\{)|(?=\{)", source[start:end]):
            if group_end(source, start + wrapper.end()) == end:
                start, end = start + wrapper.end() + 1, end - 1
                continue
        break
    raw = source[start:end]
    commands = set(re.findall(r"\\([A-Za-z@]+)", raw))
    if re.search(r"\n\s*\n|\\\\", raw) or not commands <= _PROSE_COMMANDS or not _balanced(raw) or len(latex_plain_text(raw)) < 20:
        return None
    return start, end


# ---------------------------------------------------------------------------
# Skills


def _category(raw: str) -> str:
    return latex_plain_text(raw).strip(" :")


def _skills(source: str, section: Section) -> SkillsBlock | None:
    """Rows of ``Category: entry, entry``, or None to leave the section locked."""

    spans = _macro_rows(source, section) or _bold_rows(source, section)
    if not spans:
        return None
    rows: list[SkillRow] = []
    for start, end, category, entries_start, entries_end in spans:
        raw = source[entries_start:entries_end]
        kept = raw.rstrip()
        if kept.endswith(".") and not kept.endswith((" etc.", "..")):
            kept = kept[:-1]
        entries = tuple(part.strip() for part in split_depth0(kept))
        texts = tuple(latex_plain_text(part) for part in entries)
        # "a, b, and c", "a, b, etc." and full sentences read wrong in another order.
        prose = any(re.match(r"(and|or|und|oder)\s|[&]", text) or text.endswith(".") for text in texts) or re.search(r"\.\s+[A-Z]", kept)
        if prose or not all(texts) or len(set(texts)) != len(texts) or not all(_balanced(part) for part in entries):
            entries, texts = (kept,), (latex_plain_text(kept),)
        if not _category(category) or not texts[0] or not _balanced(source[start:end]):
            return None
        rows.append(SkillRow(
            f"skills.r{len(rows) + 1:02d}", category, entries, texts, start, end,
            source[start:entries_start], source[entries_start + len(kept):end],
        ))
    separators = tuple(source[a.end:b.start] for a, b in zip(rows, rows[1:], strict=False))
    if any(not _ROW_BREAK.fullmatch(separator) for separator in separators) or len({_category(row.category_raw) for row in rows}) != len(rows):
        return None
    return SkillsBlock(section.title, rows[0].start, rows[-1].end, tuple(rows), separators)


def _macro_rows(source: str, section: Section) -> list[tuple[int, int, str, int, int]]:
    rows = []
    for match in re.finditer(r"\\(?:cvitem|cvskill)(?![A-Za-z@])", source[section.body_start:section.end]):
        at = section.body_start + match.start()
        spans = _args(source, section.body_start + match.end(), 2, section.end)
        if spans:
            rows.append((at, spans[1][1] + 1, source[slice(*spans[0])], *spans[1]))
    return rows


def _bold_rows(source: str, section: Section) -> list[tuple[int, int, str, int, int]]:
    rows = []
    index, limit = section.body_start, section.end
    while (at := _find_command(source, "textbf", index, limit)) >= 0:
        spans = _args(source, at + len("\\textbf"), 1, limit)
        if not spans:
            return []
        after = spans[0][1] + 1
        stop = _row_end(source, after, limit)
        raw = source[after:stop]
        grouped = re.match(r"\s*\{\s*:?\s*", raw)
        if grouped and group_end(source, after + raw.index("{")) == stop:
            first, last = after + grouped.end(), stop - 1
        else:
            lead = re.match(r"\s*(?::|--?-?|–|—)?\s*", raw)
            first, last = after + (lead.end() if lead else 0), stop
        rows.append((at, stop, source[slice(*spans[0])], first, last))
        index = stop
    # Each row owns its \item only when every row has one.
    starts = [re.search(r"\\item\s*\Z", source[section.body_start:row[0]]) for row in rows]
    if rows and all(starts):
        rows = [(section.body_start + match.start(), *row[1:]) for match, row in zip(starts, rows, strict=True) if match]
    return rows


def _row_end(source: str, index: int, limit: int) -> int:
    start, depth = index, 0
    while index < limit:
        char = source[index]
        if depth == 0 and (char == "}" or re.match(r"\\\\|\\(?:par|newline|item|end|begin)(?![A-Za-z@])|\n\s*\n", source[index:index + 200])):
            break
        if char == "\\":
            index += 2
            continue
        depth += {"{": 1, "}": -1}.get(char, 0)
        index += 1
    return start + len(source[start:min(index, limit)].rstrip())
