"""Deterministic renderer: apply a validated plan to the stripped base LaTeX.

Only editable spans are replaced; everything else is copied from the base, so
the preamble, header, role headers and locked sections stay byte-identical.
All model text is plain text and is escaped here.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .cv_template import Bullet, Container, CVTemplate
from .tailoring_guardrails import TailoringGuardrails, bank_container
from .tailoring_plan import TailoringPlan

RENDERER_VERSION = "tailoring_renderer_v1"

_ESCAPES = {
    "\\": r"\textbackslash{}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
    # Typographic punctuation as plain TeX. lualatex with the template's T1
    # Type 1 fonts has no glyph for these code points and silently drops them
    # ("2–3 sessions" printed as "23 sessions"); the ligatures print under
    # both engines, and latex_plain_text reads them back as the same characters.
    "\u2013": "--",
    "\u2014": "---",
    "\u2018": "`",
    "\u2019": "'",
    "\u201c": "``",
    "\u201d": "''",
    "\u2026": r"\ldots{}",
    "\u00a0": "~",
    "\u2011": "-",
    "\u2212": "-",
}


def escape_latex(text: str) -> str:
    """Escape TeX specials and write typographic punctuation as TeX ligatures."""

    return "".join(_ESCAPES.get(char, char) for char in text)


def escape_headline(text: str) -> str:
    return "\\sep ".join(escape_latex(part.strip()) for part in text.split(" | "))


@dataclass
class ResolvedPlan:
    """Final per-container content after applying a plan and any trims."""

    headline_lines: list[str] | None  # replacement for every line (alternative headline)
    headline_edits: dict[int, str]
    summary: str | None
    bullets: dict[str, list[tuple[str, str | None]]]  # container -> [(id, new text or None = keep raw)]
    skill_rows: list[tuple[str, list[int]]] | None  # [(row id, entry indexes in order)]
    changed_containers: set[str] = field(default_factory=set)


def resolve_plan(
    plan: TailoringPlan,
    template: CVTemplate,
    guardrails: TailoringGuardrails,
    *,
    trims: tuple[str, ...] = (),
) -> ResolvedPlan:
    """Compute the final content. Assumes the plan already passed guard G1."""

    trimmed = set(trims)
    alt_headlines = {item.id: item for item in guardrails.alt_headline}
    alt_summaries = {item.id: item for item in guardrails.alt_summary}
    bank_text = {item.id: item.text for item in guardrails.bank}
    containers = bank_container(guardrails, template)

    headline_lines = list(alt_headlines[plan.alt_headline_id].lines) if plan.alt_headline_id else None
    headline_edits: dict[int, str] = {}
    summary = alt_summaries[plan.alt_summary_id].text if plan.alt_summary_id else None
    rewrites: dict[str, str] = {}
    removed: set[str] = set(trimmed)
    for edit in plan.edits:
        if edit.action == "remove":
            removed.add(edit.unit_id)
        elif edit.unit_id == "summary":
            summary = edit.new_text
        elif edit.unit_id.startswith("headline."):
            headline_edits[int(edit.unit_id.split(".")[1])] = edit.new_text or ""
        else:
            rewrites[edit.unit_id] = edit.new_text or ""

    inserted: dict[str, list[tuple[str, str]]] = {}
    for insertion in plan.insertions:
        if insertion.bank_id in trimmed:
            continue
        text = insertion.new_text if insertion.new_text else bank_text[insertion.bank_id]
        inserted.setdefault(containers[insertion.bank_id], []).append((insertion.bank_id, text))

    orders = {order.container_id: order.unit_ids for order in plan.orders}
    bullets: dict[str, list[tuple[str, str | None]]] = {}
    changed: set[str] = set()
    for container in template.containers:
        base_ids = [bullet.id for bullet in container.bullets]
        new_text = {bullet_id: rewrites.get(bullet_id) for bullet_id in base_ids}
        new_text.update(dict(inserted.get(container.id, [])))
        sequence = orders.get(container.id) or [
            *base_ids, *(bank_id for bank_id, _ in inserted.get(container.id, []))
        ]
        final = [(unit_id, new_text.get(unit_id)) for unit_id in sequence if unit_id not in removed]
        bullets[container.id] = final
        if [unit_id for unit_id, _ in final] != base_ids or any(text is not None for _, text in final):
            changed.add(container.id)

    skill_rows: list[tuple[str, list[int]]] | None = None
    if template.skills:
        row_changes = {change.row_id: change.entries for change in plan.skill_rows}
        entry_ids = template.skill_entry_ids()
        trimmed_entries = {entry_ids[unit_id] for unit_id in trimmed if unit_id in entry_ids}
        row_order = orders.get("skills") or [row.id for row in template.skills.rows]
        rows_by_id = {row.id: row for row in template.skills.rows}
        resolved_rows: list[tuple[str, list[int]]] = []
        for row_id in row_order:
            row = rows_by_id[row_id]
            names = row_changes.get(row_id, list(row.entries))
            indexes = [row.entries.index(name) for name in names]
            indexes = [index for index in indexes if (row_id, index) not in trimmed_entries]
            resolved_rows.append((row_id, indexes))
        unchanged = [(row.id, list(range(len(row.entries)))) for row in template.skills.rows]
        skill_rows = resolved_rows if resolved_rows != unchanged else None

    return ResolvedPlan(headline_lines, headline_edits, summary, bullets, skill_rows, changed)


def render_plan(
    plan: TailoringPlan,
    template: CVTemplate,
    guardrails: TailoringGuardrails,
    *,
    trims: tuple[str, ...] = (),
) -> str:
    """Return the tailored LaTeX. An empty plan returns the stripped base exactly."""

    resolved = resolve_plan(plan, template, guardrails, trims=trims)
    source = template.source
    replacements: list[tuple[int, int, str]] = []

    if resolved.headline_lines is not None and template.headlines:
        first, last = template.headlines[0], template.headlines[-1]
        separator = template.headline_separators[0] if template.headline_separators else "\n"
        rendered = separator.join(f"\\headline{{{escape_headline(line)}}}" for line in resolved.headline_lines)
        replacements.append((first.start, last.end, rendered))
    else:
        for line in template.headlines:
            if line.index in resolved.headline_edits:
                replacements.append((line.inner_start, line.inner_end, escape_headline(resolved.headline_edits[line.index])))

    if resolved.summary is not None and template.summary_span:
        replacements.append((*template.summary_span, escape_latex(resolved.summary)))

    for container in template.containers:
        if container.id in resolved.changed_containers:
            replacements.append((
                container.items_start, container.items_end,
                _render_items(source, container, resolved.bullets[container.id]),
            ))

    if resolved.skill_rows is not None and template.skills:
        rows_by_id = {row.id: row for row in template.skills.rows}
        rendered_rows: list[str] = []
        for row_id, indexes in resolved.skill_rows:
            row = rows_by_id[row_id]
            if indexes == list(range(len(row.entries))):
                rendered_rows.append(source[row.start:row.end])
            else:
                entries = ", ".join(row.entries_raw[index] for index in indexes)
                if row.lead is None:
                    rendered_rows.append(f"\\skillrow{{{row.category_raw}}}{{{entries}}}")
                else:
                    rendered_rows.append(row.lead + entries + row.tail)
        separators = list(template.skills.separators) or ["\n"]
        text = rendered_rows[0]
        for position, row_text in enumerate(rendered_rows[1:]):
            text += separators[min(position, len(separators) - 1)] + row_text
        replacements.append((template.skills.start, template.skills.end, text))

    for start, end, text in sorted(replacements, reverse=True):
        source = source[:start] + text + source[end:]
    return source


def _render_bullet(style: Bullet, text: str, *, lead: tuple[str, str] | None) -> str:
    """New text in the list's own bullet markup, keeping bold opening words it still has."""

    body = lead[0] + escape_latex(text[len(lead[1]):]) if lead and lead[1] and text.startswith(lead[1]) else escape_latex(text)
    if body.startswith("["):  # \item [x] would read x as the item's label
        body = "{[}" + body[1:]
    return f"{style.head}{'' if style.head.endswith('{') else ' '}{body}{style.tail}"


def _render_items(source: str, container: Container, final: list[tuple[str, str | None]]) -> str:
    by_id = {bullet.id: bullet for bullet in container.bullets}
    first = container.bullets[0]
    parts: list[str] = []
    for unit_id, text in final:
        bullet = by_id.get(unit_id)
        if text is None and bullet is not None:
            parts.append(source[bullet.start:bullet.end])
        else:
            parts.append(_render_bullet(bullet or first, text or "", lead=bullet.lead if bullet else None))
    separators = list(container.separators) or [container.prefix or "\n"]
    rendered = container.prefix + parts[0]
    for position, part in enumerate(parts[1:]):
        rendered += separators[min(position, len(separators) - 1)] + part
    return rendered + container.suffix
