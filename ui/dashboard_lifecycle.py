"""Application lifecycle actions: apply, archive, reopen, auto-reject."""

from __future__ import annotations

import logging
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import streamlit as st

from matching.application_lifecycle import (
    ALLOWED_TRANSITIONS,
    AUTO_REJECT_AFTER_DAYS,
    due_for_auto_rejection,
    lifecycle_state,
    stage_before_rejection,
    workflow_timestamp_column,
)
from matching.candidate_profile_persistence import (
    PersistenceError,
    SupabaseRestClient,
    invalidate_supabase_read_cache,
)
from matching.tailored_cv_expiration import (
    clear_tailored_expiration_for_job,
    run_archived_cv_cleanup_for_job,
)

from .dashboard_common import (
    _reload_app,
)
from .dashboard_context import (
    _get_rows,
    _record_dashboard_lifecycle_override,
)
from .dashboard_data import (
    DashboardJob,
    can_apply_job,
    can_archive_job,
    can_record_past_application,
)

_ARCHIVE_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="job-archive")


def transition_job_lifecycle(
    client: SupabaseRestClient,
    *,
    user_id: str,
    job_id: int,
    target: str,
    cv_version_id: int | None = None,
    has_current_fit: bool = False,
    job: DashboardJob | None = None,
    update_session_state: bool = True,
    record_past_application: bool = False,
) -> None:
    """Persist a validated user-specific lifecycle action; never mutate jobs.

    record_past_application lets "applied" be recorded for a listing the normal
    apply flow blocks (expired, or eligibility unresolved); see can_record_past_application.
    """

    def cleanup_archived_cv() -> None:
        if not isinstance(client, SupabaseRestClient):
            return
        result = run_archived_cv_cleanup_for_job(client, user_id=user_id, job_id=job_id)
        for failure in result.failures:
            logging.warning("Archived CV cleanup will retry: %s", failure)

    apps = _get_rows(client, "applications", {
        "select": "id,status,cv_version_id,applied_at,interview_at,offer_at,hired_at,rejected_at,withdrawn_at",
        "user_id": f"eq.{user_id}", "job_id": f"eq.{job_id}", "limit": "1",
    })
    reviews = _get_rows(client, "job_reviews", {
        "select": "id,status", "user_id": f"eq.{user_id}", "job_id": f"eq.{job_id}", "limit": "1",
    })
    app = apps[0] if apps else None
    review = reviews[0] if reviews else None
    state = lifecycle_state(app, review, has_current_fit=has_current_fit)
    if target == state:
        if target in {"ignored", "archived"}:
            if target == "archived":
                cleanup_archived_cv()
            return
        raise PersistenceError(f"This listing is already {target}.")
    if target == "applied" and record_past_application:
        if job is None or job.id != job_id or not can_record_past_application(job):
            raise PersistenceError("Use Mark applied for this listing instead.")
    elif target == "applied" and (job is None or job.id != job_id or not can_apply_job(job)):
        raise PersistenceError("Rate this listing and generate a usable tailored CV before marking it applied.")
    if target == "undo_rejection":
        if target not in ALLOWED_TRANSITIONS.get(state, frozenset()) or not app:
            raise PersistenceError(f"Only a rejected application can be restored, not one in state {state}.")
        previous = stage_before_rejection(app)
        if previous is None:
            raise PersistenceError("This application has no earlier stage to return to. Use Reopen instead.")
        now = datetime.now(UTC).isoformat()
        # The earlier stage dates stay; status_changed_at restarts the 40-day wait.
        client.json_request(
            "PATCH", f"/rest/v1/applications?id=eq.{app['id']}&user_id=eq.{user_id}&job_id=eq.{job_id}&status=eq.rejected",
            {"status": previous, "rejected_at": None, "status_changed_at": now}, prefer="return=representation",
        )
        if update_session_state:
            _record_dashboard_lifecycle_override(
                user_id, job_id, review_status=previous, application_status=previous,
                status_changed_at=now, rejected_at=None,
            )
        return
    if target == "reopen":
        if target not in ALLOWED_TRANSITIONS.get(state, frozenset()):
            raise PersistenceError(f"Cannot reopen a listing in state {state}.")
        now = datetime.now(UTC).isoformat()
        if app and app.get("status") in {"hired", "rejected", "withdrawn", "no_response"}:
            client.json_request(
                "PATCH", f"/rest/v1/applications?id=eq.{app['id']}&user_id=eq.{user_id}&job_id=eq.{job_id}",
                {"status": "draft", "status_changed_at": now}, prefer="return=representation",
            )
        if review and review.get("status") in {"ignored", "archived"}:
            client.json_request(
                "PATCH", f"/rest/v1/job_reviews?id=eq.{review['id']}&user_id=eq.{user_id}&job_id=eq.{job_id}",
                {"status": "interested"}, prefer="return=representation",
            )
        if update_session_state:
            _record_dashboard_lifecycle_override(
                user_id,
                job_id,
                review_status="rated" if has_current_fit else "new",
                application_status=None,
            )
        return
    if target not in {"applied", "interview", "offer", "hired", "rejected", "withdrawn", "archived"}:
        raise ValueError("Choose a supported lifecycle action.")
    if target not in ALLOWED_TRANSITIONS.get(state, frozenset()):
        raise PersistenceError(f"Cannot move a listing from {state} to {target}.")
    now = datetime.now(UTC).isoformat()
    if target == "archived":
        if review:
            client.json_request(
                "PATCH", f"/rest/v1/job_reviews?id=eq.{review['id']}&user_id=eq.{user_id}&job_id=eq.{job_id}",
                {"status": target}, prefer="return=representation",
            )
        else:
            client.json_request(
                "POST", "/rest/v1/job_reviews",
                {"user_id": user_id, "job_id": job_id, "status": target},
                prefer="return=representation",
            )
        cleanup_archived_cv()
        if update_session_state:
            _record_dashboard_lifecycle_override(user_id, job_id, review_status="archived")
        return

    timestamp_field = workflow_timestamp_column(target)
    payload: dict[str, Any] = {"status": target, "status_changed_at": now}
    if timestamp_field:
        payload[timestamp_field] = now
    if app:
        client.json_request(
            "PATCH", f"/rest/v1/applications?id=eq.{app['id']}&user_id=eq.{user_id}&job_id=eq.{job_id}", payload,
            prefer="return=representation",
        )
    elif target == "applied" and cv_version_id is not None:
        client.json_request(
            "POST", "/rest/v1/applications",
            {"user_id": user_id, "job_id": job_id, "cv_version_id": cv_version_id, **payload},
            prefer="return=representation",
        )
    else:
        raise PersistenceError("An application must be recorded before changing its application stage.")
    if target == "applied":
        clear_tailored_expiration_for_job(client, user_id=user_id, job_id=job_id)
    _record_dashboard_lifecycle_override(
        user_id,
        job_id,
        review_status=target,
        application_status=target,
        status_changed_at=now,
        **({timestamp_field: now} if timestamp_field else {}),
        **({"tailored_expires_at": None} if target == "applied" else {}),
    )


def auto_reject_stale_applications(
    client: SupabaseRestClient, *, user_id: str, now: datetime | None = None,
) -> list[int]:
    """Mark applications rejected that have sat at "applied" for AUTO_REJECT_AFTER_DAYS.

    Returns the job ids that changed. Each update is conditional on the row
    still being "applied", so a status set meanwhile is never overwritten.
    """
    now = now or datetime.now(UTC)
    cutoff = (now - timedelta(days=AUTO_REJECT_AFTER_DAYS)).isoformat()
    rows = _get_rows(client, "applications", {
        "select": "id,job_id,status,applied_at,status_changed_at",
        "user_id": f"eq.{user_id}", "status": "eq.applied", "applied_at": f"lt.{cutoff}",
        "order": "id.asc", "limit": "1000",
    })
    stamp = now.isoformat()
    rejected: list[int] = []
    for row in rows:
        if not due_for_auto_rejection(row, now):
            continue
        updated = client.json_request(
            "PATCH",
            f"/rest/v1/applications?id=eq.{int(row['id'])}&user_id=eq.{user_id}&status=eq.applied",
            {"status": "rejected", "rejected_at": stamp, "status_changed_at": stamp},
            prefer="return=representation",
        )
        if updated:
            rejected.append(int(row["job_id"]))
    return rejected


_AUTO_REJECT_CHECK_SECONDS = 3600


def run_auto_rejection_check(client: SupabaseRestClient, *, user_id: str) -> None:
    """Run the auto-rejection sweep at most hourly per session; leave a notice if it changed anything."""
    checked = st.session_state.get("auto_reject_checked_at")
    if checked is not None and time.monotonic() - checked < _AUTO_REJECT_CHECK_SECONDS:
        return
    st.session_state["auto_reject_checked_at"] = time.monotonic()
    try:
        job_ids = auto_reject_stale_applications(client, user_id=user_id)
    except PersistenceError:
        logging.exception("Automatic rejection of stale applications failed; it retries next hour")
        return
    if not job_ids:
        return
    # Lifecycle writes don't expire cached pages, and other sessions have no override.
    invalidate_supabase_read_cache()
    for job_id in job_ids:
        _record_dashboard_lifecycle_override(
            user_id, job_id, review_status="rejected", application_status="rejected",
        )
    st.session_state["auto_rejected_flash"] = st.session_state.get("auto_rejected_flash", 0) + len(job_ids)


def _open_closed_applications() -> None:
    st.session_state["_pending_app_page"] = "Applications"
    st.session_state["application_stage_filter"] = "Closed"
    st.session_state["_app_rerun_requested"] = True


def _render_auto_rejected_notice() -> None:
    _honor_app_rerun_request()
    count = st.session_state.pop("auto_rejected_flash", 0)
    if not count:
        return
    notice, action = st.columns([4, 1], vertical_alignment="center")
    notice.info(
        f"{count} application{'s were' if count != 1 else ' was'} marked rejected: still at Applied "
        f"{AUTO_REJECT_AFTER_DAYS} days after applying. If a company replies, use Undo rejection on its card."
    )
    action.button("Show closed", key="auto-rejected-open", on_click=_open_closed_applications)


def mark_applied(
    client: SupabaseRestClient,
    *,
    user_id: str,
    job_id: int,
    cv_version_id: int,
    job: DashboardJob,
) -> None:
    if job.id != job_id or not can_apply_job(job):
        raise PersistenceError("Rate this listing and generate a usable tailored CV before marking it applied.")
    transition_job_lifecycle(
        client, user_id=user_id, job_id=job_id, target="applied", cv_version_id=cv_version_id,
        job=job, has_current_fit=job.fit_score is not None,
    )


def record_past_application(
    client: SupabaseRestClient,
    *,
    user_id: str,
    job_id: int,
    cv_version_id: int,
    job: DashboardJob,
) -> None:
    """Record an application already sent to a listing the normal apply flow blocks."""
    transition_job_lifecycle(
        client, user_id=user_id, job_id=job_id, target="applied", cv_version_id=cv_version_id,
        job=job, has_current_fit=job.fit_score is not None, record_past_application=True,
    )


def _record_past_application_and_notify(
    client: SupabaseRestClient,
    *,
    user_id: str,
    job_id: int,
    cv_version_id: int,
    job: DashboardJob,
) -> None:
    try:
        record_past_application(client, user_id=user_id, job_id=job_id, cv_version_id=cv_version_id, job=job)
    except (PersistenceError, ValueError) as exc:
        st.session_state["application_action_error"] = str(exc)
        return
    st.session_state["applied_flash"] = f"{job.company} · {job.title} recorded as applied."


def _mark_applied_and_notify(
    client: SupabaseRestClient,
    *,
    user_id: str,
    job_id: int,
    cv_version_id: int,
    job: DashboardJob,
) -> None:
    """Mark a listing applied and stay on the current view with a notice.

    Staying put lets the user work through several listings in a row; the
    notice links to the Applications page for the one just applied to.
    """
    try:
        mark_applied(client, user_id=user_id, job_id=job_id, cv_version_id=cv_version_id, job=job)
    except (PersistenceError, ValueError) as exc:
        st.session_state["application_action_error"] = str(exc)
        return
    st.session_state["applied_flash"] = f"{job.company} · {job.title} marked as applied."


def _open_active_applications() -> None:
    # app.py applies this before drawing the page selector on the next full run.
    st.session_state["_pending_app_page"] = "Applications"
    st.session_state["application_stage_filter"] = "Active"
    st.session_state["_app_rerun_requested"] = True


def _honor_app_rerun_request() -> None:
    """Escalate a notice button's fragment rerun to the full run that switches pages.

    The notices' buttons sit inside fragments and use on_click callbacks, which
    run even though the notice is not drawn again; a callback cannot rerun the
    app itself, so it leaves this request for the fragment to act on.
    """
    if st.session_state.pop("_app_rerun_requested", False):
        _reload_app()


def archive_job(
    client: SupabaseRestClient,
    *,
    user_id: str,
    job_id: int,
    has_current_fit: bool = False,
    update_session_state: bool = True,
) -> None:
    transition_job_lifecycle(
        client, user_id=user_id, job_id=job_id, target="archived",
        has_current_fit=has_current_fit, update_session_state=update_session_state,
    )


def reopen_job(client: SupabaseRestClient, *, user_id: str, job_id: int, has_current_fit: bool = False) -> None:
    transition_job_lifecycle(
        client, user_id=user_id, job_id=job_id, target="reopen", has_current_fit=has_current_fit
    )


def archive_jobs(
    client: SupabaseRestClient,
    *,
    user_id: str,
    job_ids: list[int],
    update_session_state: bool = True,
) -> tuple[list[int], list[tuple[int, str]]]:
    """Archive each selected job, retaining partial results."""
    archived: list[int] = []
    failed: list[tuple[int, str]] = []
    for job_id in dict.fromkeys(int(value) for value in job_ids):
        try:
            archive_job(
                client, user_id=user_id, job_id=job_id,
                update_session_state=update_session_state,
            )
        except (PersistenceError, ValueError) as exc:
            failed.append((job_id, str(exc)))
        else:
            archived.append(job_id)
    return archived, failed


def start_bulk_archive(client: SupabaseRestClient, *, user_id: str, jobs: list[DashboardJob]) -> int:
    """Optimistically hide a selected cohort and archive it on a worker thread."""
    if st.session_state.get("bulk_archive_task"):
        return 0
    archiveable = [job for job in jobs if can_archive_job(job)]
    if not archiveable:
        return 0
    job_ids = [job.id for job in archiveable]
    future = _ARCHIVE_EXECUTOR.submit(
        archive_jobs, client, user_id=user_id, job_ids=job_ids, update_session_state=False
    )
    st.session_state["bulk_archive_task"] = {
        "future": future,
        "job_ids": job_ids,
        "previous_statuses": {job.id: job.review_status for job in archiveable},
        "labels": {job.id: f"{job.company} — {job.title}" for job in archiveable},
    }
    for job in archiveable:
        _record_dashboard_lifecycle_override(user_id, job.id, review_status="archived")
        st.session_state.pop(f"archive-select-{job.id}", None)
    return len(archiveable)


def _collect_bulk_archive_result(user_id: str, task: dict[str, Any]) -> dict[str, Any]:
    try:
        archived, failed = task["future"].result()
    except Exception:  # noqa: BLE001 - background task: report every listing as failed
        archived, failed = [], [(int(job_id), "Archive operation failed unexpectedly.") for job_id in task["job_ids"]]
    for job_id, _reason in failed:
        _record_dashboard_lifecycle_override(
            user_id, job_id, review_status=task["previous_statuses"][job_id]
        )
    labels = task.get("labels", {})
    return {
        "archived": len(archived),
        "failed": [(labels.get(job_id, f"Listing {job_id}"), reason) for job_id, reason in failed],
        "job_ids": task["job_ids"],
    }


def _finish_bulk_archive_ui() -> bool:
    result = st.session_state.get("bulk_archive_result")
    if result is None:
        return False
    st.session_state["bulk_archive_flash"] = result
    st.session_state.pop("bulk_archive_result", None)
    return True


@st.fragment(run_every="1s")
def _poll_bulk_archive_task(user_id: str) -> None:
    task = st.session_state.get("bulk_archive_task")
    if task:
        future: Future = task["future"]
        if not future.done():
            return
        result = _collect_bulk_archive_result(user_id, task)
        st.session_state["bulk_archive_result"] = result
        st.session_state.pop("bulk_archive_task", None)
        # The flash reports the result after the reload refills the page.
        _finish_bulk_archive_ui()
        _reload_app()
