"""Local Streamlit entry point for job search and CV review."""

from __future__ import annotations

import os
import time
from pathlib import Path

import streamlit as st

from matching.candidate_profile_persistence import (
    PersistenceError,
    SupabaseRestClient,
    load_env_file,
    supabase_card_revision,
    supabase_data_revision,
)
from ui.css import inject_css
from ui.cv_diff import render_cv_diff
from ui.dashboard import (
    build_server_page_filters,
    render_applications,
    render_dashboard,
)
from ui.dashboard_context import (
    get_dashboard_context_snapshot,
    get_dashboard_jobs_snapshot,
    reconcile_dashboard_overrides,
    save_dashboard_context_snapshot,
)
from ui.dashboard_lifecycle import run_auto_rejection_check
from ui.dashboard_summary import bounded_dashboard_enabled, fetch_dashboard_page
from ui.gap_analytics import (
    load_gap_analytics_data_cached,
    render_gap_analytics_page,
)
from ui.manual_jd import load_manual_job_context
from ui.manual_job import create_and_rate_manual_job
from ui.page_loading import PENDING, load_positions, loading_notice, page_data
from ui.profile import render_profile
from ui.profile_data import load_profile_context, resolve_application_user_id
from ui.settings import render_settings

ROOT = Path(__file__).resolve().parent


def _dashboard_summary_activation_setting() -> str:
    value = os.getenv("PAIRROLE_BOUNDED_DASHBOARD_ENABLED")
    if value:
        return value
    try:
        return str(st.secrets.get("PAIRROLE_BOUNDED_DASHBOARD_ENABLED", "true"))
    except Exception:  # noqa: BLE001 - a missing or unreadable secrets file means the default  # noqa: BLE001 - a missing or unreadable secrets file means the default
        return "true"


def _app_styles() -> None:
    """Style app-level navigation before Streamlit creates the tab widgets."""

    inject_css("app.css")


def main() -> None:
    load_env_file(ROOT / ".env")
    load_env_file(ROOT / ".env.daily-job-report")
    url = os.getenv("SUPABASE_URL")
    secret = os.getenv("SUPABASE_SECRET_KEY")
    if not url or not secret:
        st.error("SUPABASE_URL and SUPABASE_SECRET_KEY are required in the local environment.")
        st.stop()

    try:
        client = SupabaseRestClient(url, secret)
        st.set_page_config(page_title="PairRole", page_icon="J", layout="wide")
    except PersistenceError:
        st.error("The Jobs dashboard could not load its server-side data.")
        st.stop()
    try:
        user_id = resolve_application_user_id(client)
        run_auto_rejection_check(client, user_id=user_id)
        if st.query_params.get("view") == "cv_diff":
            render_cv_diff(client, user_id)
            return
        pending_page = st.session_state.pop("_pending_app_page", None)
        if pending_page in {"Jobs", "Applications", "Settings"}:
            st.session_state["app_page"] = pending_page
        page = st.sidebar.radio(
            "Page",
            ["Jobs", "Applications", "Gap analytics", "Add Job", "Profile", "Settings"],
            key="app_page",
            label_visibility="collapsed",
        )
        if page == "Profile":
            key = (url, user_id, "Profile")
            revision = supabase_data_revision()
            if page_data(key, revision, load_profile_context, client, user_id) is PENDING:
                st.title("Profile")
                loading_notice(key, revision)
                return
            render_profile(client, user_id=user_id, page_key=key)
            return
        if page == "Gap analytics":
            key = (url, user_id, "Gap analytics")
            revision = (supabase_data_revision(), supabase_card_revision())
            if page_data(key, revision, load_gap_analytics_data_cached, client, user_id, url, revision) is PENDING:
                st.title("Gap analytics")
                loading_notice(key, revision)
                return
            render_gap_analytics_page(client, user_id=user_id)
            return
        if page == "Add Job":
            try:
                key = (url, user_id, "Add Job")
                revision = supabase_data_revision()
                manual_context = page_data(key, revision, load_manual_job_context, client, user_id=user_id)
                if manual_context is PENDING:
                    st.title("Add a job")
                    loading_notice(key, revision)
                    return
                cv_version_id, active_profile_id = manual_context
            except PersistenceError:
                st.error("The active CV and CandidateProfile could not be loaded.")
                st.stop()
            _app_styles()
            render_add_job(
                client, user_id=user_id, cv_version_id=cv_version_id,
                active_profile_id=active_profile_id,
            )
            return
        if page == "Settings":
            render_settings(
                user_id=user_id,
                jobs=get_dashboard_jobs_snapshot(user_id),
            )
            return
        page_info = None
        summary_enabled = bounded_dashboard_enabled(_dashboard_summary_activation_setting())
        if page in {"Jobs", "Applications"} and summary_enabled:
            filters = build_server_page_filters(page)
            # Fail closed: when explicitly enabled, RPC errors are shown; there
            # is no silent fallback to loading all historical rows.
            with st.spinner("Loading listings…", show_time=False):
                page_info = fetch_dashboard_page(client, user_id=user_id, filters=filters)
            jobs = page_info.jobs
            active_profile_id = page_info.active_profile_id
            cv_version_id = page_info.cv_version_id
            storage_bucket = page_info.storage_bucket
            st.session_state["dashboard_summary_pending_count"] = page_info.pending_count
            st.session_state["dashboard_summary_pending_duplicate_count"] = page_info.pending_duplicate_count
        else:
            context = get_dashboard_context_snapshot(user_id) if page in {"Jobs", "Applications"} else None
            if context is None:
                key = (url, user_id, "Positions")
                revision = (supabase_data_revision(), supabase_card_revision())
                context = page_data(
                    key, revision, load_positions, client, user_id,
                    dict(st.session_state.get("fit_failed_fingerprints", {})),
                    cache_window=int(time.time() // 30),
                )
                if context is PENDING:
                    st.title("PairRole" if page == "Jobs" else "Applications")
                    loading_notice(key, revision)
                    return
                context, flags, change_cursor = context
                st.session_state.update(flags)
                reconcile_dashboard_overrides(user_id, {job.id for job in context[0]})
                save_dashboard_context_snapshot(user_id, context, change_cursor=change_cursor)
            jobs, active_profile_id, user_id, cv_version_id, storage_bucket = context
    except PersistenceError as exc:
        if "PAIRROLE_USER_ID" in str(exc):
            st.error(str(exc))
            st.stop()
        from ui.errors import user_facing_error

        st.error(f"The Jobs dashboard could not load its server-side data. {user_facing_error(exc)}")
        if st.button("Retry", key="retry-dashboard-load", icon=":material/refresh:"):
            st.rerun()
        st.stop()
    _app_styles()
    if page == "Jobs":
        render_dashboard(jobs, active_profile_id, client, user_id=user_id, cv_version_id=cv_version_id, storage_bucket=storage_bucket, page_info=page_info)
    elif page == "Applications":
        render_applications(jobs, active_profile_id, client, user_id=user_id, cv_version_id=cv_version_id, storage_bucket=storage_bucket, page_info=page_info)


_MANUAL_JOB_FORM_KEYS = (
    "manual_job_fetch_url",
    "manual_job_jd",
    "manual_job_title",
    "manual_job_company",
    "manual_job_location",
    "manual_job_listing_url",
)
_MANUAL_JOB_STATE_KEYS = (
    "manual_job_added_result",
    "manual_job_fetched",
    "manual_job_fetch_error",
    "manual_job_matches",
    "manual_job_allow_duplicate_url",
    "manual_job_draft",
)
# Review-form widget keys, mirrored in a plain draft so values survive runs in
# which the form is hidden (Streamlit drops state for widgets it didn't draw).
_MANUAL_JOB_DRAFT_KEYS = (
    "manual_job_jd",
    "manual_job_title",
    "manual_job_company",
    "manual_job_location",
    "manual_job_listing_url",
)


def _save_manual_job_draft(*, fill_form: bool = True, **values: str) -> None:
    """Remember review values; fill_form only before the form is drawn this run."""
    draft = dict(st.session_state.get("manual_job_draft") or {})
    draft.update({f"manual_job_{name}": value for name, value in values.items()})
    st.session_state["manual_job_draft"] = draft
    if fill_form:
        for key, value in draft.items():
            st.session_state[key] = value


def _restore_manual_job_draft() -> None:
    draft = st.session_state.get("manual_job_draft") or {}
    for key in _MANUAL_JOB_DRAFT_KEYS:
        if key not in st.session_state and key in draft:
            st.session_state[key] = draft[key]


def _clear_manual_job_form() -> None:
    for key in _MANUAL_JOB_FORM_KEYS:
        st.session_state[key] = ""
    for key in _MANUAL_JOB_STATE_KEYS:
        st.session_state.pop(key, None)


def _render_added_job_result(user_id: str, result: dict) -> None:
    prefix = "Already on your board" if result.get("existing") else "Job added"
    st.success(f"{prefix} · AI Fit {result['fit_score']}")
    if st.button("View job in Jobs", key="view-added-manual-job", type="primary"):
        from ui.dashboard_context import refresh_dashboard_data

        refresh_dashboard_data(user_id)
        st.session_state["_pending_app_page"] = "Jobs"
        # A just-rated job lives under Rated in the Jobs section.
        st.session_state["dashboard_section"] = "Jobs"
        st.session_state["dashboard_status"] = "Rated"
        st.session_state["dashboard_status_initialized"] = True
        st.session_state["dashboard_search"] = f"{result['company']} {result['title']}"
        st.session_state.pop("manual_job_added_result", None)
        st.rerun()
    st.button("Add another job", key="dismiss-added-manual-job", on_click=_clear_manual_job_form)


def _rerun_add_job() -> None:
    """Rerun just the Add Job fragment when possible, else the whole app."""
    from streamlit.errors import StreamlitAPIException

    try:
        st.rerun(scope="fragment")
    except StreamlitAPIException:
        # Fragment-scoped reruns are refused while the fragment runs as part of a full run.
        st.rerun()


def _match_summary(row: dict) -> dict:
    return {
        "id": int(row["id"]),
        "title": row.get("title") or "Untitled role",
        "company": row.get("company") or "Unknown company",
        "location": row.get("location"),
        "source": row.get("source"),
        "manual": row.get("source") in {"manual", "manual_history"},
        "description": row.get("description") if row.get("description_kind") == "full" else None,
        "description_kind": row.get("description_kind"),
        "availability_status": row.get("availability_status"),
    }


def _lookup_existing_jobs(client: SupabaseRestClient, *, user_id: str, urls: list[str | None]) -> list[dict] | None:
    """Existing board jobs for these URLs; None when the lookup itself failed."""
    from ui.listing_import import find_existing_jobs

    try:
        return [_match_summary(row) for row in find_existing_jobs(client, user_id=user_id, urls=urls)]
    except Exception:  # noqa: BLE001 - a failed duplicate check must not block adding the job
        return None


def _fetch_listing_into_form(client: SupabaseRestClient, *, user_id: str, url: str) -> None:
    from ui.listing_import import ListingFetchError, fetch_listing

    had_fetched_listing = bool(st.session_state.get("manual_job_fetched"))
    for key in _MANUAL_JOB_STATE_KEYS:
        st.session_state.pop(key, None)
    listing = None
    with st.spinner("Fetching the listing…"):
        try:
            listing = fetch_listing(url)
        except ListingFetchError as exc:
            st.session_state["manual_job_fetch_error"] = str(exc)
        urls = [url] + ([listing.final_url, listing.application_url] if listing else [])
        matches = _lookup_existing_jobs(client, user_id=user_id, urls=urls)
    if listing:
        _save_manual_job_draft(
            jd=listing.description,
            title=listing.title or "",
            company=listing.company or "",
            location=listing.location or "",
            listing_url=url,
        )
        st.session_state["manual_job_fetched"] = {
            "url": url,
            "method_label": listing.method_label,
            "warnings": list(listing.warnings),
        }
    elif had_fetched_listing:
        # Don't pair the previous listing's details with this URL.
        _save_manual_job_draft(jd="", title="", company="", location="", listing_url=url)
    else:
        # Keep anything typed by hand; just point the form at the new URL.
        _save_manual_job_draft(listing_url=url)
    st.session_state["manual_job_matches"] = {"url": url, "rows": matches or [], "failed": matches is None}


def _rate_existing_job(
    client: SupabaseRestClient, *, user_id: str, cv_version_id: int, active_profile_id: int, match: dict
) -> None:
    from ui.errors import user_facing_error
    from ui.listing_import import existing_job_jd
    from ui.manual_jd import rate_job_with_manual_jd

    draft = st.session_state.get("manual_job_draft") or {}
    jd = existing_job_jd(match, st.session_state.get("manual_job_jd") or draft.get("manual_job_jd"))
    if not jd:
        st.error(
            "This job has no full description on your board yet. Open it in Jobs and use Fetch JD, "
            "or add this listing as a separate job."
        )
        return
    try:
        with st.spinner("Rating job…"):
            rating = rate_job_with_manual_jd(
                client,
                user_id=user_id,
                cv_version_id=cv_version_id,
                candidate_profile_id=active_profile_id,
                job_id=match["id"],
                jd_text=jd,
            )
    except Exception as exc:  # noqa: BLE001 - UI boundary: show any failure instead of a stack trace
        cause = exc.__cause__ if exc.__cause__ else exc
        st.error(f"{user_facing_error(cause)} Open the job in Jobs to review it.")
        return
    st.session_state["manual_job_added_result"] = {
        "user_id": user_id,
        "job_id": match["id"],
        "title": match["title"],
        "company": match["company"],
        "fit_score": rating.get("fit_score"),
        "existing": True,
    }
    _rerun_add_job()


def _render_existing_matches(
    client: SupabaseRestClient, *, user_id: str, cv_version_id: int, active_profile_id: int | None
) -> bool:
    """Show jobs already on the board for the current URL. True while they block adding."""
    matches = st.session_state.get("manual_job_matches")
    if not matches:
        return False
    if matches.get("failed"):
        st.caption("Couldn't check whether this job is already on your board.")
        return False
    rows = matches.get("rows") or []
    if not rows or st.session_state.get("manual_job_allow_duplicate_url") == matches.get("url"):
        return False
    noun = "This listing is" if len(rows) == 1 else f"{len(rows)} jobs for this listing are"
    st.warning(f"{noun} already on your board. Rate the existing job instead of adding a copy.")
    for match in rows:
        with st.container(border=True):
            details = [match["company"]]
            if match.get("location"):
                details.append(match["location"])
            if match.get("manual"):
                details.append("added manually")
            if match.get("availability_status") == "expired":
                details.append("marked expired")
            st.markdown(f"**{match['title']}**  \n{' · '.join(details)}")
            if st.button(
                "Rate this job",
                key=f"rate-existing-job-{match['id']}",
                type="primary",
                disabled=active_profile_id is None,
            ):
                _rate_existing_job(
                    client, user_id=user_id, cv_version_id=cv_version_id,
                    active_profile_id=active_profile_id, match=match,
                )
    if st.button("Add it as a separate job anyway", key="add-duplicate-manual-job"):
        st.session_state["manual_job_allow_duplicate_url"] = matches.get("url")
        _rerun_add_job()
    return True


@st.fragment
def render_add_job(client: SupabaseRestClient, *, user_id: str, cv_version_id: int, active_profile_id: int | None) -> None:
    from ui.manual_jd import ManualJDValidationError

    st.title("Add a job")
    result = st.session_state.get("manual_job_added_result")
    if result and result.get("user_id") == user_id:
        _render_added_job_result(user_id, result)
        return

    st.caption(
        "Paste a listing URL and PairRole fills in the details for you to check. "
        "The job is then added to your board and rated against your current profile."
    )
    if active_profile_id is None:
        st.info("No candidate profile is available for rating yet. Upload your CV on the Profile page first.")

    with st.form("fetch-manual-job"):
        fetch_url = st.text_input("Listing URL", placeholder="https://...", key="manual_job_fetch_url")
        fetch_clicked = st.form_submit_button("Fetch listing", type="primary")
    if fetch_clicked:
        if fetch_url.strip():
            _fetch_listing_into_form(client, user_id=user_id, url=fetch_url.strip())
        else:
            st.error("Enter the listing URL to fetch.")

    if _render_existing_matches(client, user_id=user_id, cv_version_id=cv_version_id, active_profile_id=active_profile_id):
        return

    fetched = st.session_state.get("manual_job_fetched")
    fetch_error = st.session_state.get("manual_job_fetch_error")
    if fetched:
        st.success(f"Filled in from {fetched['method_label']}. Check the details, then add the job.")
        for warning in fetched.get("warnings") or []:
            st.warning(warning)
    elif fetch_error:
        st.error(f"{fetch_error} You can paste the description below instead.")

    st.subheader("Review job details" if fetched else "Or enter the details yourself")
    _restore_manual_job_draft()
    with st.form("add-manual-job"):
        title = st.text_input("Job title *", key="manual_job_title")
        company = st.text_input("Company *", key="manual_job_company")
        location = st.text_input("Location", key="manual_job_location", placeholder="e.g. Remote · Europe, or Vienna, Austria")
        listing_url = st.text_input("Listing URL *", placeholder="https://...", key="manual_job_listing_url")
        jd = st.text_area("Job description *", height=360, placeholder="Paste the complete job description here…", key="manual_job_jd")
        submitted = st.form_submit_button("Add & Rate", type="primary", disabled=active_profile_id is None)
        dismissed = st.form_submit_button("Clear form", on_click=_clear_manual_job_form)
    if dismissed:
        return
    if not submitted:
        return
    if active_profile_id is None:
        st.error("No candidate profile is available for rating yet. Upload your CV on the Profile page first.")
        return
    missing_fields = [
        label for label, value in (
            ("job description", jd),
            ("job title", title),
            ("company", company),
            ("listing URL", listing_url),
        ) if not value.strip()
    ]
    if missing_fields:
        st.error("Complete all required fields: " + ", ".join(missing_fields) + ".")
        return
    # Check for an existing job when the URL was typed here rather than fetched.
    checked = st.session_state.get("manual_job_matches") or {}
    if checked.get("url") != listing_url.strip():
        matches = _lookup_existing_jobs(client, user_id=user_id, urls=[listing_url.strip()])
        st.session_state["manual_job_matches"] = {"url": listing_url.strip(), "rows": matches or [], "failed": matches is None}
        if matches:
            _save_manual_job_draft(
                fill_form=False, jd=jd, title=title, company=company, location=location, listing_url=listing_url.strip(),
            )
            _rerun_add_job()
    try:
        with st.spinner("Adding and rating job…"):
            result = create_and_rate_manual_job(
                client,
                user_id=user_id,
                cv_version_id=cv_version_id,
                candidate_profile_id=active_profile_id,
                jd_text=jd,
                title=title,
                company=company,
                listing_url=listing_url,
                location=location,
            )
    except (ManualJDValidationError, ValueError) as exc:
        st.error(str(exc))
        return
    except Exception as exc:  # noqa: BLE001 - UI boundary: show any failure instead of a stack trace
        from ui.errors import user_facing_error

        st.error(user_facing_error(exc))
        return
    score = result["rating"].get("fit_score")
    st.session_state["manual_job_added_result"] = {
        "user_id": user_id,
        "job_id": int(result["job"]["id"]),
        "title": result["job"].get("title") or title,
        "company": result["job"].get("company") or company,
        "fit_score": score,
    }
    _render_added_job_result(user_id, st.session_state["manual_job_added_result"])

if __name__ == "__main__":
    main()
