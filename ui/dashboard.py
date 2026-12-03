"""Jobs and Applications pages: filters, sections, pagination and change notices."""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

import streamlit as st

from matching.candidate_profile_persistence import (
    SupabaseRestClient,
    invalidate_supabase_read_cache,
)

from .dashboard_bulk import (
    _poll_bulk_rating_task,
    _poll_pending_retry_task,
    _render_bulk_actions,
    _render_bulk_rating_status,
    _render_pending_bulk_actions,
    _render_section_selection,
)
from .dashboard_cards import (
    _poll_preference_override_tasks,
    _render_job,
    rerate_message,
)
from .dashboard_common import (
    RATE_BATCH_SIZE,
    _reload_app,
)
from .dashboard_context import (
    _SUMMARY_REFRESH_EXECUTOR,
    _SUMMARY_REFRESH_FUTURES,
    _SUMMARY_REFRESH_LOCK,
    _changed_job_ids_since,
    _dashboard_job_overrides,
    _job_operation_busy,
    _load_dashboard_context_rows,
    get_dashboard_context_snapshot,
    get_dashboard_jobs_snapshot,
    refresh_dashboard_data,
)
from .dashboard_data import (
    DashboardJob,
    application_view_jobs,
    can_select_job,
    filter_dashboard_jobs,
    group_application_jobs,
    group_archive_jobs,
    group_needs_attention_jobs,
    paginate_job_groups,
)
from .dashboard_lifecycle import (
    _open_active_applications,
    _poll_bulk_archive_task,
    _render_auto_rejected_notice,
)
from .dashboard_styles import (
    _post_it_styles,
)
from .dashboard_summary import server_view_for_dashboard_status
from .discovery_history import render_latest_discovery
from .interview_prep import render_interview_prep
from .isolated_fragment import run_isolated

_CHANGE_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="change-check")


def _mark_dashboard_status_selected() -> None:
    st.session_state["dashboard_status_initialized"] = True


def initialize_dashboard_status() -> None:
    # Default to the review queue while preserving the user's Show choice.
    if st.session_state.get("dashboard_status") not in {"Needs attention", "Ready to rate", "Rated"}:
        st.session_state["dashboard_status"] = "Needs attention"
    st.session_state["dashboard_status_initialized"] = True



def build_server_page_filters(page: str) -> dict[str, Any]:
    """Filters for the server-side page of Jobs, Archive or Applications.

    Resets the page number when any other filter changed since the last run.
    """
    if "dashboard_section" not in st.session_state:
        st.session_state["dashboard_section"] = "Jobs"
    section = st.session_state.get("dashboard_section", "Jobs")
    if page == "Jobs" and section == "Jobs":
        initialize_dashboard_status()
        dashboard_status = st.session_state.get("dashboard_status", "Needs attention")
        # Must match the filters the dashboard body requests, or the body
        # discards this page and fetches it again.
        filters = {
            "view": server_view_for_dashboard_status(dashboard_status),
            "score_state": "Ready to rate" if dashboard_status == "Ready to rate" else "All",
            "search": st.session_state.get("dashboard_search", ""),
            "archive_category": "All",
            "work_model": "All",
            "page": st.session_state.get("dashboard_page", 1),
            "failed_fingerprints": dict(st.session_state.get("fit_failed_fingerprints", {})),
        }
    elif page == "Jobs":
        filters = {
            "view": "Archive", "score_state": "All",
            "search": st.session_state.get("archive_search", ""),
            "archive_category": st.session_state.get("archive_category_filter", "All"),
            "work_model": "All", "page": st.session_state.get("archive_page", 1),
            "failed_fingerprints": dict(st.session_state.get("fit_failed_fingerprints", {})),
        }
    else:
        stage = st.session_state.get("application_stage_filter", "Active")
        app_view = {
            "Active": "Active applications", "All applications": "Applications",
            "Applied": "Applied", "Interview": "Interview", "Offer": "Offer", "Closed": "Closed",
        }.get(stage, "Active applications")
        filters = {
            "view": app_view, "score_state": "All",
            "search": st.session_state.get("applications_search", ""),
            "archive_category": "All", "work_model": "All",
            "page": st.session_state.get("applications_page", 1),
            "failed_fingerprints": dict(st.session_state.get("fit_failed_fingerprints", {})),
        }
    filters["pending_page"] = st.session_state.get("dashboard_summary_pending_page", 1)
    signature = tuple((key, str(value)) for key, value in sorted(filters.items())
                      if key not in {"page", "pending_page", "failed_fingerprints"})
    signature_key = f"dashboard_server_page_signature_{page}_{section}"
    if st.session_state.get(signature_key) != signature:
        st.session_state[signature_key] = signature
        page_key = "archive_page" if page == "Jobs" and section == "Archive" else (
            "applications_page" if page == "Applications" else "dashboard_page"
        )
        st.session_state[page_key] = 1
        filters["page"] = 1
    return filters

def render_dashboard(
    jobs: list[DashboardJob],
    active_profile_id: int | None,
    client: SupabaseRestClient,
    *,
    user_id: str,
    cv_version_id: int,
    storage_bucket: str,
    page_info=None,
) -> None:
    run_isolated(_poll_bulk_rating_task, user_id)
    run_isolated(_poll_bulk_archive_task, user_id)
    run_isolated(_poll_pending_retry_task)
    if page_info is not None and page_info.pending_count:
        _ensure_dashboard_summary_refresh(client, user_id=user_id)
    run_isolated(_render_dashboard_change_notice, client, user_id=user_id)
    _render_dashboard_body(
        jobs, active_profile_id, client, user_id=user_id,
        cv_version_id=cv_version_id, storage_bucket=storage_bucket, page_info=page_info,
    )


def _check_dashboard_changes(client, user_id, cursor, profile_id, cv_id):
    state = {}
    ids, global_change = _changed_job_ids_since(client, user_id, cursor, ui_state=state)
    cv = client.resolve_active_base_cv(user_id)
    profiles = [row for row in client.list_profiles(user_id, cv.id) if row.get("is_active") is True]
    active_id = int(profiles[0]["id"]) if len(profiles) == 1 else None
    global_change = global_change or cv.id != cv_id or active_id != profile_id
    jobs = _load_dashboard_context_rows(client, user_id, job_ids=ids, ui_state=state)[0] if ids and not global_change else []
    return jobs, global_change, state


@st.fragment(run_every="2s")
def _render_dashboard_change_notice(client: SupabaseRestClient, *, user_id: str) -> None:
    """Check for changes in a worker; navigating never waits for remote reads."""
    _poll_dashboard_summary_refresh(client, user_id=user_id)
    if _poll_preference_override_tasks(user_id):
        st.rerun(scope="app")
    checks = st.session_state.setdefault("dashboard_background_checks", {})
    key = (getattr(client, "base_url", ""), user_id)
    entry = checks.setdefault(key, {"future": None, "next_check": 0})
    future = entry["future"]
    if future is not None and future.done():
        try:
            jobs, global_change, flags = future.result()
            st.session_state.update(flags)
            current = {job.id: job for job in (get_dashboard_jobs_snapshot(user_id) or [])}
            changed_count = max(sum(current.get(job.id) != job for job in jobs), int(global_change))
            if changed_count:
                st.session_state["dashboard_pending_refresh_count"] = changed_count
            entry.pop("error", None)
        except Exception:  # noqa: BLE001 - background refresh check: retried on the next poll
            entry["error"] = True
        entry["future"] = None
    if entry["future"] is None and time.monotonic() >= entry["next_check"]:
        context = get_dashboard_context_snapshot(user_id)
        cursor = st.session_state.get("dashboard_change_cursor_by_user", {}).get(user_id)
        if context is not None and cursor:
            entry["future"] = _CHANGE_EXECUTOR.submit(_check_dashboard_changes, client, user_id, cursor, context[1], context[3])
        entry["next_check"] = time.monotonic() + 60
    if entry.get("error"):
        st.warning("Automatic change checks failed. Your current cards are unchanged.")
        _reload_listings_button(entry, user_id, key="dashboard-change-error-reload")
    if st.session_state.get("dashboard_jobs_timestamp_unavailable"):
        st.caption("Job-content change checks need the pending timestamp migration. Application and rating checks remain active.")
    count = st.session_state.get("dashboard_pending_refresh_count", 0)
    if not count:
        return
    with st.container(key="dashboard-change-notice"):
        st.caption(f"{count} listing{'s have' if count != 1 else ' has'} changed since this view was loaded.")
        _reload_listings_button(entry, user_id, key="dashboard-change-reload")


def _reload_listings_button(check_entry: dict[str, Any], user_id: str, *, key: str) -> None:
    """Shown with change notices on every page, not only beside Rate selected."""
    if st.button("Reload listings", key=key, icon=":material/refresh:"):
        st.session_state.pop("dashboard_pending_refresh_count", None)
        check_entry.pop("error", None)
        refresh_dashboard_data(user_id)
        _reload_app()


def _set_archive_page(page: int) -> None:
    st.session_state["archive_page"] = page


def _set_server_dashboard_page(key: str, page: int) -> None:
    st.session_state[key] = max(1, int(page))


def _set_dashboard_summary_pending_page(page: int) -> None:
    st.session_state["dashboard_summary_pending_page"] = max(1, int(page))


def _ensure_dashboard_summary_refresh(client: SupabaseRestClient, *, user_id: str) -> None:
    """Start one resumable in-process worker whenever the page detects stale rows."""
    if time.monotonic() < float(st.session_state.get("dashboard_summary_retry_after", 0)):
        return
    key = (getattr(client, "base_url", ""), user_id)
    with _SUMMARY_REFRESH_LOCK:
        future = _SUMMARY_REFRESH_FUTURES.get(key)
        if future is None or future.done():
            from .dashboard_summary import build_dashboard_summaries

            future = _SUMMARY_REFRESH_EXECUTOR.submit(
                build_dashboard_summaries, client, user_id=user_id, max_batches=None
            )
            _SUMMARY_REFRESH_FUTURES[key] = future
    st.session_state["dashboard_summary_refresh_future"] = future


def _poll_dashboard_summary_refresh(client: SupabaseRestClient, *, user_id: str) -> None:
    """Refresh the page after the background queue drains; retry transient errors quietly."""
    future = st.session_state.get("dashboard_summary_refresh_future")
    if future is None or not future.done():
        return
    key = (getattr(client, "base_url", ""), user_id)
    try:
        result = future.result()
    except Exception:
        logging.exception("Automatic dashboard summary refresh failed")
        st.session_state["dashboard_summary_retry_after"] = time.monotonic() + 30
        st.session_state.pop("dashboard_summary_refresh_future", None)
        with _SUMMARY_REFRESH_LOCK:
            if _SUMMARY_REFRESH_FUTURES.get(key) is future:
                _SUMMARY_REFRESH_FUTURES.pop(key, None)
        return
    if result.get("remaining") or result.get("stale"):
        st.session_state["dashboard_summary_retry_after"] = 0
        st.session_state.pop("dashboard_summary_refresh_future", None)
        with _SUMMARY_REFRESH_LOCK:
            if _SUMMARY_REFRESH_FUTURES.get(key) is future:
                _SUMMARY_REFRESH_FUTURES.pop(key, None)
        st.rerun(scope="app")
        return
    with _SUMMARY_REFRESH_LOCK:
        if _SUMMARY_REFRESH_FUTURES.get(key) is future:
            _SUMMARY_REFRESH_FUTURES.pop(key, None)
    st.session_state.pop("dashboard_summary_refresh_future", None)
    st.session_state.pop("dashboard_summary_retry_after", None)
    invalidate_supabase_read_cache()
    st.rerun(scope="app")


def _render_server_page_navigation(page_info, session_key: str) -> None:
    if page_info.total_count <= page_info.page_size:
        return
    total_pages = max(1, (page_info.total_count + page_info.page_size - 1) // page_info.page_size)
    page = page_info.page
    st.caption(
        f"Showing {(page - 1) * page_info.page_size + 1}–"
        f"{min(page * page_info.page_size, page_info.total_count)} of {page_info.total_count} listings"
    )
    left, center, right = st.columns([1, 2, 1])
    with left:
        st.button("← Previous", key=f"{session_key}-previous", disabled=page <= 1,
                  on_click=_set_server_dashboard_page, args=(session_key, page - 1))
    with center:
        st.caption(f"Page {page} of {total_pages}")
    with right:
        st.button("Next →", key=f"{session_key}-next", disabled=page >= total_pages,
                  on_click=_set_server_dashboard_page, args=(session_key, page + 1))


def _archive_page_numbers(page: int, page_count: int) -> list[int | None]:
    if page_count <= 7:
        return list(range(1, page_count + 1))
    if page <= 4:
        return [1, 2, 3, 4, 5, None, page_count]
    if page >= page_count - 3:
        return [1, None, page_count - 4, page_count - 3, page_count - 2, page_count - 1, page_count]
    return [1, None, page - 1, page, page + 1, None, page_count]


@st.fragment
def _render_dashboard_body(
    jobs: list[DashboardJob],
    active_profile_id: int | None,
    client: SupabaseRestClient,
    *,
    user_id: str,
    cv_version_id: int,
    storage_bucket: str,
    page_info=None,
) -> None:
    snapshot = None if page_info is not None else get_dashboard_jobs_snapshot(user_id)
    if snapshot is not None:
        jobs = snapshot
    jobs = [replace(job, **_dashboard_job_overrides(user_id, job.id, job=job)) for job in jobs]
    st.title("PairRole")
    with st.container():
        if st.session_state.get("bulk_rating_task") or st.session_state.get("bulk_rating_result"):
            _render_bulk_rating_status(user_id)
        elif task := st.session_state.get("bulk_archive_task"):
            count = len(task["job_ids"])
            st.caption(f"Archiving {count} selected listing{'s' if count != 1 else ''}…")
        elif task := st.session_state.get("pending_retry_task"):
            count = len(task["job_ids"])
            st.caption(f"Checking {count} listing{'s' if count != 1 else ''} and refreshing evidence in the background…")
        elif result := st.session_state.get("bulk_archive_result"):
            st.caption(f"Archive complete · {result['archived']} moved · {len(result['failed'])} failed.")
        else:
            st.session_state.pop("dashboard_data_refresh_notice", None)
    _post_it_styles()
    if flash := st.session_state.pop("metadata_override_flash", None):
        st.success(flash)
    if active_profile_id is None:
        st.info("No candidate profile is available yet, so listings cannot be rated. Upload your CV on the Profile page.")
    if flash := st.session_state.pop("manual_jd_flash", None):
        st.error(flash)
    if flash := st.session_state.pop("manual_jd_review_flash", None):
        st.info(flash)
    if flash := st.session_state.pop("employment_type_decision_flash", None):
        st.info(flash)
    _render_auto_rejected_notice()
    if flash := st.session_state.pop("application_action_error", None):
        st.error(f"Could not update the application: {flash}")
    if flash := st.session_state.pop("applied_flash", None):
        notice, action = st.columns([4, 1], vertical_alignment="center")
        notice.success(flash)
        action.button("Open Applications", key="applied-flash-open", on_click=_open_active_applications)
    if flash := st.session_state.pop("pending_retry_flash", None):
        st.success(flash)
    if flash := st.session_state.pop("pending_retry_error", None):
        st.error(flash)
    if flash := st.session_state.pop("bulk_archive_flash", None):
        if flash["archived"]:
            st.success(f"{flash['archived']} listing{'s' if flash['archived'] != 1 else ''} moved to Archive.")
        if failed := flash["failed"]:
            st.warning(f"{len(failed)} listing{'s' if len(failed) != 1 else ''} could not be archived and remain visible. You can retry them.")
            with st.expander("Listings that could not be archived"):
                for label, reason in failed:
                    st.caption(f"{label}: {reason}")
    if flash := st.session_state.pop("rerate_flash", None):
        st.success(flash)
    if flash := st.session_state.pop("bulk_rate_flash", None):
        if flash["rated"]:
            reused = f" {flash['cache_hits']} reused cached Fit results." if flash["cache_hits"] else ""
            st.success(f"{flash['rated']} listing{'s' if flash['rated'] != 1 else ''} rated.{reused}")
            if changes := flash.get("score_changes"):
                moved = sum(1 for _c, _t, old, new in changes if old != new)
                with st.expander(f"Score changes: {moved} changed, {len(changes) - moved} unchanged"):
                    for company, title, old, new in changes:
                        st.caption(rerate_message(company, title, old, new))
        for company, title, reason in flash["failed"]:
            st.error(f"{company} — {title}: {reason}")
    for (error_user_id, job_id), message in list(st.session_state.get("preference_override_errors", {}).items()):
        if error_user_id == user_id:
            st.warning(f"Listing {job_id}: its preference may be saved, but its summary needs rebuilding. {message}")
    if archive_result := st.session_state.get("bulk_archive_result"):
        if archive_result["failed"]:
            with st.expander("Listings that could not be archived"):
                for label, reason in archive_result["failed"]:
                    st.caption(f"{label}: {reason}")
    if st.session_state.get("manual_verification_unavailable"):
        st.info("Manual verification needs the latest Supabase migration before it can be saved.")
    if st.session_state.get("dashboard_section") not in {"Jobs", "Archive"}:
        st.session_state["dashboard_section"] = "Jobs"
    section = st.radio(
        "Jobs section", ["Jobs", "Archive"], horizontal=True,
        key="dashboard_section", label_visibility="collapsed",
    )
    archive_pagination: tuple[int, int, int, int] | None = None
    if section == "Jobs":
        initialize_dashboard_status()
        run_isolated(render_latest_discovery, client, user_id=user_id, project_url=client.base_url)
        controls = st.columns([1, 2])
        with controls[0]:
            status_filter = st.selectbox(
                "Show", ["Needs attention", "Ready to rate", "Rated"], key="dashboard_status"
            )
        fit_state = "All"
        with controls[1]:
            search = st.text_input(
                "Search", placeholder="Company or title", key="dashboard_search", live=True
            )
        if page_info is not None:
            filter_signature = ("Jobs", status_filter, fit_state, search.strip().casefold())
            if st.session_state.get("dashboard_body_page_signature") != filter_signature:
                st.session_state["dashboard_body_page_signature"] = filter_signature
                st.session_state["dashboard_page"] = 1
            query_view = server_view_for_dashboard_status(status_filter)
            query_score_state = "Ready to rate" if status_filter == "Ready to rate" else fit_state
            requested = {
                **page_info.filters,
                "view": query_view,
                "score_state": {"Has Fit score": "Scored"}.get(query_score_state, query_score_state),
                "search": search,
                "archive_category": "All",
                "work_model": "All",
                "page": int(st.session_state.get("dashboard_page", 1)),
                "pending_page": int(st.session_state.get("dashboard_summary_pending_page", 1)),
            }
            if any(page_info.filters.get(key) != value for key, value in requested.items()):
                from .dashboard_summary import fetch_dashboard_page
                page_info = fetch_dashboard_page(client, user_id=user_id, filters=requested)
                jobs = page_info.jobs
            # The server page predates optimistic updates (e.g. a background bulk
            # archive), so re-apply them and hide cards that have left this view.
            jobs = [replace(job, **_dashboard_job_overrides(user_id, job.id, job=job)) for job in jobs]
            visible = [job for job in jobs if job.review_status != "archived"]
            if page_info.pending_count:
                st.caption("Updating listings in the background…")
            _render_server_page_navigation(page_info, "dashboard_page")
        else:
            local_view = status_filter
            local_score_state = "Ready to rate" if status_filter == "Ready to rate" else fit_state
            visible = filter_dashboard_jobs(
                jobs, search=search, review_status=local_view,
                score_state={"Has Fit score": "Scored"}.get(local_score_state, local_score_state),
            )
        groups = group_needs_attention_jobs(visible)
        _render_pending_bulk_actions(visible, user_id=user_id)
        st.caption(f"Rate selected rates listings in batches of {RATE_BATCH_SIZE}; already-rated listings get a fresh rating.")
        _render_bulk_actions(
            visible,
            client=client,
            user_id=user_id,
            cv_version_id=cv_version_id,
            active_profile_id=active_profile_id,
            server_paged=page_info is not None,
        )
    elif section == "Archive":
        controls = st.columns([1.1, 2.2])
        with controls[0]:
            archive_filter = st.selectbox(
                "Archive section",
                ["All", "Archived", "Preference mismatches", "Not actionable"],
                key="archive_category_filter",
            )
        with controls[1]:
            search = st.text_input("Search archive", placeholder="Company or title", key="archive_search")
        archive_signature = (archive_filter, search.strip().casefold())
        if st.session_state.get("archive_page_signature") != archive_signature:
            st.session_state["archive_page_signature"] = archive_signature
            st.session_state["archive_page"] = 1
        if page_info is not None:
            requested = {
                **page_info.filters,
                "view": "Archive", "score_state": "All", "search": search,
                "archive_category": archive_filter, "work_model": "All",
                "page": int(st.session_state.get("archive_page", 1)),
            }
            if any(page_info.filters.get(key) != value for key, value in requested.items()):
                from .dashboard_summary import fetch_dashboard_page
                page_info = fetch_dashboard_page(client, user_id=user_id, filters=requested)
                jobs = page_info.jobs
            visible = jobs
            _render_server_page_navigation(page_info, "archive_page")
        else:
            visible = filter_dashboard_jobs(
                jobs, search=search, review_status="Archive",
                archive_category_filter=archive_filter,
            )
        groups = group_archive_jobs(visible)
        archive_signature = (archive_filter, search.strip().casefold())
        if st.session_state.get("archive_page_signature") != archive_signature:
            st.session_state["archive_page_signature"] = archive_signature
            st.session_state["archive_page"] = 1
        page_size = page_info.page_size if page_info is not None else 20
        page_count = max(1, (len(visible) + page_size - 1) // page_size)
        page = page_info.page if page_info is not None else min(max(1, int(st.session_state.get("archive_page", 1))), page_count)
        if page_info is None and len(visible) > page_size:
            archive_pagination = (page, page_count, page_size, len(visible))
            groups, _, _, _ = paginate_job_groups(groups, page=page, page_size=page_size)

    visible_ids = {job.id for job in visible}
    for job in jobs:
        key = f"archive-select-{job.id}"
        if job.id not in visible_ids and st.session_state.get(key):
            st.session_state.pop(key, None)
    if not visible:
        st.info("No listings in this section match the current filters.")
    current_workflow_section = None
    for label, grouped_jobs in groups:
        if section == "Jobs":
            workflow_section = {
                "Needs attention": "TO REVIEW",
                "Ready to rate": "READY TO RATE",
                "Rated": "RATED",
            }[status_filter]
            if workflow_section != current_workflow_section:
                st.markdown(f"### {workflow_section}")
                current_workflow_section = workflow_section
        st.divider()
        if not (section == "Jobs" and status_filter == "Ready to rate" and label == "Ready to rate"):
            st.subheader(label)
        st.caption(f"{len(grouped_jobs)} position{'' if len(grouped_jobs) == 1 else 's'}")
        if section == "Jobs":
            _render_section_selection(label, grouped_jobs)
        selection_job_ids = [
            job.id for job in grouped_jobs
            if can_select_job(job) and not _job_operation_busy(job.id)
        ]
        selection_state_key = f"select-all-{label}"
        columns = st.columns(min(3, len(grouped_jobs)))
        for index, job in enumerate(grouped_jobs):
            with columns[index % len(columns)]:
                _render_job(
                    job, client, user_id=user_id, cv_version_id=cv_version_id,
                    active_profile_id=active_profile_id, storage_bucket=storage_bucket,
                    archive_view=section == "Archive",
                    application_action_blocked=bool(
                        page_info is not None and page_info.pending_duplicate_count
                    ),
                    selection_job_ids=selection_job_ids,
                    selection_state_key=selection_state_key if section == "Jobs" else None,
                )
    if archive_pagination:
        page, page_count, _, total = archive_pagination
        with st.container(key="archive-pagination"):
            st.caption(f"Showing {(page - 1) * page_size + 1}–{min(page * page_size, total)} of {total} archived listings")
            page_items: list[int | None] = [None, *_archive_page_numbers(page, page_count), None]
            columns = st.columns(len(page_items))
            with columns[0]:
                st.button("← Previous", key="archive-page-previous", disabled=page <= 1, on_click=_set_archive_page, args=(page - 1,))
            for index, page_number in enumerate(page_items[1:-1], start=1):
                with columns[index]:
                    if page_number is None:
                        st.markdown("…")
                    else:
                        st.button(
                            str(page_number),
                            key=f"archive-page-{page_number}",
                            type="primary" if page_number == page else "secondary",
                            disabled=page_number == page,
                            on_click=_set_archive_page,
                            args=(page_number,),
                        )
            with columns[-1]:
                st.button("Next →", key="archive-page-next", disabled=page >= page_count, on_click=_set_archive_page, args=(page + 1,))


@st.fragment
def render_applications(
    jobs: list[DashboardJob],
    active_profile_id: int | None,
    client: SupabaseRestClient,
    *,
    user_id: str,
    cv_version_id: int,
    storage_bucket: str,
    page_info=None,
) -> None:
    st.title("Applications")
    if page_info is not None and page_info.pending_count:
        _ensure_dashboard_summary_refresh(client, user_id=user_id)
    run_isolated(_render_dashboard_change_notice, client, user_id=user_id)
    _post_it_styles()
    selected_interview_job = st.session_state.get("interview_prep_job_id")
    if selected_interview_job is not None and any(
        job.id == selected_interview_job for job in application_view_jobs(jobs)
    ):
        render_interview_prep(client, user_id=user_id, job_id=selected_interview_job)
        return
    _render_auto_rejected_notice()
    if flash := st.session_state.pop("application_action_error", None):
        st.error(f"Could not update the application: {flash}")
    controls = st.columns([1.1, 2.2])
    with controls[0]:
        application_filter = st.selectbox(
            "Application stage",
            ["Active", "All applications", "Applied", "Interview", "Offer", "Closed"],
            key="application_stage_filter",
        )
    with controls[1]:
        search = st.text_input("Search applications", placeholder="Company or title", key="applications_search")
    stage_filter = {
        "Active": "Active applications",
        "All applications": "Applications",
        "Applied": "Applied",
        "Interview": "Interview",
        "Offer": "Offer",
        "Closed": "Closed",
    }[application_filter]
    if page_info is not None:
        filter_signature = ("Applications", stage_filter, search.strip().casefold())
        if st.session_state.get("applications_body_page_signature") != filter_signature:
            st.session_state["applications_body_page_signature"] = filter_signature
            st.session_state["applications_page"] = 1
        requested = {
            **page_info.filters,
            "view": stage_filter,
            "score_state": "All",
            "search": search,
            "archive_category": "All",
            "work_model": "All",
            "page": int(st.session_state.get("applications_page", 1)),
        }
        if any(page_info.filters.get(key) != value for key, value in requested.items()):
            from .dashboard_summary import fetch_dashboard_page
            page_info = fetch_dashboard_page(client, user_id=user_id, filters=requested)
            jobs = page_info.jobs
        visible = jobs
        if page_info.pending_count:
            st.caption("Updating listings in the background…")
        _render_server_page_navigation(page_info, "applications_page")
    else:
        application_jobs = application_view_jobs(jobs)
        visible = filter_dashboard_jobs(application_jobs, search=search, review_status=stage_filter)
    groups = group_application_jobs(visible)
    if not visible:
        st.info("No applications match the current filter.")
        return
    current_section = None
    for label, grouped_jobs in groups:
        heading = "CLOSED APPLICATIONS" if label == "Closed applications" else "APPLICATIONS IN PROGRESS"
        if heading != current_section:
            st.markdown(f"### {heading}")
            current_section = heading
        st.subheader(label)
        st.caption(f"{len(grouped_jobs)} position{'s' if len(grouped_jobs) != 1 else ''}")
        columns = st.columns(min(3, len(grouped_jobs)))
        for index, job in enumerate(grouped_jobs):
            with columns[index % len(columns)]:
                _render_job(
                    job, client, user_id=user_id, cv_version_id=cv_version_id,
                    active_profile_id=active_profile_id, storage_bucket=storage_bucket,
                    application_view=True,
                )
