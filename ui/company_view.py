"""Company page: every listing for one company, and likely aliases, by status."""

from __future__ import annotations

from dataclasses import replace
import re
import unicodedata
from typing import Iterable

import streamlit as st

from matching.candidate_profile_persistence import PersistenceError, SupabaseRestClient

from .dashboard_data import DashboardJob, _is_preference_mismatch, sort_dashboard_jobs
from .errors import user_facing_error

# Mirrors LEGAL_SUFFIXES in tools/company_registry.ts.
_LEGAL_SUFFIXES = (
    "incorporated", "inc", "llc", "ltd", "limited", "gmbh", "ag", "se", "corp",
    "corporation", "sa", "s a", "bv", "b v", "plc", "aps", "as", "oy", "ab",
)
# "Escape - GraphQL Security", "Acme | Careers", "Acme: Platform team".
_TAGLINE_SPLIT = re.compile(r"\s+[-–—|:]\s+")
# Server views that together cover every listing state.
_VIEWS = ("All", "Applications", "Archive")
_MAX_PAGES_PER_VIEW = 20

# Display order; listings fall into the first group whose rule matches.
STATUS_GROUPS = (
    "Offer", "Interview", "Applied", "Hired", "Rejected", "Withdrawn", "No response",
    "Rated", "To review", "Archived", "Preference mismatch", "Not actionable",
)


def normalize_company(name: str) -> str:
    """Casefolded name without punctuation or a trailing legal suffix (as company_registry.ts)."""
    text = unicodedata.normalize("NFKC", name or "").casefold().replace("&", " and ")
    text = re.sub(r"[.,'’`´()]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    for suffix in _LEGAL_SUFFIXES:
        text = re.sub(rf"(?:\s+|^){suffix.replace(' ', r'\s+')}$", "", text).strip()
    return text


def company_core(name: str) -> str:
    """The normalized name before any tagline ("Escape - GraphQL Security" -> "escape")."""
    return normalize_company(_TAGLINE_SPLIT.split(name or "", maxsplit=1)[0])


def company_relation(target: str, candidate: str) -> str | None:
    """"exact" for the same normalized name, "possible" for a likely alias, else None."""
    full_a, full_b = normalize_company(target), normalize_company(candidate)
    if not full_a or not full_b:
        return None
    if full_a == full_b:
        return "exact"
    core_a, core_b = company_core(target), company_core(candidate)
    if core_a and core_a == core_b:
        return "possible"
    tokens_a, tokens_b = core_a.split(), core_b.split()
    shorter, longer = sorted((tokens_a, tokens_b), key=len)
    # One name extends the other ("Lead Forensics" / "Lead Forensics UK"); the
    # shared part must be distinctive enough not to pair unrelated companies.
    if shorter and longer[: len(shorter)] == shorter and len(" ".join(shorter)) >= 4:
        return "possible"
    return None


def search_terms(name: str) -> list[str]:
    """Server search terms broad enough to find every likely alias of a name."""
    core = company_core(name)
    terms = [core] if len(core) >= 3 else [normalize_company(name) or name.strip()]
    first = core.split()[0] if core.split() else ""
    if len(core.split()) > 1 and len(first) >= 5:
        terms.append(first)
    return list(dict.fromkeys(term for term in terms if term))


def status_group(job: DashboardJob) -> str:
    status = job.review_status
    named = {
        "offer": "Offer", "interview": "Interview", "applied": "Applied", "hired": "Hired",
        "rejected": "Rejected", "withdrawn": "Withdrawn", "no_response": "No response",
    }
    if status in named:
        return named[status]
    if status in {"archived", "ignored"}:
        return "Archived"
    if _is_preference_mismatch(job):
        return "Preference mismatch"
    if job.decision.state == "not_actionable":
        return "Not actionable"
    if status == "rated":
        return "Rated"
    return "To review"


def group_company_jobs(jobs: Iterable[DashboardJob]) -> list[tuple[str, list[DashboardJob]]]:
    grouped: dict[str, list[DashboardJob]] = {label: [] for label in STATUS_GROUPS}
    for job in jobs:
        grouped[status_group(job)].append(job)
    return [(label, sort_dashboard_jobs(rows)) for label, rows in grouped.items() if rows]


# Navigation widgets whose values Streamlit discards while the company page is
# shown (widgets not drawn in a run lose their state); restored on Back.
_RETURN_KEYS = (
    "app_page", "dashboard_section", "dashboard_status", "dashboard_search",
    "archive_category_filter", "archive_search", "application_stage_filter", "applications_search",
)


def open_company_page(company: str) -> None:
    """Navigate to the company page; the URL keeps it across a browser refresh."""
    st.session_state["_company_return_state"] = {
        key: st.session_state[key] for key in _RETURN_KEYS if key in st.session_state
    }
    st.query_params.update({"view": "company", "name": company})
    st.rerun(scope="app")


def _close_company_page() -> None:
    # Runs before the next script run, so the widgets are recreated with these values.
    st.session_state.update(st.session_state.pop("_company_return_state", {}))
    st.query_params.clear()


def _fetch_company_jobs(client: SupabaseRestClient, user_id: str, name: str) -> list[DashboardJob]:
    from .dashboard import _dashboard_job_overrides
    from .dashboard_summary import fetch_dashboard_page

    found: dict[int, DashboardJob] = {}
    for term in search_terms(name):
        for view in _VIEWS:
            for page in range(1, _MAX_PAGES_PER_VIEW + 1):
                info = fetch_dashboard_page(client, user_id=user_id, filters={
                    "view": view, "score_state": "All", "search": term, "archive_category": "All",
                    "work_model": "All", "page": page, "pending_page": 1, "failed_fingerprints": {},
                })
                for job in info.jobs:
                    found.setdefault(job.id, job)
                if not info.jobs or page * info.page_size >= info.total_count:
                    break
    # Session overrides cover actions whose summary rebuild hasn't landed yet.
    return [replace(job, **_dashboard_job_overrides(user_id, job.id, job=job)) for job in found.values()]


def _status_date(job: DashboardJob) -> str:
    value = {
        "Applied": job.applied_at, "Interview": job.interview_at, "Offer": job.offer_at,
        "Hired": job.hired_at, "Rejected": job.rejected_at, "Withdrawn": job.withdrawn_at,
    }.get(status_group(job)) or job.status_changed_at
    return str(value)[:10] if value else ""


def _rows(jobs: list[DashboardJob]) -> list[dict]:
    return [{
        "Role": job.title,
        "Listed as": job.company,
        "Fit": job.fit_score,
        "Location": job.location or job.remote_scope or "",
        "Status date": _status_date(job),
        "First seen": str(job.first_seen_at or "")[:10],
        "Listing": job.application_url or job.source_url or None,
        "Availability": job.availability_status,
    } for job in jobs]


def render_company_page(client: SupabaseRestClient, user_id: str) -> None:
    name = str(st.query_params.get("name") or "").strip()
    st.button("← Back", key="company-page-back", on_click=_close_company_page)
    if not name:
        st.info("No company was selected.")
        return
    st.title(name)
    try:
        with st.spinner("Loading this company's listings…", show_time=False):
            candidates = _fetch_company_jobs(client, user_id, name)
    except PersistenceError as exc:
        st.error(f"This company's listings could not be loaded. {user_facing_error(exc)}")
        return

    relations = {job.id: company_relation(name, job.company) for job in candidates}
    jobs = [job for job in candidates if relations[job.id]]
    if not jobs:
        st.info("No listings found for this company.")
        return

    possible = sorted({job.company for job in jobs if relations[job.id] == "possible"}, key=str.casefold)
    if possible:
        counts = {company: sum(job.company == company for job in jobs) for company in possible}
        included = st.multiselect(
            "Possibly the same company",
            possible,
            default=possible,
            format_func=lambda company: f"{company} ({counts[company]})",
            key=f"company-page-aliases-{normalize_company(name)}",
            help="Listings under similar names are included. Remove any that are a different company.",
        )
        jobs = [job for job in jobs if relations[job.id] == "exact" or job.company in included]

    groups = group_company_jobs(jobs)
    st.caption(" · ".join(f"{label}: {len(rows)}" for label, rows in groups) + f" · {len(jobs)} total")
    for label, rows in groups:
        st.subheader(f"{label} ({len(rows)})")
        st.dataframe(
            _rows(rows),
            hide_index=True,
            width="stretch",
            column_config={
                "Fit": st.column_config.NumberColumn(format="%d", width="small"),
                "Listing": st.column_config.LinkColumn(display_text="Open"),
            },
        )
