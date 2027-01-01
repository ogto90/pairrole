"""Deterministic, human-readable comparison of base and tailored CV LaTeX."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass
from html import escape
from typing import Any

from .cv_skills_latex import SECTION_HEADING_RE
from .cv_template import (
    CVTemplate,
    CVTemplateError,
    latex_plain_text,
    parse_cv_template,
    read_command,
    strip_latex_comments,
)
from .tailoring_guardrails import (
    GuardrailsError,
    TailoringGuardrails,
    bank_container,
    bullet_limits,
    guardrails_from_json,
    parse_guardrails,
)
from .tailoring_plan import TailoringPlan


@dataclass(frozen=True)
class CVTextUnit:
    section: str
    text: str
    kind: str
    order: int


@dataclass(frozen=True)
class CVSectionChange:
    section: str
    kind: str
    base_units: tuple[CVTextUnit, ...] = ()
    tailored_units: tuple[CVTextUnit, ...] = ()


@dataclass(frozen=True)
class CVDiff:
    changes: tuple[CVSectionChange, ...]
    sections: tuple[str, ...]
    base_sha256: str
    tailored_sha256: str
    base_units: tuple[CVTextUnit, ...] = ()
    tailored_units: tuple[CVTextUnit, ...] = ()

    @property
    def changed_sections(self) -> int:
        return len({change.section for change in self.changes})

    @property
    def counts(self) -> dict[str, int]:
        return {
            "modified": sum(change.kind == "modified" for change in self.changes),
            "added": sum(change.kind == "added" for change in self.changes),
            "removed": sum(change.kind == "removed" for change in self.changes),
            "reordered": 0,
        }


def _strip_latex(text: str) -> str:
    return latex_plain_text(text).strip(" \t{}")


_COMMAND_KINDS = (
    # (command, brace-argument count, unit kind)
    ("roleblock", 5, "role"),
    ("projectblock", 4, "project"),
    ("skillrow", 2, "skill"),
    ("headline", 1, "headline"),
    ("context", 1, "context"),
    ("techline", 1, "tech"),
)
_COMMAND_START = re.compile(r"\\(" + "|".join(name for name, _, _ in _COMMAND_KINDS) + r")(?![A-Za-z@])")


def _command_units(segment: str) -> list[tuple[int, int, str, str]]:
    """Brace-aware matches of the template commands, as (start, end, kind, text)."""

    found: list[tuple[int, int, str, str]] = []
    for match in _COMMAND_START.finditer(segment):
        name, count, kind = next(item for item in _COMMAND_KINDS if item[0] == match.group(1))
        command = read_command(segment, match.start(), name, count)
        if command is None:
            continue
        args = [_strip_latex(segment[start:end]) for start, end in command.args]
        if kind == "role":
            text = " — ".join(part for part in (args[0], args[2]) if part)
            if args[4]:
                text += f" ({args[4]})"
        elif kind == "project":
            text = " — ".join(part for part in (args[0], args[1]) if part)
        elif kind == "skill":
            text = f"{args[0]}: {args[1]}"
        else:
            text = args[0]
        found.append((command.start, command.end, kind, text))
    return found


def _section_segments(source: str) -> list[tuple[str, str]]:
    headings = list(SECTION_HEADING_RE.finditer(source))
    if not headings:
        return [("Document", source)]
    segments: list[tuple[str, str]] = []
    document_start = re.search(r"\\begin\{document\}", source)
    if document_start:
        header = source[document_start.end():headings[0].start()]
        rendered_header = _strip_latex(header)
        if re.search(r"[A-Za-z0-9]", rendered_header):
            segments.append(("Header", header))
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(source)
        segments.append((_strip_latex(heading.group(1)) or "Document", source[heading.end():end]))
    return segments


def extract_cv_units(source: str) -> tuple[CVTextUnit, ...]:
    """Extract sections, roles, bullets, skills, and meaningful paragraphs."""

    units: list[CVTextUnit] = []
    order = 0
    for section, segment in _section_segments(source):
        commands = _command_units(segment)
        for match in re.finditer(r"\\item\s+.*?(?=\\item|\\end\{|$)", segment, flags=re.DOTALL):
            commands.append((match.start(), match.end(), "bullet", match.group(0)))
        commands.sort(key=lambda item: item[0])
        occupied: list[tuple[int, int]] = []
        for start, end, kind, command_text in commands:
            if any(start < other_end and end > other_start for other_start, other_end in occupied):
                continue
            occupied.append((start, end))
            if kind == "bullet":
                text = _strip_latex(command_text.split("\\item", 1)[1])
                # Plain-list CV layouts write Skills rows as \item \textbf{Category:} ...
                if "skill" in section.casefold():
                    kind = "skill"
            else:
                text = command_text
            if text:
                units.append(CVTextUnit(section, text, kind, order))
                order += 1
        remainder = segment
        for start, end in sorted(occupied, reverse=True):
            remainder = remainder[:start] + " " + remainder[end:]
        for paragraph in re.split(r"\n\s*\n|\\par", remainder):
            text = _strip_latex(paragraph)
            if len(text) >= 20 and not text.startswith(("begin", "end", "vspace")):
                units.append(CVTextUnit(section, text, "paragraph", order))
                order += 1
    return tuple(units)


def _normal(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def compare_cv_sources(base_source: str, tailored_source: str) -> CVDiff:
    """Compare CVs conservatively at section level.

    A section is changed when its extracted, formatting-normalized content
    differs.  We intentionally do not infer bullet identity, movement, or
    rewrites: the complete section contents are shown side by side in the UI.
    """

    base_units = extract_cv_units(base_source)
    tailored_units = extract_cv_units(tailored_source)

    base_by_section: dict[str, tuple[CVTextUnit, ...]] = {}
    tailored_by_section: dict[str, tuple[CVTextUnit, ...]] = {}
    for unit in base_units:
        base_by_section.setdefault(unit.section, ())
        base_by_section[unit.section] += (unit,)
    for unit in tailored_units:
        tailored_by_section.setdefault(unit.section, ())
        tailored_by_section[unit.section] += (unit,)

    section_order = tuple(dict.fromkeys(unit.section for unit in base_units + tailored_units))
    changes: list[CVSectionChange] = []
    for section in section_order:
        base_section = base_by_section.get(section, ())
        tailored_section = tailored_by_section.get(section, ())
        base_signature = tuple((unit.kind, _normal(unit.text)) for unit in base_section)
        tailored_signature = tuple((unit.kind, _normal(unit.text)) for unit in tailored_section)
        if base_signature == tailored_signature:
            continue
        kind = "modified" if base_section and tailored_section else "removed" if base_section else "added"
        changes.append(CVSectionChange(section, kind, base_section, tailored_section))

    return CVDiff(
        tuple(changes),
        tuple(change.section for change in changes),
        hashlib.sha256(base_source.encode("utf-8")).hexdigest(),
        hashlib.sha256(tailored_source.encode("utf-8")).hexdigest(),
        base_units,
        tailored_units,
    )


def render_word_changes(changes: Iterable[tuple[str, str]]) -> str:
    parts: list[str] = []
    for kind, text in changes:
        css = {"added": "diff-added", "removed": "diff-removed"}.get(kind, "")
        escaped = escape(text)
        parts.append(f"<span class='{css}'>{escaped}</span>" if css else escaped)
    return " ".join(parts)


# ---------------------------------------------------------------------------
# tailored_cv_v5: explain a stored plan against its base CV


@dataclass(frozen=True)
class PlanChange:
    kind: str  # "rewrite", "remove", "insert", "alternative", "reorder", "skills"
    unit: str  # human label
    before: str
    after: str
    requirement: str
    reason: str


def _unit_label(template: CVTemplate | None, unit_id: str) -> str:
    if template is None:
        return unit_id
    unit = template.unit(unit_id)
    if unit is None:
        return unit_id
    if unit.kind == "bullet" and unit.container:
        container = template.container(unit.container)
        position = unit_id.rsplit(".b", 1)[-1].lstrip("0") or "0"
        return f"{container.name if container else unit.container} · bullet {position}"
    if unit.kind == "headline":
        return f"Headline line {unit_id.split('.')[1]}"
    if unit.kind == "skill_row":
        return f"Skills · {unit.text.split(':', 1)[0]}"
    return unit.section.title() if unit.kind == "summary" else unit_id


def describe_plan(
    base_source: str, plan_json: dict[str, Any], report: dict[str, Any] | None = None,
    *, base_guardrails: dict[str, Any] | None = None,
) -> tuple[PlanChange, ...]:
    """Every change in a stored plan, with base text, new text, requirement and reason.

    ``report`` adds the bullets removed after the plan to meet bullet limits and
    holds the rules applied at generation time. ``base_guardrails`` are the rules
    recorded on the base CV row, for older CVs whose report has none.
    """

    plan = TailoringPlan.model_validate(plan_json)
    try:
        template: CVTemplate | None = parse_cv_template(strip_latex_comments(base_source))
    except CVTemplateError:
        template = None
    guardrails: TailoringGuardrails | None = None
    stored = (report or {}).get("rules")
    if stored is not None:
        # Rules applied at generation time; the owner may have edited them since.
        try:
            guardrails = guardrails_from_json(stored)
        except ValueError:
            guardrails = None
    else:
        # CVs tailored before the rules moved to Profile carried them in the base CV.
        # A comment-only upload may have removed the block since; its row keeps the rules.
        try:
            guardrails = parse_guardrails(base_source)
            if guardrails is None and base_guardrails:
                guardrails = guardrails_from_json(base_guardrails)
        except (GuardrailsError, ValueError):
            guardrails = None

    def text_of(unit_id: str) -> str:
        unit = template.unit(unit_id) if template else None
        if unit is not None:
            return unit.text
        bank = {item.id: item.text for item in guardrails.bank} if guardrails else {}
        return bank.get(unit_id, unit_id)

    changes: list[PlanChange] = []
    if plan.alt_headline_id:
        alternative = next((item for item in guardrails.alt_headline if item.id == plan.alt_headline_id), None) if guardrails else None
        before = " / ".join(line.text for line in template.headlines) if template else ""
        changes.append(PlanChange(
            "alternative", "Headline", before,
            " / ".join(alternative.lines) if alternative else plan.alt_headline_id,
            alternative.use_when if alternative else "", "Approved alternative headline.",
        ))
    if plan.alt_summary_id:
        summary = next((item for item in guardrails.alt_summary if item.id == plan.alt_summary_id), None) if guardrails else None
        changes.append(PlanChange(
            "alternative", "Summary", text_of("summary"),
            summary.text if summary else plan.alt_summary_id,
            summary.use_when if summary else "", "Approved alternative summary.",
        ))
    for edit in plan.edits:
        changes.append(PlanChange(
            edit.action, _unit_label(template, edit.unit_id), text_of(edit.unit_id),
            edit.new_text or "" if edit.action == "rewrite" else "", edit.requirement, edit.reason,
        ))
    limits = bullet_limits(guardrails, template) if guardrails and template else {}
    for unit_id in (report or {}).get("limit_trims") or []:
        unit = template.unit(str(unit_id)) if template else None
        container_id = unit.container if unit else (bank_container(guardrails, template).get(str(unit_id)) if guardrails and template else None)
        limit = limits.get(container_id) if container_id else None
        label = _unit_label(template, str(unit_id)) if unit else f"{_container_name(template, container_id or str(unit_id))} · from bullet bank"
        changes.append(PlanChange(
            "remove", label, text_of(str(unit_id)), "",
            f"Bullet limit{f' ({limit})' if limit else ''}",
            "Over the bullet limit for this section; ranked least relevant to this job.",
        ))
    for insertion in plan.insertions:
        changes.append(PlanChange(
            "insert", f"{_container_name(template, insertion.container_id)} · from bullet bank", "",
            insertion.new_text or text_of(insertion.bank_id), insertion.requirement, insertion.reason,
        ))
    for change in plan.skill_rows:
        unit = template.unit(change.row_id) if template else None
        changes.append(PlanChange(
            "skills", _unit_label(template, change.row_id),
            ", ".join(unit.entries or ()) if unit else "", ", ".join(change.entries), "", change.reason,
        ))
    for order in plan.orders:
        if order.container_id == "skills":
            before_ids = [row.id for row in template.skills.rows] if template and template.skills else []
            label = "Skills · row order"
        else:
            container = template.container(order.container_id) if template else None
            before_ids = [bullet.id for bullet in container.bullets] if container else []
            label = f"{_container_name(template, order.container_id)} · bullet order"
        if [unit_id for unit_id in order.unit_ids if unit_id in before_ids] == [
            unit_id for unit_id in before_ids if unit_id in order.unit_ids
        ] and len(order.unit_ids) <= len(before_ids):
            continue  # only removals; nothing moved
        changes.append(PlanChange(
            "reorder", label,
            "\n".join(_short(text_of(unit_id)) for unit_id in before_ids),
            "\n".join(_short(text_of(unit_id)) for unit_id in order.unit_ids), "", "Most relevant evidence first.",
        ))
    return tuple(changes)


def _container_name(template: CVTemplate | None, container_id: str) -> str:
    container = template.container(container_id) if template else None
    return container.name if container else container_id


def _short(text: str, limit: int = 70) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
