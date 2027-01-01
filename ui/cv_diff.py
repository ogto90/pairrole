"""Read-only Streamlit view for inspecting tailored-CV changes."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from html import escape
from typing import Any
from urllib.parse import urlencode

import streamlit as st

from matching.candidate_profile_persistence import PersistenceError, SupabaseRestClient
from matching.cv_template import strip_latex_comments
from matching.job_metadata_overrides import get_job_metadata_override, resolve_effective_job_metadata
from matching.tailored_cv import TailoredCVError, compile_latex
from matching.tailored_cv_diff import CVDiff, CVTextUnit, PlanChange, compare_cv_sources, describe_plan
from ui.css import inject_css

from .dashboard_data import job_pdf_filename


@dataclass(frozen=True)
class DiffContext:
    tailored: dict[str, Any]
    base: dict[str, Any]
    job: dict[str, Any] | None
    base_source: str
    tailored_source: str
    tailored_pdf: bytes


@dataclass(frozen=True)
class PresentedChange:
    kind: str
    base: CVTextUnit | None = None
    tailored: CVTextUnit | None = None
    base_position: int | None = None
    tailored_position: int | None = None
    word_changes: tuple[tuple[str, str], ...] = ()


def _normalized_text(value: str) -> str:
    return " ".join(value.casefold().split())


def _word_changes(base: str, tailored: str) -> tuple[tuple[str, str], ...]:
    base_words = re.findall(r"\w+|[^\w\s]", base)
    tailored_words = re.findall(r"\w+|[^\w\s]", tailored)
    matcher = difflib.SequenceMatcher(a=base_words, b=tailored_words)
    result: list[tuple[str, str]] = []
    for tag, a_start, a_end, b_start, b_end in matcher.get_opcodes():
        if tag == "equal":
            result.append(("equal", " ".join(tailored_words[b_start:b_end])))
        elif tag in {"delete", "replace"}:
            result.append(("removed", " ".join(base_words[a_start:a_end])))
            if tag == "replace":
                result.append(("added", " ".join(tailored_words[b_start:b_end])))
        elif tag == "insert":
            result.append(("added", " ".join(tailored_words[b_start:b_end])))
    return tuple((kind, text) for kind, text in result if text)


def _side_word_html(changes: tuple[tuple[str, str], ...], side: str) -> str:
    visible = []
    for kind, text in changes:
        if side == "base" and kind == "added":
            continue
        if side == "tailored" and kind == "removed":
            continue
        visible.append((kind, text))
    parts: list[str] = []
    for kind, text in visible:
        css = {"added": "diff-added", "removed": "diff-removed"}.get(kind, "")
        value = escape(text)
        parts.append(f"<span class='{css}'>{value}</span>" if css else value)
    return " ".join(parts)


def _presented_section_changes(base_units: tuple[CVTextUnit, ...], tailored_units: tuple[CVTextUnit, ...]) -> tuple[PresentedChange, ...]:
    """Create display-only item changes without changing the diff engine."""

    base_text = [_normalized_text(unit.text) for unit in base_units]
    tailored_text = [_normalized_text(unit.text) for unit in tailored_units]
    matcher = difflib.SequenceMatcher(a=base_text, b=tailored_text, autojunk=False)
    changes: list[PresentedChange] = []
    pending_removed: dict[str, list[tuple[int, CVTextUnit]]] = {}
    pending_added: dict[str, list[tuple[int, CVTextUnit]]] = {}

    for tag, a_start, a_end, b_start, b_end in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "replace":
            shared = min(a_end - a_start, b_end - b_start)
            for offset in range(shared):
                base_position = a_start + offset + 1
                tailored_position = b_start + offset + 1
                changes.append(PresentedChange(
                    "modified",
                    base_units[base_position - 1],
                    tailored_units[tailored_position - 1],
                    base_position,
                    tailored_position,
                    _word_changes(base_units[base_position - 1].text, tailored_units[tailored_position - 1].text),
                ))
            for index in range(a_start + shared, a_end):
                pending_removed.setdefault(base_text[index], []).append((index + 1, base_units[index]))
            for index in range(b_start + shared, b_end):
                pending_added.setdefault(tailored_text[index], []).append((index + 1, tailored_units[index]))
        elif tag == "delete":
            for index in range(a_start, a_end):
                pending_removed.setdefault(base_text[index], []).append((index + 1, base_units[index]))
        elif tag == "insert":
            for index in range(b_start, b_end):
                pending_added.setdefault(tailored_text[index], []).append((index + 1, tailored_units[index]))

    for text in set(pending_removed) | set(pending_added):
        removed = pending_removed.get(text, [])
        added = pending_added.get(text, [])
        while removed and added:
            old_position, base = removed.pop(0)
            new_position, tailored = added.pop(0)
            changes.append(PresentedChange("moved", base, tailored, old_position, new_position))
        changes.extend(PresentedChange("removed", base=base, base_position=position) for position, base in removed)
        changes.extend(PresentedChange("added", tailored=tailored, tailored_position=position) for position, tailored in added)

    return tuple(changes)


def _change_summary(changes: tuple[PresentedChange, ...]) -> str:
    labels = (("modified", "modified"), ("moved", "moved"), ("added", "added"), ("removed", "removed"))
    return " · ".join(f"{sum(change.kind == key for change in changes)} {label}" for key, label in labels if any(change.kind == key for change in changes))


def _rows(client: SupabaseRestClient, table: str, params: dict[str, str]) -> list[dict[str, Any]]:
    rows = client.get_json(f"/rest/v1/{table}?{urlencode(params)}")
    if not isinstance(rows, list):
        raise PersistenceError(f"Supabase returned invalid {table} data.")
    return rows


@st.cache_data(show_spinner=False)
def _compile_base_pdf(base_source: str) -> bytes:
    """Compile the exact base source for download without persisting it."""

    return compile_latex(base_source)


def load_diff_context(client: SupabaseRestClient, tailored_cv_id: int, user_id: str | None = None) -> DiffContext:
    """Resolve and verify the complete tailored -> exact source CV lineage."""

    current_user_cv = client.resolve_active_base_cv(user_id) if user_id else client.resolve_active_base_cv()
    owner_id = user_id or current_user_cv.user_id
    tailored_rows = _rows(
        client,
        "cv_versions",
        {"select": "id,user_id,job_id,is_base,source_cv_version_id,storage_bucket,tex_file_path,pdf_file_path,file_path,created_at,artifacts_deleted_at,tailoring_plan,tailoring_report,tailoring_coverage", "id": f"eq.{tailored_cv_id}", "user_id": f"eq.{owner_id}"},
    )
    if len(tailored_rows) != 1:
        raise PersistenceError("The tailored CV could not be found.")
    tailored = tailored_rows[0]
    if str(tailored.get("user_id")) != owner_id:
        raise PersistenceError("You do not have access to this tailored CV.")
    if tailored.get("is_base") is True or not tailored.get("source_cv_version_id"):
        raise PersistenceError("This CV is not a tailored CV with a source lineage.")
    if tailored.get("artifacts_deleted_at") or not tailored.get("tex_file_path") or not tailored.get("pdf_file_path"):
        raise PersistenceError("Comparison unavailable: this tailored CV's source files have expired.")

    source_id = int(tailored["source_cv_version_id"])
    base_rows = _rows(
        client,
        "cv_versions",
        {"select": "id,user_id,is_base,is_active,storage_bucket,file_path,label,created_at,tailoring_guardrails", "id": f"eq.{source_id}", "user_id": f"eq.{owner_id}"},
    )
    if len(base_rows) != 1:
        raise PersistenceError("The source CV for this tailored version could not be found.")
    base = base_rows[0]
    if str(base.get("user_id")) != current_user_cv.user_id or base.get("is_base") is not True:
        raise PersistenceError("The tailored CV source does not belong to the current user.")

    bucket = str(base.get("storage_bucket") or tailored.get("storage_bucket"))
    base_bytes = client.download_storage_object(bucket, str(base["file_path"]))
    tailored_bytes = client.download_storage_object(bucket, str(tailored["tex_file_path"]))
    tailored_pdf = client.download_storage_object(bucket, str(tailored["pdf_file_path"]))
    try:
        base_source = base_bytes.decode("utf-8")
        tailored_source = tailored_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PersistenceError("The stored CV source is not valid UTF-8 LaTeX.") from exc
    job_id = tailored.get("job_id")
    jobs = _rows(client, "jobs", {"select": "company,title", "id": f"eq.{job_id}"}) if job_id else []
    job = jobs[0] if jobs else None
    if job is not None:
        override = get_job_metadata_override(client, user_id=owner_id, job_id=int(job_id))
        effective = resolve_effective_job_metadata(job.get("company"), job.get("title"), override)
        job = {**job, "company": effective.company, "title": effective.title}
    return DiffContext(tailored, base, job, base_source, tailored_source, tailored_pdf)


def _render_section_units(units: tuple[CVTextUnit, ...]) -> None:
    if not units:
        st.markdown("<div class='diff-empty'>No content in this version</div>", unsafe_allow_html=True)
        return
    for unit in units:
        st.markdown(
            f"<div class='diff-unit'><div class='diff-unit-kind'>{escape(unit.kind.title())}</div>"
            f"<div class='diff-unit-text'>{escape(unit.text)}</div></div>",
            unsafe_allow_html=True,
        )


def _render_presented_change(change: PresentedChange) -> None:
    if change.kind == "moved":
        direction = "UP" if change.tailored_position < change.base_position else "DOWN"
        st.markdown(f"<div class='diff-change-card diff-change-moved'><div class='diff-state'>MOVED {direction}</div><div class='diff-unit-kind'>{escape(change.base.kind.title())}</div><div class='diff-unit-text'>{escape(change.base.text)}</div><div class='diff-position'>{change.base_position} → {change.tailored_position}</div></div>", unsafe_allow_html=True)
        return
    if change.kind in {"added", "removed"}:
        unit = change.tailored if change.kind == "added" else change.base
        position = change.tailored_position if change.kind == "added" else change.base_position
        label = "ADDED" if change.kind == "added" else "REMOVED"
        st.markdown(f"<div class='diff-change-card diff-change-{change.kind}'><div class='diff-state'>{label}</div><div class='diff-unit-kind'>{escape(unit.kind.title())}</div><div class='diff-unit-text'>{escape(unit.text)}</div><div class='diff-position'>Position {position}</div></div>", unsafe_allow_html=True)
        return
    columns = st.columns(2)
    with columns[0]:
        st.markdown("<div class='diff-side-label'>BASE CV</div>", unsafe_allow_html=True)
        st.markdown(f"<div class='diff-change-card diff-change-modified'><div class='diff-unit-kind'>{escape(change.base.kind.title())}</div><div class='diff-unit-text'>{_side_word_html(change.word_changes, 'base')}</div></div>", unsafe_allow_html=True)
    with columns[1]:
        st.markdown("<div class='diff-side-label'>TAILORED CV</div>", unsafe_allow_html=True)
        st.markdown(f"<div class='diff-change-card diff-change-modified'><div class='diff-unit-kind'>{escape(change.tailored.kind.title())}</div><div class='diff-unit-text'>{_side_word_html(change.word_changes, 'tailored')}</div></div>", unsafe_allow_html=True)


def _render_diff(diff: CVDiff, *, changes_only: bool) -> None:
    change_lookup = {change.section: change for change in diff.changes}
    sections = diff.sections if changes_only else tuple(dict.fromkeys(unit.section for unit in diff.base_units + diff.tailored_units))
    for section in sections:
        change = change_lookup.get(section)
        if changes_only and change is not None:
            base_units = change.base_units
            tailored_units = change.tailored_units
            presented = _presented_section_changes(base_units, tailored_units)
            if not presented:
                continue
            st.markdown(
                f"<div class='diff-section-heading'><h3 id='section-{escape(section.lower().replace(' ', '-'))}'>{escape(section)}</h3></div>"
                f"<div class='diff-section-summary'>{escape(_change_summary(presented))}</div>",
                unsafe_allow_html=True,
            )
            for item in presented:
                _render_presented_change(item)
            continue
        status = change.kind.upper() if change else "UNCHANGED"
        status_class = change.kind if change else "unchanged"
        st.markdown(
            f"<div class='diff-section-heading'><h3 id='section-{escape(section.lower().replace(' ', '-'))}'>{escape(section)}</h3>"
            f"<span class='diff-state diff-state-{status_class}'>{status}</span></div>",
            unsafe_allow_html=True,
        )
        base_units = change.base_units if change else tuple(unit for unit in diff.base_units if unit.section == section)
        tailored_units = change.tailored_units if change else tuple(unit for unit in diff.tailored_units if unit.section == section)
        columns = st.columns(2)
        with columns[0]:
            st.markdown("<div class='diff-side-label'>BASE CV</div>", unsafe_allow_html=True)
            _render_section_units(base_units)
        with columns[1]:
            st.markdown("<div class='diff-side-label'>TAILORED CV</div>", unsafe_allow_html=True)
            _render_section_units(tailored_units)


_STATUS_LABELS = {
    "evidenced": "Evidenced", "surfaced": "Surfaced", "underemphasized": "Underemphasized", "gap": "Gap",
}
_PRIORITY_LABELS = {
    "hard": "Hard requirement", "core": "Core", "scope": "Scope", "theme": "Theme",
    "supporting": "Supporting", "nice_to_have": "Nice to have",
}
_CHANGE_LABELS = {
    "rewrite": "REWRITTEN", "remove": "REMOVED", "insert": "ADDED FROM BANK",
    "alternative": "APPROVED ALTERNATIVE", "reorder": "REORDERED", "skills": "SKILLS REORDERED",
}


def coverage_rows(coverage: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Coverage as table rows, hard and core requirements and gaps first."""

    order = {"hard": 0, "core": 1, "scope": 2, "theme": 3, "supporting": 4, "nice_to_have": 5}
    rows = sorted(coverage, key=lambda item: (order.get(str(item.get("priority")), 9), item.get("status") != "gap"))
    return [
        {
            "Requirement": str(item.get("requirement", "")),
            "Priority": _PRIORITY_LABELS.get(str(item.get("priority")), str(item.get("priority", ""))),
            "Status": _STATUS_LABELS.get(str(item.get("status")), str(item.get("status", ""))),
            "Evidence": ", ".join(str(unit) for unit in item.get("unit_ids") or []),
            "Note": str(item.get("note", "")),
        }
        for item in rows
    ]


def check_lines(report: dict[str, Any]) -> list[str]:
    """Human-readable guard results for the Checks panel."""

    lines = []
    attempts = int(report.get("attempts") or 1)
    rejected = report.get("rejected_violations") or []
    if report.get("violations"):
        lines.append(f"{len(report['violations'])} guard violations recorded.")
    else:
        lines.append("All guards passed (G1–G10).")
    if attempts > 1:
        lines.append(f"The first plan was rejected ({len(rejected)} violation{'s' if len(rejected) != 1 else ''}); the retry passed.")
    if report.get("page_count") is not None:
        lines.append(f"Pages: {report['page_count']} of {report.get('page_limit')} allowed.")
    if report.get("changed_unit_ratio") is not None:
        line = f"Changed units: {float(report['changed_unit_ratio']):.0%} ({report.get('changed_units')} of {report.get('editable_units')})"
        if report.get("reworded_or_removed_units") is not None:
            line += f"; reworded or removed: {report['reworded_or_removed_units']}"
        lines.append(line + ".")
    if report.get("repaired_orders"):
        lines.append("Bullet order completed by code for: " + ", ".join(str(item) for item in report["repaired_orders"]) + ".")
    if report.get("ignored_trim_order"):
        lines.append("Ignored in the plan's trim order: " + ", ".join(str(item) for item in report["ignored_trim_order"]) + ".")
    if report.get("limit_trims"):
        lines.append("Removed for bullet limits: " + ", ".join(str(item) for item in report["limit_trims"]) + ".")
    if report.get("trims"):
        lines.append("Trimmed to fit: " + ", ".join(str(item) for item in report["trims"]) + ".")
    if "rules" in report:
        lines.append("Tailoring rules: " + ("from Profile" if report.get("guardrails_present") else "none saved (defaults)") + ".")
    else:
        lines.append("Guardrails: " + ("owner-confirmed" if report.get("guardrails_present") else "none in this CV (defaults)") + ".")
    for note in report.get("skipped_rules") or []:
        lines.append(f"Rule skipped for this CV: {note}.")
    return lines


def _render_plan_change(change: PlanChange) -> None:
    label = _CHANGE_LABELS.get(change.kind, change.kind.upper())
    why = " · ".join(part for part in (change.requirement, change.reason) if part)
    before = escape(change.before).replace("\n", "<br>") if change.before else "<em>—</em>"
    after = escape(change.after).replace("\n", "<br>") if change.after else "<em>Removed</em>"
    st.markdown(
        f"<div class='diff-change-card diff-change-modified'><div class='diff-state'>{label}</div>"
        f"<div class='diff-unit-kind'>{escape(change.unit)}</div>"
        f"<div class='diff-unit-text'><span class='diff-removed'>{before}</span></div>"
        f"<div class='diff-unit-text'>→ <span class='diff-added'>{after}</span></div>"
        f"<div class='diff-position'>{escape(why)}</div></div>",
        unsafe_allow_html=True,
    )


def _render_tailoring_review(context: DiffContext) -> None:
    """The v5 plan: role reading, changes with reasons, coverage, and checks."""

    plan = context.tailored.get("tailoring_plan")
    if not isinstance(plan, dict):
        st.caption("This CV was generated before tailoring plans were recorded, so only the text comparison is available.")
        return
    report = context.tailored.get("tailoring_report") or {}
    coverage = context.tailored.get("tailoring_coverage") or plan.get("coverage") or []
    if plan.get("target_role_reading"):
        st.markdown("### Role reading")
        st.write(str(plan["target_role_reading"]))
    for warning in report.get("warnings") or []:
        st.warning(str(warning))
    tabs = st.tabs(["Changes and reasons", "Job requirement coverage", "Checks"])
    with tabs[0]:
        try:
            changes = describe_plan(
                context.base_source, plan, report, base_guardrails=context.base.get("tailoring_guardrails"),
            )
        except ValueError:
            st.error("The stored tailoring plan could not be read.")
            changes = ()
        if not changes:
            st.info("The plan kept the base CV unchanged.")
        for change in changes:
            _render_plan_change(change)
    with tabs[1]:
        rows = coverage_rows(coverage)
        if rows:
            gaps = sum(row["Status"] == "Gap" for row in rows)
            if gaps:
                st.markdown(f"**{gaps} requirement{'s' if gaps != 1 else ''} not supported by the evidence.** The CV does not claim them.")
            st.dataframe(rows, hide_index=True, use_container_width=True)
        else:
            st.info("No coverage was recorded.")
    with tabs[2]:
        for line in check_lines(report):
            st.markdown(f"- {escape(line)}")


def render_cv_diff(client: SupabaseRestClient, user_id: str | None = None) -> None:
    raw_id = st.query_params.get("cv_version_id")
    try:
        tailored_cv_id = int(str(raw_id))
    except (TypeError, ValueError):
        st.error("A valid tailored CV was not specified.")
        return
    try:
        context = load_diff_context(client, tailored_cv_id, user_id)
    except PersistenceError as exc:
        st.title("Tailored CV Changes")
        st.error(str(exc))
        st.link_button("Back to Jobs", "?view=jobs")
        return

    # Comments can hold private notes; compare visible content only.
    diff = compare_cv_sources(strip_latex_comments(context.base_source), context.tailored_source)
    job = context.job or {}
    title = f"{job.get('title', 'Tailored CV')} · {job.get('company', '')}".strip(" ·")
    st.markdown("# Tailored CV Changes")
    st.caption(title)
    st.markdown(
        f"<div class='diff-context'>Generated {escape(str(context.tailored.get('created_at', ''))[:10])} · "
        f"Base CV {escape(str(context.base.get('created_at', ''))[:10])}</div>",
        unsafe_allow_html=True,
    )
    presented_changes = tuple(
        item
        for change in diff.changes
        for item in _presented_section_changes(change.base_units, change.tailored_units)
    )
    page_summary = _change_summary(presented_changes)
    st.caption(f"{diff.changed_sections} sections changed" + (f" · {page_summary}" if page_summary else ""))
    inject_css("cv_diff.css")
    controls = st.columns([1.3, 1.7, 1.7])
    with controls[0]:
        view = st.radio("View", ["Changes only", "Full CV"], horizontal=True, label_visibility="collapsed")
    with controls[1]:
        try:
            base_pdf = _compile_base_pdf(context.base_source)
        except TailoredCVError as exc:
            st.error(f"Base CV PDF could not be prepared: {exc}")
        else:
            st.download_button("Download Base CV", base_pdf, file_name="base_cv.pdf", mime="application/pdf")
    with controls[2]:
        job = context.job or {}
        st.download_button(
            "Download Tailored CV", context.tailored_pdf,
            file_name=job_pdf_filename(job.get("company"), job.get("title")),
            mime="application/pdf",
        )
    _render_tailoring_review(context)
    st.markdown("### Text comparison")
    _render_diff(diff, changes_only=view == "Changes only")
