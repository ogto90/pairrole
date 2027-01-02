"""Deterministic parser for CV templates that follow ``pairrole-cv-template v1``.

The tailoring pipeline never lets the model write LaTeX. It addresses the base
CV through *units* extracted here, and the renderer edits the base source by
span replacement. Everything outside the editable spans is copied byte for
byte, so this module also defines what "locked" means.

Contract (see the CV tailoring design):

* preamble before ``\\begin{document}``: locked
* a ``center`` header with ``\\NameStyle{..}``, consecutive ``\\headline{..}``
  lines and the contact line: locked except configured headline lines
* ``\\cvsection{TITLE}`` sections, in a locked order
* ``SUMMARY``: one plain paragraph (editable)
* ``\\roleblock{title}{dates}{employer}{location}{note}`` and
  ``\\projectblock{name}{subtitle}{url}{link text}`` containers, each with an
  optional ``\\context{..}`` / ``\\techline{..}`` and one ``cvitems`` list
* ``\\skillrow{Category}{entry, entry}`` rows
* any other section (certifications, education, languages, ...): locked

CVs that use none of these macros are read by ``cv_common_latex`` into the same
structure; ``parse_cv_template`` picks the reader.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

TEMPLATE_CONTRACT_VERSION = "pairrole-cv-template v1"


class CVTemplateError(ValueError):
    """The base CV cannot be split into editable and locked parts."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__(
            "The base CV cannot be read for tailoring: " + "; ".join(self.problems)
        )


# ---------------------------------------------------------------------------
# Comments


def strip_latex_comments(source: str) -> str:
    """Remove full-line comments and the text of trailing comments.

    A full-line comment (including the guardrails block) is dropped with its
    line ending, which TeX would have ignored anyway. A trailing comment keeps
    its ``%`` so the line ending stays suppressed and the output is
    typographically identical, but the private comment text is gone.
    """

    output: list[str] = []
    for line in source.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        ending = line[len(body):]
        comment_at = _comment_start(body)
        if comment_at is None:
            output.append(line)
        elif not body[:comment_at].strip():
            continue
        else:
            output.append(body[: comment_at + 1] + ending)
    return "".join(output)


def _comment_start(line: str) -> int | None:
    index = 0
    while index < len(line):
        char = line[index]
        if char == "\\":
            index += 2
            continue
        if char == "%":
            return index
        index += 1
    return None


def has_comment_lines(source: str) -> bool:
    """True when a full-line comment or trailing comment text remains."""

    for line in source.splitlines():
        at = _comment_start(line)
        if at is not None and (not line[:at].strip() or line[at + 1:].strip()):
            return True
    return False


# ---------------------------------------------------------------------------
# Brace-aware scanning


def group_end(source: str, start: int, opening: str = "{", closing: str = "}") -> int | None:
    """Return the index after the group opened at ``start``, ignoring escapes."""

    if start >= len(source) or source[start] != opening:
        return None
    depth = 0
    index = start
    while index < len(source):
        char = source[index]
        if char == "\\":
            index += 2
            continue
        if char == "%":
            newline = source.find("\n", index)
            index = len(source) if newline < 0 else newline
            continue
        if char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return None


def _skip_space(source: str, index: int) -> int:
    while index < len(source) and source[index] in " \t\r\n":
        index += 1
    return index


@dataclass(frozen=True)
class Command:
    name: str
    start: int
    end: int
    args: tuple[tuple[int, int], ...]  # inner spans of the brace arguments


def read_command(source: str, start: int, name: str, arg_count: int) -> Command | None:
    """Parse ``\\name{..}{..}`` at ``start`` with exactly ``arg_count`` brace groups."""

    token = "\\" + name
    if not source.startswith(token, start):
        return None
    index = start + len(token)
    if index < len(source) and (source[index].isalpha() or source[index] == "@"):
        return None
    args: list[tuple[int, int]] = []
    for _ in range(arg_count):
        index = _skip_space(source, index)
        end = group_end(source, index)
        if end is None:
            return None
        args.append((index + 1, end - 1))
        index = end
    return Command(name, start, index, tuple(args))


_COMMAND_RE = re.compile(r"\\([A-Za-z@]+)")


def _find_command(source: str, name: str, start: int, end: int) -> int:
    pattern = re.compile(r"\\" + re.escape(name) + r"(?![A-Za-z@])")
    index = start
    while True:
        match = pattern.search(source, index, end)
        if match is None:
            return -1
        if not _is_escaped(source, match.start()) and not _in_comment(source, match.start()):
            return match.start()
        index = match.end()


def _is_escaped(source: str, index: int) -> bool:
    slashes = 0
    position = index - 1
    while position >= 0 and source[position] == "\\":
        slashes += 1
        position -= 1
    return slashes % 2 == 1


def _in_comment(source: str, index: int) -> bool:
    line_start = source.rfind("\n", 0, index) + 1
    at = _comment_start(source[line_start:index])
    return at is not None


# ---------------------------------------------------------------------------
# Plain text


_TEXT_SYMBOLS = {
    "textasciitilde": "~",
    "textasciicircum": "^",
    "textbackslash": "\\",
    "textbar": "|",
    "textendash": "–",
    "textemdash": "—",
    "ldots": "…",
    "dots": "…",
    "sep": " | ",
    "LaTeX": "LaTeX",
    "TeX": "TeX",
}
# Commands whose arguments are layout, not visible text.
_NON_TEXT_COMMANDS = {
    "vspace", "hspace", "vskip", "hskip", "label", "setlength", "addtolength",
    "includegraphics", "color", "fontsize", "linespread", "rule", "raisebox",
    "phantom", "hphantom", "vphantom", "pagestyle", "thispagestyle", "begin", "end",
}


def latex_plain_text(latex: str) -> str:
    """Deterministic visible-text approximation used by guards and the diff.

    ``--`` → ``–``, ``---`` → ``—``, ``\\&`` → ``&``, ``\\sep`` → `` | ``.
    Brace groups are flattened, layout commands dropped, whitespace collapsed.
    """

    return re.sub(r"\s+", " ", _plain(latex)).strip()


def _plain(source: str) -> str:
    output: list[str] = []
    index = 0
    length = len(source)
    while index < length:
        char = source[index]
        if char == "%":
            newline = source.find("\n", index)
            index = length if newline < 0 else newline
            continue
        if char == "\\":
            if index + 1 >= length:
                index += 1
                continue
            next_char = source[index + 1]
            if next_char.isalpha() or next_char == "@":
                match = _COMMAND_RE.match(source, index)
                assert match is not None
                name = match.group(1)
                index = match.end()
                if name in _TEXT_SYMBOLS:
                    output.append(_TEXT_SYMBOLS[name])
                    # Control words swallow the following space; an empty
                    # group terminator (\textasciitilde{}) is dropped.
                    if source.startswith("{}", index):
                        index += 2
                    elif name != "sep":
                        while index < length and source[index] == " ":
                            index += 1
                    continue
                if name in {"href", "hyperref"}:
                    index = _skip_space(source, index)
                    end = group_end(source, index)
                    if end is not None:
                        index = end
                    continue
                if name in {"url", "nolinkurl"}:
                    index = _skip_space(source, index)
                    end = group_end(source, index)
                    if end is not None:
                        output.append(source[index + 1:end - 1])
                        index = end
                    continue
                if name in _NON_TEXT_COMMANDS:
                    index = _skip_args(source, index)
                    output.append(" ")
                    continue
                if name in {"par", "newline", "linebreak", "item", "quad", "qquad"}:
                    output.append(" ")
                    continue
                # Formatting macros: keep their argument text, drop optional args.
                while index < length and source[index] == "[":
                    end = group_end(source, index, "[", "]")
                    if end is None:
                        break
                    index = end
                continue
            if next_char == "\\":
                index += 2
                index = _skip_space(source, index)
                if index < length and source[index] == "[":
                    end = group_end(source, index, "[", "]")
                    if end is not None:
                        index = end
                output.append(" ")
                continue
            if next_char in "&%$#_{}":
                output.append(next_char)
                index += 2
                continue
            # \, \; \! \: \  and other control symbols are spacing.
            output.append(" ")
            index += 2
            continue
        if char in "{}":
            index += 1
            continue
        if char == "~":
            output.append(" ")
            index += 1
            continue
        if char == "$":
            index += 1
            continue
        if source.startswith("---", index):
            output.append("—")
            index += 3
            continue
        if source.startswith("--", index):
            output.append("–")
            index += 2
            continue
        output.append(char)
        index += 1
    return "".join(output)


def _skip_args(source: str, index: int) -> int:
    while True:
        probe = index
        while probe < len(source) and source[probe] == " ":
            probe += 1
        if probe < len(source) and source[probe] == "*":
            probe += 1
        if probe < len(source) and source[probe] in "{[":
            end = group_end(source, probe, source[probe], "}" if source[probe] == "{" else "]")
            if end is None:
                return index
            index = end
            continue
        return index


def slug(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^a-z0-9]+", "-", normalized.casefold()).strip("-")
    return text or "item"


# ---------------------------------------------------------------------------
# Units


@dataclass(frozen=True)
class CVUnit:
    id: str
    section: str
    container: str | None
    kind: str
    text: str
    locked: bool
    start: int
    end: int
    entries: tuple[str, ...] | None = None

    def model_view(self) -> dict[str, object]:
        view: dict[str, object] = {
            "id": self.id,
            "section": self.section,
            "container": self.container,
            "kind": self.kind,
            "text": self.text,
            "locked": self.locked,
        }
        if self.entries is not None:
            view["entries"] = list(self.entries)
        return view


@dataclass(frozen=True)
class Bullet:
    id: str
    head: str  # "\item" plus any optional argument
    start: int  # start of "\item"
    end: int  # end of the bullet text (trailing whitespace excluded)
    text_start: int
    tail: str = ""  # closes a macro bullet such as \resumeItem{...}
    lead: tuple[str, str] | None = None  # bold opening words: (LaTeX, plain text)


@dataclass(frozen=True)
class Container:
    id: str
    kind: str  # "role" or "project"
    name: str  # employer or project name, plain text
    section: str
    items_start: int  # inner start of the cvitems environment
    items_end: int  # inner end of the cvitems environment
    prefix: str
    bullets: tuple[Bullet, ...]
    separators: tuple[str, ...]  # whitespace between consecutive bullets
    suffix: str


@dataclass(frozen=True)
class SkillRow:
    id: str
    category_raw: str
    entries_raw: tuple[str, ...]
    entries: tuple[str, ...]
    start: int
    end: int
    lead: str | None = None  # source around the entries; None: a \skillrow macro
    tail: str = ""


@dataclass(frozen=True)
class SkillsBlock:
    section: str
    start: int
    end: int
    rows: tuple[SkillRow, ...]
    separators: tuple[str, ...]


@dataclass(frozen=True)
class HeadlineLine:
    index: int  # 1-based
    start: int  # outer start of "\headline"
    end: int
    inner_start: int
    inner_end: int
    text: str


@dataclass(frozen=True)
class Section:
    title: str
    start: int  # start of "\cvsection"
    body_start: int
    end: int


@dataclass(frozen=True)
class CVTemplate:
    source: str  # comment-stripped source
    preamble_end: int
    sections: tuple[Section, ...]
    headlines: tuple[HeadlineLine, ...]
    headline_separators: tuple[str, ...]
    summary_span: tuple[int, int] | None
    containers: tuple[Container, ...]
    skills: SkillsBlock | None
    units: tuple[CVUnit, ...]
    contract: str = TEMPLATE_CONTRACT_VERSION
    by_id: dict[str, CVUnit] = field(default_factory=dict, compare=False)

    @property
    def preamble(self) -> str:
        return self.source[: self.preamble_end]

    def container(self, container_id: str) -> Container | None:
        return next((item for item in self.containers if item.id == container_id), None)

    def unit(self, unit_id: str) -> CVUnit | None:
        return self.by_id.get(unit_id)

    def skill_entry_ids(self) -> dict[str, tuple[str, int]]:
        """Map ``skills.rNN.eNN`` ids (trim-only addresses) to (row id, index)."""

        mapping: dict[str, tuple[str, int]] = {}
        for row in self.skills.rows if self.skills else ():
            for position in range(len(row.entries)):
                mapping[f"{row.id}.e{position + 1:02d}"] = (row.id, position)
        return mapping


_SECTION_RE = re.compile(r"\\cvsection(?![A-Za-z@])")
_CONTRACT_MACROS = ("NameStyle", "roleblock", "projectblock", "skillrow")
_DOCUMENT_BEGIN = r"\begin{document}"
_DOCUMENT_END = r"\end{document}"
_ALLOWED_SUMMARY_COMMANDS = {
    "textbf", "textit", "emph", "underline", "textsc", "sep", "&", "textasciitilde",
    "textasciicircum", "textbackslash", "textendash", "textemdash", "ldots", "dots", "par",
}


def parse_cv_template(source: str) -> CVTemplate:
    """Parse a comment-stripped CV into addressable units, or list every problem.

    A CV whose body uses the PairRole macros must follow that contract exactly;
    any other CV goes to the common-layout reader.
    """

    if has_comment_lines(source):
        raise CVTemplateError(["strip LaTeX comments before parsing the template"])
    problems: list[str] = []
    begin = _find_command(source, "begin", 0, len(source))
    while begin >= 0 and not source.startswith(_DOCUMENT_BEGIN, begin):
        begin = _find_command(source, "begin", begin + 1, len(source))
    end_doc = source.rfind(_DOCUMENT_END)
    if begin < 0 or end_doc < 0 or end_doc < begin:
        raise CVTemplateError(["missing \\begin{document} … \\end{document}"])
    preamble_end = begin
    body_start = begin + len(_DOCUMENT_BEGIN)
    if not any(_find_command(source, name, body_start, end_doc) >= 0 for name in _CONTRACT_MACROS):
        from .cv_common_latex import parse_common_latex  # it builds on this module

        return parse_common_latex(source, body_start, end_doc, preamble_end)

    section_starts: list[int] = []
    index = body_start
    while True:
        found = _find_command(source, "cvsection", index, end_doc)
        if found < 0:
            break
        section_starts.append(found)
        index = found + 1
    if not section_starts:
        raise CVTemplateError(["no \\cvsection{…} headings were found"])

    sections: list[Section] = []
    for position, start in enumerate(section_starts):
        command = read_command(source, start, "cvsection", 1)
        if command is None:
            problems.append("a \\cvsection heading has an unbalanced or missing title argument")
            continue
        title = latex_plain_text(source[command.args[0][0]:command.args[0][1]])
        end = section_starts[position + 1] if position + 1 < len(section_starts) else end_doc
        sections.append(Section(title, start, command.end, end))

    headlines, headline_separators = _parse_header(source, body_start, section_starts[0], problems)

    units: list[CVUnit] = []
    name_at = _find_command(source, "NameStyle", body_start, section_starts[0])
    name_command = read_command(source, name_at, "NameStyle", 1) if name_at >= 0 else None
    if name_command is None:
        problems.append("the header has no \\NameStyle{…}")
    else:
        units.append(CVUnit(
            "locked.name", "HEADER", None, "name",
            latex_plain_text(source[name_command.args[0][0]:name_command.args[0][1]]),
            True, name_command.start, name_command.end,
        ))
    for line in headlines:
        units.append(CVUnit(
            f"headline.{line.index}", "HEADER", None, "headline", line.text, True,
            line.inner_start, line.inner_end,
        ))
    contact_start = headlines[-1].end if headlines else (name_command.end if name_command else body_start)
    contact = latex_plain_text(_header_rest(source, contact_start, section_starts[0]))
    if contact:
        units.append(CVUnit("locked.contact", "HEADER", None, "contact", contact, True, contact_start, section_starts[0]))

    summary_span: tuple[int, int] | None = None
    containers: list[Container] = []
    skills: SkillsBlock | None = None
    used_container_ids: set[str] = set()
    for section in sections:
        section_slug = slug(section.title)
        if section.title.casefold() == "summary":
            if summary_span is not None:
                problems.append("more than one SUMMARY section")
                continue
            summary_span = _parse_summary(source, section, problems)
            if summary_span:
                units.append(CVUnit(
                    "summary", section.title, None, "summary",
                    latex_plain_text(source[summary_span[0]:summary_span[1]]), False, *summary_span,
                ))
            continue
        has_roles = _find_command(source, "roleblock", section.body_start, section.end) >= 0
        has_projects = _find_command(source, "projectblock", section.body_start, section.end) >= 0
        has_skills = _find_command(source, "skillrow", section.body_start, section.end) >= 0
        if (has_roles or has_projects) and has_skills:
            problems.append(f"section {section.title} mixes \\skillrow with role or project blocks")
            continue
        if has_roles or has_projects:
            parsed = _parse_containers(source, section, used_container_ids, problems)
            containers.extend(parsed)
            for container in parsed:
                units.extend(_container_units(source, container))
            continue
        if has_skills:
            if skills is not None:
                problems.append("more than one section contains \\skillrow rows")
                continue
            skills = _parse_skills(source, section, problems)
            if skills:
                for row in skills.rows:
                    text = latex_plain_text(row.category_raw) + ": " + ", ".join(row.entries)
                    units.append(CVUnit(
                        row.id, section.title, "skills", "skill_row", text, False,
                        row.start, row.end, row.entries,
                    ))
            continue
        if _find_command(source, "begin", section.body_start, section.end) >= 0 and "cvitems" in source[section.body_start:section.end]:
            problems.append(f"section {section.title} has a cvitems list without a \\roleblock or \\projectblock")
            continue
        units.append(CVUnit(
            f"locked.{section_slug}", section.title, None, "section",
            latex_plain_text(source[section.body_start:section.end]), True,
            section.body_start, section.end,
        ))

    if problems:
        raise CVTemplateError(problems)
    if summary_span is None:
        raise CVTemplateError(["no SUMMARY section was found"])
    if not containers:
        raise CVTemplateError(["no \\roleblock or \\projectblock containers were found"])
    template = CVTemplate(
        source=source,
        preamble_end=preamble_end,
        sections=tuple(sections),
        headlines=tuple(headlines),
        headline_separators=tuple(headline_separators),
        summary_span=summary_span,
        containers=tuple(containers),
        skills=skills,
        units=tuple(units),
    )
    ids = [unit.id for unit in units]
    if len(ids) != len(set(ids)):
        raise CVTemplateError(["the CV produced duplicate unit ids"])
    template.by_id.update({unit.id: unit for unit in units})
    return template


def _parse_header(
    source: str, start: int, end: int, problems: list[str]
) -> tuple[list[HeadlineLine], list[str]]:
    lines: list[HeadlineLine] = []
    index = start
    while True:
        found = _find_command(source, "headline", index, end)
        if found < 0:
            break
        command = read_command(source, found, "headline", 1)
        if command is None:
            problems.append("a \\headline line has an unbalanced argument")
            break
        inner_start, inner_end = command.args[0]
        lines.append(HeadlineLine(
            len(lines) + 1, command.start, command.end, inner_start, inner_end,
            latex_plain_text(source[inner_start:inner_end]),
        ))
        index = command.end
    separators: list[str] = []
    for previous, current in zip(lines, lines[1:], strict=False):
        between = source[previous.end:current.start]
        if between.strip() not in {"", "\\\\"} and not re.fullmatch(r"\s*\\\\(\[[^\]]*\])?\s*", between):
            problems.append("\\headline lines must be consecutive")
        separators.append(between)
    return lines, separators


def _header_rest(source: str, start: int, end: int) -> str:
    return source[start:end]


def _parse_summary(source: str, section: Section, problems: list[str]) -> tuple[int, int] | None:
    body = source[section.body_start:section.end]
    leading = len(body) - len(body.lstrip())
    text = body.strip()
    start = section.body_start + leading
    trailing_par = re.search(r"\\par\s*$", text)
    if trailing_par:
        text = text[: trailing_par.start()].rstrip()
    end = start + len(text)
    if not text:
        problems.append("the SUMMARY section is empty")
        return None
    if text.startswith(("{", "\\begin")) or "\n\n" in text:
        problems.append("the SUMMARY section must be one plain paragraph")
        return None
    unknown = sorted({
        name for name in _COMMAND_RE.findall(text) if name not in _ALLOWED_SUMMARY_COMMANDS
    })
    if unknown:
        problems.append("the SUMMARY paragraph uses unsupported commands: " + ", ".join("\\" + name for name in unknown))
        return None
    return start, end


def _parse_containers(
    source: str, section: Section, used_ids: set[str], problems: list[str]
) -> list[Container]:
    containers: list[Container] = []
    index = _skip_space(source, section.body_start)
    while index < section.end:
        if source.startswith("\\roleblock", index):
            command = read_command(source, index, "roleblock", 5)
            kind, name_arg = "role", 2
        elif source.startswith("\\projectblock", index):
            command = read_command(source, index, "projectblock", 4)
            kind, name_arg = "project", 0
        else:
            snippet = latex_plain_text(source[index:index + 40]) or source[index:index + 20].strip()
            problems.append(f"section {section.title} has unsupported content near “{snippet[:30]}”")
            return containers
        if command is None:
            problems.append(f"a \\{'roleblock' if kind == 'role' else 'projectblock'} in {section.title} has the wrong number of arguments")
            return containers
        name = latex_plain_text(source[command.args[name_arg][0]:command.args[name_arg][1]])
        base_id = f"{kind}.{slug(name)}"
        container_id = base_id
        suffix = 2
        while container_id in used_ids:
            container_id = f"{base_id}-{suffix}"
            suffix += 1
        used_ids.add(container_id)
        index = _skip_space(source, command.end)
        line_command = "context" if kind == "role" else "techline"
        if source.startswith("\\" + line_command, index):
            extra = read_command(source, index, line_command, 1)
            if extra is None:
                problems.append(f"\\{line_command} after {name} has an unbalanced argument")
                return containers
            index = _skip_space(source, extra.end)
        begin_items = "\\begin{cvitems}"
        if not source.startswith(begin_items, index):
            problems.append(f"{name} is not followed by a \\begin{{cvitems}} list")
            return containers
        inner_start = index + len(begin_items)
        end_items = _find_command(source, "end", inner_start, section.end)
        while end_items >= 0 and not source.startswith("\\end{cvitems}", end_items):
            end_items = _find_command(source, "end", end_items + 1, section.end)
        if end_items < 0:
            problems.append(f"the cvitems list of {name} is not closed")
            return containers
        container = _parse_items(source, container_id, kind, name, section.title, inner_start, end_items, problems)
        if container is not None:
            containers.append(container)
        index = _skip_space(source, end_items + len("\\end{cvitems}"))
    return containers


def _parse_items(
    source: str, container_id: str, kind: str, name: str, section: str,
    inner_start: int, inner_end: int, problems: list[str],
) -> Container | None:
    starts: list[int] = []
    index = inner_start
    while True:
        found = _find_command(source, "item", index, inner_end)
        if found < 0:
            break
        starts.append(found)
        index = found + 1
    if not starts:
        problems.append(f"{name} has no bullets")
        return None
    if source[inner_start:starts[0]].strip():
        problems.append(f"{name} has text before its first \\item")
        return None
    for nested in ("begin", "end"):
        if _find_command(source, nested, inner_start, inner_end) >= 0:
            problems.append(f"{name} has a nested environment inside its bullets")
            return None
    bullets: list[Bullet] = []
    separators: list[str] = []
    for position, start in enumerate(starts):
        limit = starts[position + 1] if position + 1 < len(starts) else inner_end
        raw = source[start:limit]
        end = start + len(raw.rstrip())
        head_end = start + len("\\item")
        if head_end < len(source) and source[head_end] == "[":
            bracket = group_end(source, head_end, "[", "]")
            if bracket is not None:
                head_end = bracket
        text_start = _skip_space(source, head_end)
        bullets.append(Bullet(
            f"{container_id}.b{position + 1:02d}", source[start:head_end], start, end, text_start,
        ))
        if position + 1 < len(starts):
            separators.append(source[end:limit])
    return Container(
        id=container_id, kind=kind, name=name, section=section,
        items_start=inner_start, items_end=inner_end,
        prefix=source[inner_start:starts[0]],
        bullets=tuple(bullets), separators=tuple(separators),
        suffix=source[bullets[-1].end:inner_end],
    )


def _container_units(source: str, container: Container) -> list[CVUnit]:
    units: list[CVUnit] = []
    header_end = container.items_start
    # The header unit covers the block command and any context/tech line.
    header_start = source.rfind("\\roleblock" if container.kind == "role" else "\\projectblock", 0, header_end)
    context_name = "context" if container.kind == "role" else "techline"
    context_at = _find_command(source, context_name, header_start, header_end)
    block_end = context_at if context_at >= 0 else header_end - len("\\begin{cvitems}")
    units.append(CVUnit(
        container.id, container.section, container.id, container.kind,
        _block_text(source[header_start:block_end], container.kind), True, header_start, block_end,
    ))
    if context_at >= 0:
        command = read_command(source, context_at, context_name, 1)
        if command is not None:
            suffix = "context" if container.kind == "role" else "tech"
            units.append(CVUnit(
                f"{container.id}.{suffix}", container.section, container.id, suffix,
                latex_plain_text(source[command.args[0][0]:command.args[0][1]]), True,
                command.start, command.end,
            ))
    for bullet in container.bullets:
        units.append(CVUnit(
            bullet.id, container.section, container.id, "bullet",
            latex_plain_text(source[bullet.text_start:bullet.end]), False, bullet.start, bullet.end,
        ))
    return units


def _block_text(raw: str, kind: str) -> str:
    command = read_command(raw, 0, "roleblock" if kind == "role" else "projectblock", 5 if kind == "role" else 4)
    if command is None:
        return latex_plain_text(raw)
    parts = [latex_plain_text(raw[start:end]) for start, end in command.args]
    if kind == "role":
        title, dates, employer, location, note = parts
        text = f"{title} — {employer}, {location} ({dates})"
        return f"{text}; {note}" if note else text
    name, subtitle, _url, _link = parts
    return f"{name} — {subtitle}" if subtitle else name


def _parse_skills(source: str, section: Section, problems: list[str]) -> SkillsBlock | None:
    rows: list[SkillRow] = []
    separators: list[str] = []
    index = section.body_start
    previous_end: int | None = None
    while True:
        found = _find_command(source, "skillrow", index, section.end)
        if found < 0:
            break
        command = read_command(source, found, "skillrow", 2)
        if command is None:
            problems.append("a \\skillrow has the wrong number of arguments")
            return None
        if previous_end is not None:
            between = source[previous_end:found]
            if between.strip():
                problems.append(f"section {section.title} has content between \\skillrow rows")
                return None
            separators.append(between)
        category = source[command.args[0][0]:command.args[0][1]]
        raw_entries = tuple(entry.strip() for entry in split_depth0(source[command.args[1][0]:command.args[1][1]]))
        if any(not entry for entry in raw_entries):
            problems.append(f"the skill row {latex_plain_text(category)} has an empty entry")
            return None
        rows.append(SkillRow(
            f"skills.r{len(rows) + 1:02d}", category, raw_entries,
            tuple(latex_plain_text(entry) for entry in raw_entries), command.start, command.end,
        ))
        previous_end = command.end
        index = command.end
    if not rows:
        return None
    for row in rows:
        if len(set(row.entries)) != len(row.entries):
            problems.append(f"the skill row {latex_plain_text(row.category_raw)} repeats an entry")
            return None
    return SkillsBlock(section.title, rows[0].start, rows[-1].end, tuple(rows), tuple(separators))


def split_depth0(raw: str) -> list[str]:
    """Split skill entries on commas outside braces and parentheses."""

    parts: list[str] = []
    depth = 0
    current: list[str] = []
    index = 0
    while index < len(raw):
        char = raw[index]
        if char == "\\" and index + 1 < len(raw):
            current.append(raw[index:index + 2])
            index += 2
            continue
        if char in "{(":
            depth += 1
        elif char in "})":
            depth = max(depth - 1, 0)
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
        index += 1
    parts.append("".join(current))
    return parts


def document_plain_text(template: CVTemplate) -> str:
    """Visible text of the document body, for whole-document guards."""

    return latex_plain_text(template.source[template.preamble_end:])


def section_plain_texts(template: CVTemplate) -> list[tuple[str, str]]:
    """Visible text per section, with the header as ``HEADER``."""

    body = template.source[template.preamble_end + len(_DOCUMENT_BEGIN):template.sections[0].start]
    result = [("HEADER", latex_plain_text(body))]
    for section in template.sections:
        result.append((section.title, latex_plain_text(template.source[section.body_start:section.end])))
    return result


def locked_skeleton(template: CVTemplate, *, headline_region_editable: bool, editable_headlines: set[int]) -> str:
    """The source with every editable region replaced by a placeholder.

    Two renderings of the same base have equal skeletons exactly when nothing
    outside the editable regions changed, which is guard G2.
    """

    regions: list[tuple[int, int, str]] = []
    if template.headlines and headline_region_editable:
        regions.append((template.headlines[0].start, template.headlines[-1].end, "\x00headlines\x00"))
    else:
        for line in template.headlines:
            if line.index in editable_headlines:
                regions.append((line.inner_start, line.inner_end, f"\x00headline.{line.index}\x00"))
    if template.summary_span:
        regions.append((*template.summary_span, "\x00summary\x00"))
    for container in template.containers:
        regions.append((container.items_start, container.items_end, f"\x00{container.id}\x00"))
    if template.skills:
        regions.append((template.skills.start, template.skills.end, "\x00skills\x00"))
    value = template.source
    for start, end, marker in sorted(regions, reverse=True):
        value = value[:start] + marker + value[end:]
    return value
