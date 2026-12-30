"""Bulk rating, bulk archiving and pending-evidence retries."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Any

import streamlit as st

from matching.candidate_profile_persistence import (
    PersistenceError,
    SupabaseRestClient,
    invalidate_supabase_read_cache,
)
from matching.discovery_runtime import bun_command

from .dashboard_common import (
    MAX_PENDING_RETRY_BATCH,
    RATE_BATCH_SIZE,
    _plural,
    _reload_app,
    _select_section_jobs,
)
from .dashboard_context import (
    _hydrate_dashboard_job,
    _job_operation_busy,
    _record_dashboard_lifecycle_override,
    sync_dashboard_context,
)
from .dashboard_data import (
    DashboardJob,
    can_archive_job,
    can_rate_job,
    can_rerate_job,
    can_retry_pending_evidence,
    can_select_job,
    sort_dashboard_jobs,
)
from .dashboard_lifecycle import (
    _ARCHIVE_EXECUTOR,
    _collect_bulk_archive_result,
    _finish_bulk_archive_ui,
    start_bulk_archive,
)
from .manual_jd import (
    ManualJDOperationError,
    ManualJDValidationError,
    rate_job_with_manual_jd,
)


def run_pending_evidence_retry(job_ids: list[int], *, user_id: str) -> dict[str, Any]:
    """Run the existing bounded verifier/hydrator only after an explicit action."""
    ids = list(dict.fromkeys(int(job_id) for job_id in job_ids))
    if not ids or len(ids) > MAX_PENDING_RETRY_BATCH or any(job_id <= 0 for job_id in ids):
        raise ValueError(f"Choose between 1 and {MAX_PENDING_RETRY_BATCH} eligible jobs.")
    root = Path(__file__).resolve().parents[1]
    script = root / "tools" / "process_pending_job_evidence.ts"
    # Same resolution as discovery. The npm "bun" package under a skill's
    # node_modules can be an uninstalled placeholder that exists but cannot run.
    try:
        bun = bun_command()
    except RuntimeError as exc:
        raise RuntimeError("The local Bun runtime is unavailable for verification retries.") from exc
    environment = os.environ.copy()
    environment["PAIRROLE_USER_ID"] = user_id
    completed = subprocess.run(
        [str(bun), str(script), "--ids", ",".join(map(str, ids)), "--user-id", user_id],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr or ""
        missing = re.search(r"Selected job IDs were not found: ([\d, ]+)", detail)
        if missing:
            raise RuntimeError(f"Selected jobs were not found: {missing.group(1).strip()}. Refresh the dashboard and retry.")
        if "manual listing owned by another user" in detail:
            raise RuntimeError("The selection includes a manual listing owned by another user.")
        raise RuntimeError("The verification/evidence workflow could not complete. Check the local discovery log for details.")
    try:
        result = json.loads(completed.stdout)
    except (TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError("The verification workflow returned an invalid result.") from exc
    if not isinstance(result, dict) or not isinstance(result.get("jobs"), list):
        raise RuntimeError("The verification workflow returned an incomplete result.")
    return result


def pending_retry_cohorts(jobs: list[DashboardJob], attempted_ids: set[int] | None = None) -> tuple[list[DashboardJob], list[DashboardJob]]:
    """Split only the already-filtered, unresolved visible cohort for safe retries."""
    attempted = attempted_ids or set()
    retryable = [job for job in jobs if can_retry_pending_evidence(job) and job.id not in attempted]
    verification = [job for job in retryable if job.pending_category == "Verification needed"]
    evidence = [job for job in retryable if job.pending_category != "Verification needed"]
    return verification, evidence


def _bulk_rate_eligible(job: DashboardJob) -> bool:
    """Unrated listings ready to rate, and rated ones that can be re-rated."""
    return can_rate_job(job) or (job.fit_score is not None and can_rerate_job(job))


def rate_jobs(
    jobs: list[DashboardJob],
    client: SupabaseRestClient,
    *,
    user_id: str,
    cv_version_id: int,
    candidate_profile_id: int | None,
    failed_fingerprints: dict[int, str],
    progress_callback: Callable[[int, int], None] | None = None,
    result_callback: Callable[[DashboardJob, dict[str, Any]], None] | None = None,
) -> tuple[list[DashboardJob], int, list[tuple[DashboardJob, str]]]:
    """Rate selected jobs through the same Fit path as card actions.

    A listing that already has a current rating gets a fresh one, like the
    card's Re-rate button; others use the cached Fit path.
    """
    eligible = [job for job in jobs if _bulk_rate_eligible(job)]
    if candidate_profile_id is None:
        return [], 0, [(job, "No active CandidateProfile is available for rating.") for job in eligible]

    completed: list[DashboardJob] = []
    cache_hits = 0
    failed: list[tuple[DashboardJob, str]] = []
    for start in range(0, len(eligible), RATE_BATCH_SIZE):
        batch = eligible[start : start + RATE_BATCH_SIZE]
        for job in batch:
            try:
                job = _hydrate_dashboard_job(client, user_id=user_id, job=job, include_description=True)
                if not job.description:
                    raise PersistenceError("The verified job description is unavailable for rating.")
                result = rate_job_with_manual_jd(
                    client,
                    user_id=user_id,
                    cv_version_id=cv_version_id,
                    candidate_profile_id=candidate_profile_id,
                    job_id=job.id,
                    jd_text=job.description or "",
                    refresh=job.fit_score is not None,
                    current_fit_score=job.fit_score,
                )
            except (ManualJDOperationError, ManualJDValidationError, PersistenceError) as exc:
                if job.fit_fingerprint:
                    failed_fingerprints[job.id] = job.fit_fingerprint
                failed.append((job, str(exc)))
            else:
                failed_fingerprints.pop(job.id, None)
                completed.append(job)
                cache_hits += int(bool(result.get("cache_hit")))
                if result_callback:
                    result_callback(job, result)
        if progress_callback:
            progress_callback(min(start + len(batch), len(eligible)), len(eligible))
    return completed, cache_hits, failed


def _run_bulk_rating_task(
    jobs: list[DashboardJob],
    client: SupabaseRestClient,
    *,
    user_id: str,
    cv_version_id: int,
    candidate_profile_id: int | None,
    failed_fingerprints: dict[int, str],
) -> dict[str, Any]:
    fit_results: dict[int, dict[str, Any]] = {}
    score_changes: list[tuple[str, str, int | None, int]] = []

    def record(job: DashboardJob, result: dict[str, Any]) -> None:
        if job.fit_score is not None:
            score_changes.append((job.company, job.title, job.fit_score, int(result["fit_score"])))
        if result.get("unchanged"):
            # Same score as the card shows: nothing was saved, so the card stays as it is.
            return
        fit_results[job.id] = {
            "fit_fingerprint": result.get("fit_fingerprint") or job.fit_fingerprint,
            "_expected_fit_fingerprint": job.fit_fingerprint,
            "_expected_profile_id": candidate_profile_id,
            "fit_assessment_id": result.get("fit_assessment_id"),
            "fit_score": int(result["fit_score"]),
            "fit_strengths": tuple(result.get("strengths", [])),
            "fit_gaps": tuple(result.get("gaps", [])),
            "fit_rated_at": result.get("rated_at"),
        }

    completed, cache_hits, failed = rate_jobs(
        jobs,
        client,
        user_id=user_id,
        cv_version_id=cv_version_id,
        candidate_profile_id=candidate_profile_id,
        failed_fingerprints=failed_fingerprints,
        result_callback=record,
    )
    return {
        "completed_ids": [job.id for job in completed],
        "fit_results": fit_results,
        "failed": [(job.id, job.company, job.title, reason) for job, reason in failed],
        "cache_hits": cache_hits,
        "failed_fingerprints": failed_fingerprints,
        "score_changes": score_changes,
    }


def start_bulk_rating(
    jobs: list[DashboardJob],
    client: SupabaseRestClient,
    *,
    user_id: str,
    cv_version_id: int,
    candidate_profile_id: int | None,
    failed_fingerprints: dict[int, str],
) -> int:
    """Start selected Fit evaluations without blocking the dashboard thread."""
    if any(st.session_state.get(key) for key in ("bulk_archive_task", "bulk_rating_task", "bulk_rating_result")):
        return 0
    eligible = [job for job in jobs if _bulk_rate_eligible(job)]
    if not eligible:
        return 0
    job_ids = [job.id for job in eligible]
    future = _ARCHIVE_EXECUTOR.submit(
        _run_bulk_rating_task,
        eligible,
        client,
        user_id=user_id,
        cv_version_id=cv_version_id,
        candidate_profile_id=candidate_profile_id,
        failed_fingerprints=dict(failed_fingerprints),
    )
    st.session_state["bulk_rating_task"] = {
        "future": future, "job_ids": job_ids,
        "labels": {job.id: (job.company, job.title) for job in eligible},
    }
    for job_id in job_ids:
        st.session_state.pop(f"archive-select-{job_id}", None)
    return len(job_ids)


@st.fragment(run_every="1s")
def _poll_bulk_rating_task(user_id: str) -> None:
    task = st.session_state.get("bulk_rating_task")
    if task is None:
        return
    future: Future = task["future"]
    if not future.done():
        return
    # Applies the results, unlocks the cards and sets the flash shown after reload.
    _apply_bulk_rating_result(user_id)
    _reload_app()


def _collect_bulk_rating_result(task: dict[str, Any]) -> dict[str, Any]:
    try:
        return task["future"].result()
    except Exception:  # noqa: BLE001 - background task: report every listing as failed
        return {
            "completed_ids": [],
            "fit_results": {},
            "failed": [
                (job_id, *task.get("labels", {}).get(job_id, ("Listing", str(job_id))),
                 "Background rating failed unexpectedly.")
                for job_id in task["job_ids"]
            ],
            "cache_hits": 0,
            "failed_fingerprints": {},
        }


def _render_bulk_rating_status(user_id: str) -> None:
    result = st.session_state.get("bulk_rating_result")
    task = st.session_state.get("bulk_rating_task")
    if result is not None:
        st.caption(f"Ratings complete · {len(result['completed_ids'])} rated · {len(result['failed'])} failed.")
    elif task:
        st.caption(f"Rating {_plural(len(task['job_ids']), 'selected listing')}…")


def _apply_bulk_rating_result(user_id: str) -> bool:
    result = st.session_state.get("bulk_rating_result")
    task = st.session_state.get("bulk_rating_task")
    if result is None and task is not None:
        if not task["future"].done():
            return False
        result = _collect_bulk_rating_result(task)
        result["job_ids"] = task["job_ids"]
        st.session_state["bulk_rating_result"] = result
        st.session_state.pop("bulk_rating_task", None)
    if result is None:
        return False
    completed_count = len(result["completed_ids"])
    failed_fingerprints = {
        str(key): value
        for key, value in st.session_state.get("fit_failed_fingerprints", {}).items()
        if str(key).isdigit() and isinstance(value, str)
    }
    failed_fingerprints.update({
        str(key): value
        for key, value in result["failed_fingerprints"].items()
    })
    st.session_state["fit_failed_fingerprints"] = failed_fingerprints
    for job_id, fields in result["fit_results"].items():
        _record_dashboard_lifecycle_override(
            user_id, int(job_id), **fields, fit_attempt_failed=False
        )
    for job_id, _company, _title, _reason in result["failed"]:
        if int(job_id) not in result["fit_results"]:
            fingerprint = failed_fingerprints.get(str(job_id))
            _record_dashboard_lifecycle_override(
                user_id, int(job_id), fit_attempt_failed=True, fit_fingerprint=fingerprint,
            )
    for job_id in result["job_ids"]:
        st.session_state.pop(f"archive-select-{job_id}", None)
    st.session_state["bulk_rate_flash"] = {
        "rated": completed_count,
        "score_changes": list(result.get("score_changes", [])),
        "cache_hits": result["cache_hits"],
        "failed": [(company, title, reason) for _, company, title, reason in result["failed"]],
    }
    st.session_state.pop("bulk_rating_result", None)
    return True


def _pending_result_summary(result: dict[str, Any]) -> str:
    rows = result.get("jobs", [])
    total = len(rows)
    active = sum(row.get("availability") == "active" for row in rows)
    expired = sum(row.get("availability") == "expired" for row in rows)
    unresolved = total - active - expired
    incompatible = sum(
        row.get("availability") == "active" and isinstance(row.get("eligibility"), dict)
        and (
            row["eligibility"].get("role") in {"unrelated", "excluded"}
            or any(row["eligibility"].get(key) == "ineligible" for key in ("location", "language", "employment_type", "seniority"))
        )
        for row in rows
    )
    if total == 1:
        if expired:
            return "Listing confirmed expired. It has been removed from Pending."
        if active:
            if incompatible:
                return "Verified live, but incompatible with the active SearchProfile. It remains in history."
            if isinstance(rows[0].get("eligibility"), dict) and rows[0]["eligibility"].get("actionable") is False:
                return "Verified live; the SearchProfile eligibility evidence is still unresolved."
            return "Verified live; eligibility and JD state were refreshed."
        return "Not verified automatically. Open the listing to check whether the exact requisition is still live."
    return f"{total} checked · {active} verified live · {expired} expired · {incompatible} ineligible · {unresolved} still unresolved."


def _retry_pending_jobs(jobs: list[DashboardJob], *, user_id: str, bulk: bool = False) -> None:
    """Start a verification/evidence retry in the background; the poller reports it."""
    if st.session_state.get("pending_retry_task"):
        st.info("A verification check is already running.")
        return
    if not jobs or any(not can_retry_pending_evidence(job) for job in jobs):
        st.error("This selection is no longer eligible for a retry. Refresh the dashboard and try again.")
        return
    job_ids = [job.id for job in jobs]
    st.session_state["pending_retry_task"] = {
        "future": _ARCHIVE_EXECUTOR.submit(run_pending_evidence_retry, job_ids, user_id=user_id),
        "job_ids": job_ids,
        "bulk": bulk,
    }
    st.rerun(scope="fragment")


def _collect_pending_retry_task(task: dict[str, Any]) -> None:
    try:
        result = task["future"].result()
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        message = str(exc) if isinstance(exc, RuntimeError) else "The verification/evidence workflow could not complete."
        st.session_state["pending_retry_error"] = f"{message} No Fit evaluation was started."
        return
    except Exception:
        logging.exception("Pending evidence retry failed unexpectedly")
        st.session_state["pending_retry_error"] = "The verification/evidence workflow could not complete. No Fit evaluation was started."
        return
    if task["bulk"]:
        # Only successful bulk checks are skipped later, so failures can be retried.
        attempted = {int(value) for value in st.session_state.get("pending_bulk_attempted_ids", []) if str(value).isdigit()}
        attempted.update(task["job_ids"])
        st.session_state["pending_bulk_attempted_ids"] = sorted(attempted)
    st.session_state["pending_retry_flash"] = _pending_result_summary(result)


@st.fragment(run_every="1s")
def _poll_pending_retry_task() -> None:
    task = st.session_state.get("pending_retry_task")
    if not task or not task["future"].done():
        return
    st.session_state.pop("pending_retry_task", None)
    _collect_pending_retry_task(task)
    _reload_app()


def _render_pending_bulk_actions(jobs: list[DashboardJob], *, user_id: str) -> None:
    attempted = {int(value) for value in st.session_state.get("pending_bulk_attempted_ids", []) if str(value).isdigit()}
    verification, evidence = pending_retry_cohorts(jobs, attempted)
    skipped = len([job for job in jobs if job.id in attempted])
    if not verification and not evidence:
        if skipped:
            st.info(f"All {skipped} retryable visible jobs have already been checked in this session.")
        return
    st.markdown("#### Resolve visible jobs")
    already = f" {skipped} already checked this session." if skipped else ""
    st.caption(f"Retries use the existing liveness and JD-evidence pipeline. Maximum 25 per action; no AI Fit runs.{already}")
    columns = st.columns(2)
    for column, label, cohort in (
        (columns[0], "Retry verification", verification),
        (columns[1], "Retry evidence", evidence),
    ):
        if not cohort:
            continue
        selected = sort_dashboard_jobs(cohort)[:MAX_PENDING_RETRY_BATCH]
        scope = f"{len(selected)} of {len(cohort)} visible" if len(cohort) > len(selected) else f"{len(selected)} visible"
        with column:
            st.caption(scope)
            busy = bool(st.session_state.get("busy_job_id") or st.session_state.get("pending_retry_task"))
            if st.button(f"{label} ({len(selected)})", key=f"bulk-{label}", disabled=busy):
                _retry_pending_jobs(selected, user_id=user_id, bulk=True)


def _render_bulk_actions(
    jobs: list[DashboardJob],
    *,
    client: SupabaseRestClient,
    user_id: str,
    cv_version_id: int,
    active_profile_id: int | None,
    server_paged: bool = False,
) -> None:
    selected = [
        job.id for job in jobs
        if can_select_job(job) and st.session_state.get(f"archive-select-{job.id}", False)
    ]
    st.caption("Select listings on their cards, then choose an action.")
    archive_column, rate_column, update_column = st.columns([1, 1, 0.8])
    operation_busy = bool(
        st.session_state.get("busy_job_id")
        or st.session_state.get("tailored_cv_busy_job_id")
        or st.session_state.get("bulk_archive_task")
        or st.session_state.get("bulk_rating_task")
    )
    with archive_column:
        with st.container(key="archive-action-selected"):
            archive_clicked = st.button("Archive selected", key="archive-selected-jobs", disabled=operation_busy)
    with rate_column:
        rate_clicked = st.button(
            "Rate selected", key="rate-selected-jobs", disabled=operation_busy,
            help="Rate selected listings. Already-rated listings get a fresh rating that replaces their score.",
        )
    with update_column:
        update_clicked = st.button(
            "Update view",
            key="update-dashboard-view",
            icon=":material/refresh:",
            help="Apply completed archive/rating results and load changed listings.",
            type="primary" if st.session_state.get("dashboard_pending_refresh_count") or st.session_state.get("bulk_archive_result") or st.session_state.get("bulk_rating_result") else "secondary",
            disabled=operation_busy,
        )
    if update_clicked:
        batch_updated = _apply_bulk_rating_result(user_id)
        archive_task = st.session_state.get("bulk_archive_task")
        if archive_task:
            if archive_task["future"].done():
                st.session_state["bulk_archive_result"] = _collect_bulk_archive_result(user_id, archive_task)
                st.session_state.pop("bulk_archive_task", None)
                batch_updated = _finish_bulk_archive_ui() or batch_updated
            else:
                st.toast("The archive batch is still running.")
                return
        batch_updated = _finish_bulk_archive_ui() or batch_updated
        if server_paged:
            # The paged view is read fresh on every full run; reload it.
            invalidate_supabase_read_cache()
            st.session_state.pop("dashboard_pending_refresh_count", None)
            st.session_state.get("dashboard_background_checks", {}).get((client.base_url, user_id), {}).pop("error", None)
            _reload_app()
        try:
            with st.spinner("Checking for changed listings…", show_time=False):
                updated_count = sync_dashboard_context(client, user_id)
        except PersistenceError as exc:
            st.error(str(exc))
            return
        st.session_state.pop("dashboard_pending_refresh_count", None)
        st.session_state.get("dashboard_background_checks", {}).get((client.base_url, user_id), {}).pop("error", None)
        if updated_count:
            st.toast(f"Updated {updated_count} changed listing{'s' if updated_count != 1 else ''}.")
        else:
            if not batch_updated:
                st.toast("Everything is up to date.")
        st.rerun(scope="fragment")
    if confirm_ids := st.session_state.get("bulk_archive_confirm_ids"):
        cv_count = sum(job.tailored_artifact_available for job in jobs if job.id in confirm_ids)
        st.warning(
            f"{cv_count} of the {len(confirm_ids)} selected listing{'s' if len(confirm_ids) != 1 else ''} "
            f"{'has a tailored CV' if cv_count == 1 else 'have tailored CVs'}. Archiving permanently deletes "
            f"{'it' if cv_count == 1 else 'them'}; restoring the listings later won't bring "
            f"{'it' if cv_count == 1 else 'them'} back."
        )
        confirm_column, cancel_column = st.columns(2)
        with confirm_column:
            confirmed = st.button("Archive and delete CVs", key="archive-selected-confirm", type="primary")
        with cancel_column:
            cancelled = st.button("Cancel", key="archive-selected-cancel")
        if confirmed:
            st.session_state.pop("bulk_archive_confirm_ids", None)
            start_bulk_archive(client, user_id=user_id, jobs=[job for job in jobs if job.id in confirm_ids])
            st.rerun(scope="fragment")
        if cancelled:
            st.session_state.pop("bulk_archive_confirm_ids", None)
            st.rerun(scope="fragment")
    if not archive_clicked and not rate_clicked:
        return
    if not selected:
        st.info("Select at least one listing first.")
        return

    selected_jobs = [job for job in jobs if job.id in selected]
    if archive_clicked:
        archiveable_jobs = [job for job in selected_jobs if can_archive_job(job)]
        if not archiveable_jobs:
            st.info("None of the selected listings can be archived from their current state.")
            return
        if any(job.tailored_artifact_available for job in archiveable_jobs):
            # Archiving deletes tailored CVs of unapplied listings; ask first.
            st.session_state["bulk_archive_confirm_ids"] = [job.id for job in archiveable_jobs]
            st.rerun(scope="fragment")
        start_bulk_archive(client, user_id=user_id, jobs=archiveable_jobs)
        st.rerun(scope="fragment")
    else:
        rateable = [job for job in selected_jobs if _bulk_rate_eligible(job)]
        if not rateable:
            st.info("None of the selected listings has a verified full JD ready to rate.")
            return
        failed_fingerprints: dict[int, str] = {
            int(job_id): str(fingerprint)
            for job_id, fingerprint in st.session_state.get("fit_failed_fingerprints", {}).items()
            if str(job_id).isdigit() and isinstance(fingerprint, str)
        }
        start_bulk_rating(
            rateable,
            client,
            user_id=user_id,
            cv_version_id=cv_version_id,
            candidate_profile_id=active_profile_id,
            failed_fingerprints=failed_fingerprints,
        )
    st.rerun(scope="fragment")


def _render_section_selection(label: str, jobs: list[DashboardJob]) -> None:
    selectable = [job for job in jobs if can_select_job(job) and not _job_operation_busy(job.id)]
    if not selectable:
        return
    job_ids = [job.id for job in selectable]
    state_key = f"select-all-{label}"
    st.session_state[state_key] = all(
        bool(st.session_state.get(f"archive-select-{job_id}", False)) for job_id in job_ids
    )
    st.checkbox(
        f"Select all in {label}",
        key=state_key,
        on_change=_select_section_jobs,
        args=(job_ids, state_key),
    )
