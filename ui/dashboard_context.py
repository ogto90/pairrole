"""Loading, caching and refreshing the dashboard's job data."""

from __future__ import annotations

import logging
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any
from urllib.parse import urlencode

import streamlit as st

from matching.candidate_profile import CandidateProfile
from matching.candidate_profile_persistence import (
    PersistenceError,
    SupabaseRestClient,
    invalidate_supabase_read_cache,
    supabase_card_revision,
    supabase_data_revision,
)
from matching.holistic_matcher import (
    DEFAULT_MODEL,
    VerifiedJob,
    candidate_projection_sha256,
    evaluation_fingerprint,
)
from matching.job_description import classify_job_description
from matching.job_metadata_overrides import (
    load_job_metadata_overrides,
    resolve_effective_job_metadata,
)

from .dashboard_common import (
    MATCHER_VERSION,
    _cache_plain_data,
)
from .dashboard_data import (
    DashboardJob,
    merge_dashboard_rows,
    sort_dashboard_jobs,
)
from .preference_override import load_preference_overrides

_CONTEXT_READ_EXECUTOR = ThreadPoolExecutor(max_workers=6, thread_name_prefix="dashboard-read")
_SUMMARY_REFRESH_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dashboard-summary")
_SUMMARY_REFRESH_LOCK = Lock()
_SUMMARY_REFRESH_FUTURES: dict[tuple[str, str], Future] = {}


def _get_rows(client: SupabaseRestClient, table: str, params: dict[str, str]) -> list[dict[str, Any]]:
    rows = client.get_json(f"/rest/v1/{table}?{urlencode(params)}")
    if not isinstance(rows, list):
        raise PersistenceError(f"Supabase returned invalid {table} data.")
    return rows


def _get_all_job_rows(client: SupabaseRestClient, params: dict[str, str]) -> list[dict[str, Any]]:
    """Page through all visible jobs instead of silently stopping at PostgREST's row cap."""
    page_size = 500
    rows: list[dict[str, Any]] = []
    last_id = 0
    while True:
        page_params = {**params, "id": f"gt.{last_id}", "order": "id.asc", "limit": str(page_size)}
        page = _get_rows(client, "jobs", page_params)
        for row in page:
            try:
                job_id = int(row["id"])
            except (KeyError, TypeError, ValueError) as exc:
                raise PersistenceError("Supabase returned an invalid job ID while loading the dashboard.") from exc
            if job_id <= last_id:
                raise PersistenceError("Supabase returned unordered jobs while loading the dashboard.")
            last_id = job_id
            rows.append(row)
        if len(page) < page_size:
            return rows


def _get_all_assessment_rows(client: SupabaseRestClient, params: dict[str, str]) -> list[dict[str, Any]]:
    """Read all score-cache generations for this user, including inactive CV profiles."""
    page_size = 500
    rows: list[dict[str, Any]] = []
    last_id = 0
    while True:
        page_params = {**params, "id": f"gt.{last_id}", "order": "id.asc", "limit": str(page_size)}
        page = _get_rows(client, "job_match_assessments", page_params)
        for row in page:
            try:
                assessment_id = int(row["id"])
            except (KeyError, TypeError, ValueError) as exc:
                raise PersistenceError("Supabase returned an invalid Fit assessment ID.") from exc
            if assessment_id <= last_id:
                raise PersistenceError("Supabase returned unordered Fit assessments.")
            last_id = assessment_id
            rows.append(row)
        if len(page) < page_size:
            return rows


@st.cache_data(max_entries=32, show_spinner=False)
def _load_dashboard_context_cached(
    _client: SupabaseRestClient,
    user_id: str | None,
    project_url: str,
    data_revision: int | tuple[int, int],
) -> tuple[list[dict[str, Any]], int | None, str, int, str]:
    """Keep the read model until an explicit/local-write revision invalidates it."""
    context = _load_dashboard_context_uncached(_client, user_id)
    return ([_cache_plain_data(job) for job in context[0]], *context[1:])


def load_dashboard_context(client: SupabaseRestClient, user_id: str | None = None) -> tuple[list[DashboardJob], int | None, str, int, str]:
    """Load the per-user read model until a local write or explicit refresh invalidates it."""
    context = _load_dashboard_context_cached(
        client,
        user_id,
        client.base_url,
        (supabase_data_revision(), supabase_card_revision()),
    )
    jobs = [
        _dashboard_job_from_cache(job) if isinstance(job, dict) else job
        for job in context[0]
    ]
    context = (jobs, *context[1:])
    if user_id:
        overrides = st.session_state.get("dashboard_lifecycle_overrides", {}).get(user_id, {})
        if overrides:
            jobs = [
                replace(job, **_dashboard_job_overrides(user_id, job.id, job=job))
                for job in context[0]
            ]
            return (jobs, *context[1:])
    return context


def _dashboard_job_from_cache(value: dict[str, Any]) -> DashboardJob:
    tuple_fields = (
        "source_metadata_quality_issues",
        "fit_strengths",
        "fit_gaps",
        "metadata_quality_issues",
        "preference_override_fields",
    )
    payload = dict(value)
    for field in tuple_fields:
        if field in payload:
            payload[field] = tuple(payload[field] or ())
    return DashboardJob(**payload)


def get_dashboard_jobs_snapshot(user_id: str) -> list[DashboardJob] | None:
    """Return jobs already loaded during this Streamlit session, if available."""
    snapshots = st.session_state.get("dashboard_jobs_snapshot_by_user", {})
    return snapshots.get(user_id)


def get_dashboard_context_snapshot(user_id: str) -> tuple[list[DashboardJob], int | None, str, int, str] | None:
    snapshots = st.session_state.get("dashboard_context_snapshot_by_user", {})
    context = snapshots.get(user_id)
    revisions = st.session_state.setdefault("dashboard_context_revision_by_user", {})
    if context is not None:
        saved_revision = revisions.setdefault(user_id, supabase_data_revision())
        if saved_revision != supabase_data_revision():
            return None
    return context


def save_dashboard_context_snapshot(
    user_id: str,
    context: tuple[list[DashboardJob], int | None, str, int, str],
    *,
    change_cursor: str | None = None,
) -> None:
    st.session_state.setdefault("dashboard_context_snapshot_by_user", {})[user_id] = context
    st.session_state.setdefault("dashboard_jobs_snapshot_by_user", {})[user_id] = context[0]
    st.session_state.setdefault("dashboard_context_revision_by_user", {})[user_id] = supabase_data_revision()
    st.session_state.setdefault("dashboard_change_cursor_by_user", {})[user_id] = (
        change_cursor or (datetime.now(UTC) - timedelta(seconds=2)).isoformat()
    )


def save_dashboard_jobs_snapshot(user_id: str, jobs: list[DashboardJob]) -> None:
    st.session_state.setdefault("dashboard_jobs_snapshot_by_user", {})[user_id] = jobs


_FIT_OVERRIDE_FIELDS = {
    "fit_score", "fit_assessment_id", "fit_fingerprint", "fit_strengths", "fit_gaps", "fit_rated_at", "fit_attempt_failed",
    "description", "description_kind",
}


def _without_fit_override(fields: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in fields.items() if key not in _FIT_OVERRIDE_FIELDS
            and not (key == "review_status" and value == "rated")}


def _record_dashboard_lifecycle_override(user_id: str, job_id: int, **fields: Any) -> None:
    """Keep a just-updated user's card responsive without reloading every job row."""
    try:
        expected = fields.pop("_expected_fit_fingerprint", fields.get("fit_fingerprint"))
        expected_profile = fields.pop("_expected_profile_id", None)
        context = st.session_state.get("dashboard_context_snapshot_by_user", {}).get(user_id)
        if expected_profile is not None and context is not None and context[1] != expected_profile:
            return
        jobs = st.session_state.get("dashboard_jobs_snapshot_by_user", {}).get(user_id)
        current = next((job for job in (jobs or []) if job.id == job_id), None)
        if ("fit_score" in fields or "fit_attempt_failed" in fields) and (
            not fields.get("fit_fingerprint")
            or (current is not None and current.fit_fingerprint not in {expected, fields["fit_fingerprint"]})
        ):
            fields = _without_fit_override(fields)
        all_overrides = st.session_state.setdefault("dashboard_lifecycle_overrides", {})
        user_overrides = all_overrides.setdefault(user_id, {})
        previous = user_overrides.get(job_id, {})
        user_overrides[job_id] = {**previous, **fields}
        snapshots = st.session_state.get("dashboard_jobs_snapshot_by_user", {})
        jobs = snapshots.get(user_id)
        if jobs is not None:
            updated_jobs = [
                replace(job, **fields) if int(job.id) == job_id else job
                for job in jobs
            ]
            snapshots[user_id] = updated_jobs
            contexts = st.session_state.get("dashboard_context_snapshot_by_user", {})
            context = contexts.get(user_id)
            if context is not None:
                contexts[user_id] = (updated_jobs, *context[1:])
    except Exception:  # noqa: BLE001 - no UI session; persistence stays authoritative
        # Lifecycle persistence remains authoritative outside an active UI session.
        return


def _dashboard_job_overrides(user_id: str, job_id: int, *, job: DashboardJob | None = None) -> dict[str, Any]:
    overrides = st.session_state.get("dashboard_lifecycle_overrides", {}).get(user_id, {})
    fields = dict(overrides.get(job_id, {}))
    if job is not None and ("fit_score" in fields or "fit_fingerprint" in fields or "fit_attempt_failed" in fields):
        if not fields.get("fit_fingerprint") or fields["fit_fingerprint"] != job.fit_fingerprint:
            fields = _without_fit_override(fields)
    return fields


def reconcile_dashboard_overrides(user_id: str, job_ids: set[int]) -> None:
    """A successful authoritative read retires temporary updates for those rows."""
    overrides = st.session_state.get("dashboard_lifecycle_overrides", {}).get(user_id, {})
    pending = st.session_state.get("bulk_archive_task") or {}
    pending_ids = set(pending.get("job_ids", []))
    for job_id in job_ids:
        previous = overrides.pop(job_id, {})
        if job_id in pending_ids and previous.get("review_status") == "archived":
            overrides[job_id] = {"review_status": "archived"}


def refresh_dashboard_data(user_id: str) -> None:
    invalidate_supabase_read_cache()
    try:
        st.session_state.get("dashboard_lifecycle_overrides", {}).pop(user_id, None)
        st.session_state.get("dashboard_jobs_snapshot_by_user", {}).pop(user_id, None)
        st.session_state.get("dashboard_context_snapshot_by_user", {}).pop(user_id, None)
    except Exception:  # noqa: BLE001 - no UI session to clear
        return


def _changed_job_ids_since(client: SupabaseRestClient, user_id: str, cursor: str, *, ui_state=None) -> tuple[set[int], bool]:
    """Read only changed-row keys; the boolean means profile context changed globally."""
    changed_ids: set[int] = set()
    state = st.session_state if ui_state is None else ui_state
    state["dashboard_jobs_timestamp_unavailable"] = False
    sources = (
        ("jobs", "updated_at", {}),
        ("applications", "updated_at", {"user_id": f"eq.{user_id}"}),
        ("job_reviews", "updated_at", {"user_id": f"eq.{user_id}"}),
        ("job_metadata_overrides", "updated_at", {"user_id": f"eq.{user_id}"}),
        ("user_job_verifications", "checked_at", {"user_id": f"eq.{user_id}"}),
        ("user_job_work_model_verifications", "verified_at", {"user_id": f"eq.{user_id}"}),
        ("user_job_location_verifications", "verified_at", {"user_id": f"eq.{user_id}"}),
        ("user_job_employment_type_verifications", "verified_at", {"user_id": f"eq.{user_id}"}),
        ("job_match_assessments", "created_at", {"user_id": f"eq.{user_id}", "matcher_version": f"eq.{MATCHER_VERSION}"}),
        ("cv_versions", "created_at", {"user_id": f"eq.{user_id}", "is_base": "eq.false"}),
        ("cv_versions", "artifacts_deleted_at", {"user_id": f"eq.{user_id}", "is_base": "eq.false"}),
    )
    for table, timestamp_column, filters in sources:
        job_column = "job_id:id" if table == "jobs" else "job_id"
        tie_breaker = "id" if table in {"jobs", "applications", "job_reviews", "job_match_assessments", "cv_versions"} else "job_id"
        offset = 0
        while True:
            try:
                rows = _get_rows(client, table, {
                    "select": f"{job_column},{timestamp_column}",
                    **filters,
                    timestamp_column: f"gt.{cursor}",
                    "order": f"{timestamp_column}.asc,{tie_breaker}.asc",
                    "limit": "500",
                    "offset": str(offset),
                })
            except PersistenceError as exc:
                message = str(exc)
                if table == "jobs" and "updated_at" in message and any(code in message for code in ("42703", "PGRST204")):
                    state["dashboard_jobs_timestamp_unavailable"] = True
                    break
                if table == "user_job_employment_type_verifications" and any(code in message.lower() for code in ("pgrst205", "42p01", "404")):
                    state["employment_type_verification_unavailable"] = True
                    break
                raise
            changed_ids.update(
                int(row["job_id"]) for row in rows
                if row.get("job_id") is not None and str(row["job_id"]).isdigit()
            )
            if len(rows) < 500:
                break
            offset += len(rows)

    profile_context_changed = bool(_get_rows(client, "search_profiles", {
        "select": "id", "user_id": f"eq.{user_id}", "updated_at": f"gt.{cursor}", "limit": "1",
    }))
    return changed_ids, profile_context_changed


def sync_dashboard_context(client: SupabaseRestClient, user_id: str) -> int:
    """Check change markers and merge only changed job cards into the session snapshot."""
    context = get_dashboard_context_snapshot(user_id)
    if context is None:
        context = load_dashboard_context(client, user_id)
        save_dashboard_context_snapshot(user_id, context)
        return len(context[0])

    cursor = st.session_state.get("dashboard_change_cursor_by_user", {}).get(user_id)
    if not cursor:
        save_dashboard_context_snapshot(user_id, context)
        return 0
    next_cursor = (datetime.now(UTC) - timedelta(seconds=2)).isoformat()
    try:
        changed_ids, global_change = _changed_job_ids_since(client, user_id, cursor)
    except PersistenceError as exc:
        if "updated_at" in str(exc).lower():
            raise PersistenceError("Incremental refresh needs the jobs.updated_at migration applied first.") from exc
        raise

    active_cv = client.resolve_active_base_cv(user_id)
    profile_rows = client.list_profiles(user_id, active_cv.id)
    active_profiles = [row for row in profile_rows if row.get("is_active") is True]
    current_profile_id = int(active_profiles[0]["id"]) if len(active_profiles) == 1 else None
    global_change = global_change or current_profile_id != context[1] or active_cv.id != context[3]

    if global_change:
        refresh_dashboard_data(user_id)
        context = load_dashboard_context(client, user_id)
        save_dashboard_context_snapshot(user_id, context, change_cursor=next_cursor)
        return len(context[0])

    if changed_ids:
        delta = _load_dashboard_context_rows(client, user_id, job_ids=changed_ids)
        reconcile_dashboard_overrides(user_id, changed_ids)
        delta_jobs = [
            replace(job, **_dashboard_job_overrides(user_id, job.id, job=job))
            for job in delta[0]
        ]
        by_id = {job.id: job for job in context[0]}
        changed_count = sum(by_id.get(job.id) != job for job in delta_jobs)
        by_id.update({job.id: job for job in delta_jobs})
        merged = sort_dashboard_jobs(by_id.values())
        context = (merged, *context[1:])
        save_dashboard_context_snapshot(user_id, context, change_cursor=next_cursor)
        return changed_count

    st.session_state.setdefault("dashboard_change_cursor_by_user", {})[user_id] = next_cursor
    return 0


def _load_dashboard_context_uncached(client: SupabaseRestClient, user_id: str | None = None) -> tuple[list[DashboardJob], int | None, str, int, str]:
    return _load_dashboard_context_rows(client, user_id)


def _load_optional_verifications(client, table: str, params: dict[str, str]) -> tuple[list[dict[str, Any]], bool]:
    try:
        return _get_rows(client, table, params), False
    except PersistenceError as exc:
        message = str(exc).lower()
        if table not in message or not any(code in message for code in ("pgrst205", "42p01", "404")):
            raise
        return [], True


def _load_current_assessments(client, params: dict[str, str]) -> list[dict[str, Any]]:
    # List decisions need identity, score and freshness, not assessment narratives.
    return _get_all_assessment_rows(
        client,
        {"select": "id,job_id,candidate_profile_id,fit_score,evaluation_fingerprint,created_at,matcher_version", **params},
    )


def _load_dashboard_profile_context(client, user_id):
    """Read profile inputs together; callers may reuse them for one DB revision."""
    cv = client.resolve_active_base_cv(user_id) if user_id else client.resolve_active_base_cv()
    profiles = client.list_profiles(cv.user_id, cv.id)
    active_profiles = [row for row in profiles if row.get("is_active") is True]
    active_profile_id = int(active_profiles[0]["id"]) if len(active_profiles) == 1 else None
    candidate_profile = (
        CandidateProfile.model_validate(active_profiles[0]["profile_json"])
        if active_profile_id is not None
        else None
    )
    search_profiles = _get_rows(
        client,
        "search_profiles",
        {"select": "id,definition", "user_id": f"eq.{cv.user_id}", "is_active": "eq.true", "limit": "2"},
    )
    search_profile = search_profiles[0] if len(search_profiles) == 1 else None

    return cv, active_profile_id, candidate_profile, search_profile


def _load_dashboard_context_rows(
    client: SupabaseRestClient,
    user_id: str | None = None,
    *,
    job_ids: set[int] | None = None,
    ui_state: dict[str, Any] | None = None,
    summary_only: bool = False,
    profile_cache: dict | None = None,
    profile_revision: int | None = None,
) -> tuple[list[DashboardJob], int | None, str, int, str]:
    """Load the current user's read-only dashboard context and rows."""

    state = st.session_state if ui_state is None else ui_state
    cache_key = (getattr(client, "base_url", ""), user_id, profile_revision)
    if profile_cache is not None and profile_revision is not None:
        if cache_key not in profile_cache:
            # Bound memory to the current revision of this rebuild run.
            profile_cache.clear()
            profile_cache[cache_key] = _load_dashboard_profile_context(client, user_id)
        cv, active_profile_id, candidate_profile, search_profile = profile_cache[cache_key]
    else:
        cv, active_profile_id, candidate_profile, search_profile = _load_dashboard_profile_context(client, user_id)

    job_filters = {
        "or": f"(manual_owner_user_id.is.null,manual_owner_user_id.eq.{cv.user_id})",
    }
    if job_ids is not None:
        if not job_ids:
            return [], active_profile_id, cv.user_id, cv.id, cv.storage_bucket
        job_filters["id"] = "in.(" + ",".join(str(value) for value in sorted(job_ids)) + ")"
    try:
        job_select = "id,source,company,title,location,remote_scope,employment_type,source_url,application_url,description,description_kind,availability_status,posted_at,first_seen_at,last_seen_at,updated_at,manual_owner_user_id"
        if job_ids is None:
            jobs = _get_all_job_rows(client, {"select": job_select, **job_filters})
        else:
            jobs = _get_rows(client, "jobs", {"select": job_select, **job_filters})
    except PersistenceError as exc:
        message = str(exc).lower()
        missing_column = False
        if "updated_at" in message:
            job_select = job_select.replace(",updated_at", "")
            missing_column = True
        if "employment_type" in message:
            job_select = job_select.replace("employment_type,", "")
            missing_column = True
        if not missing_column:
            raise
        if job_ids is None:
            jobs = _get_all_job_rows(client, {"select": job_select, **job_filters})
        else:
            jobs = _get_rows(client, "jobs", {"select": job_select, **job_filters})
    job_scope = (
        {"job_id": "in.(" + ",".join(str(value) for value in sorted(job_ids)) + ")"}
        if job_ids is not None else {}
    )
    scoped_user = {"user_id": f"eq.{cv.user_id}", **job_scope}
    read_futures = {
        "metadata": _CONTEXT_READ_EXECUTOR.submit(
            load_job_metadata_overrides, client, user_id=cv.user_id, job_ids=job_ids
        ),
        "preference_overrides": _CONTEXT_READ_EXECUTOR.submit(
            load_preference_overrides, client, user_id=cv.user_id,
            job_ids=(int(row["id"]) for row in jobs if row.get("id") is not None),
        ),
        **({} if summary_only else {"applications": _CONTEXT_READ_EXECUTOR.submit(_get_rows, client, "applications", {
            "select": "job_id,status,terminal_at,applied_at,interview_at,offer_at,hired_at,rejected_at,withdrawn_at,status_changed_at,updated_at,created_at",
            **scoped_user, "order": "updated_at.desc",
        })}),
        **({} if summary_only else {"reviews": _CONTEXT_READ_EXECUTOR.submit(_get_rows, client, "job_reviews", {
            "select": "job_id,status,updated_at,created_at", **scoped_user, "order": "updated_at.desc",
        })}),
        "user_verifications": _CONTEXT_READ_EXECUTOR.submit(_load_optional_verifications, client, "user_job_verifications", {
            "select": "job_id,verification_status,verification_reason,checked_at", **scoped_user,
        }),
        "location_verifications": _CONTEXT_READ_EXECUTOR.submit(_load_optional_verifications, client, "user_job_location_verifications", {
            "select": "job_id,location_status,verified_at", **scoped_user,
        }),
        "employment_type_verifications": _CONTEXT_READ_EXECUTOR.submit(_load_optional_verifications, client, "user_job_employment_type_verifications", {
            "select": "job_id,employment_type,decision,jd_sha256,verified_at", **scoped_user,
        }),
        **({} if summary_only else {"tailored_versions": _CONTEXT_READ_EXECUTOR.submit(_get_rows, client, "cv_versions", {
            "select": "id,job_id,storage_bucket,file_path,pdf_file_path,tex_file_path,tailoring_fingerprint,created_at,expires_at,artifacts_deleted_at",
            "user_id": f"eq.{cv.user_id}", "is_base": "eq.false",
            "source_cv_version_id": f"eq.{cv.id}", "order": "created_at.desc", **job_scope,
        })}),
    }
    assessment_future = None
    if active_profile_id is not None and not summary_only:
        assessment_params = {
            "user_id": f"eq.{cv.user_id}",
            "matcher_version": f"eq.{MATCHER_VERSION}",
            **job_scope,
        }
        assessment_future = _CONTEXT_READ_EXECUTOR.submit(_load_current_assessments, client, assessment_params)

    metadata_overrides = read_futures["metadata"].result()
    current_fingerprints: dict[int, str] = {}
    candidate_digest = candidate_projection_sha256(candidate_profile) if candidate_profile is not None else None
    if candidate_profile is not None:
        for row in jobs:
            description = row.get("description")
            if not description or classify_job_description(description, str(row.get("description_kind") or "missing")) != "full":
                continue
            job_id = int(row["id"])
            effective = resolve_effective_job_metadata(
                row.get("company"), row.get("title"), metadata_overrides.get(job_id)
            )
            verified = VerifiedJob(
                title=effective.title,
                company=effective.company,
                description=str(description),
                source_url=row.get("application_url") or row.get("source_url") or f"manual://job/{job_id}",
                location=row.get("location"),
                remote_scope=row.get("remote_scope"),
            )
            current_fingerprints[job_id] = evaluation_fingerprint(
                candidate_profile=candidate_profile,
                job=verified,
                matcher_version=MATCHER_VERSION,
                model=DEFAULT_MODEL,
                candidate_projection_digest=candidate_digest,
            )
    applications = read_futures["applications"].result() if not summary_only else []
    reviews = read_futures["reviews"].result() if not summary_only else []
    verification_results = {
        name: read_futures[name].result()
        for name in (
            "user_verifications", "location_verifications", "employment_type_verifications",
        )
    }
    user_verifications, state["manual_verification_unavailable"] = verification_results["user_verifications"]
    location_verifications, state["location_verification_unavailable"] = verification_results["location_verifications"]
    employment_type_verifications, state["employment_type_verification_unavailable"] = verification_results["employment_type_verifications"]
    preference_overrides = read_futures["preference_overrides"].result()
    state["preference_override_unavailable"] = False
    assessments = assessment_future.result() if assessment_future is not None else []
    tailored_versions = read_futures["tailored_versions"].result() if not summary_only else []
    failed_fit_fingerprints = {
        int(job_id): str(fingerprint)
        for job_id, fingerprint in state.get("fit_failed_fingerprints", {}).items()
        if str(job_id).isdigit() and isinstance(fingerprint, str)
    }
    loaded_jobs = sort_dashboard_jobs(
        merge_dashboard_rows(
            jobs,
            applications,
            assessments,
            reviews,
            tailored_versions,
            search_profile=search_profile,
            current_fit_fingerprints=current_fingerprints,
            failed_fit_fingerprints=failed_fit_fingerprints,
            user_verifications=user_verifications,
            location_verifications=location_verifications,
            employment_type_verifications=employment_type_verifications,
            preference_overrides=preference_overrides,
            metadata_overrides=metadata_overrides,
            active_profile_id=active_profile_id,
        )
    )
    if ui_state is None:
        reconcile_dashboard_overrides(cv.user_id, job_ids if job_ids is not None else {
            *st.session_state.get("dashboard_lifecycle_overrides", {}).get(cv.user_id, {}),
            *(job.id for job in loaded_jobs),
        })
    return loaded_jobs, active_profile_id, cv.user_id, cv.id, cv.storage_bucket


def load_dashboard_data(client: SupabaseRestClient) -> tuple[list[DashboardJob], int | None]:
    """Compatibility wrapper returning only the rows and active profile."""

    jobs, profile_id, _, _, _ = load_dashboard_context(client)
    return jobs, profile_id


def _job_operation_busy(job_id: int) -> bool:
    if any(key[1] == job_id for key in st.session_state.get("tailored_cv_tasks", {})):
        return True
    if st.session_state.get("busy_job_id") == job_id or st.session_state.get("tailored_cv_busy_job_id") == job_id:
        return True
    for key in ("bulk_rating_task", "bulk_rating_result", "bulk_archive_task", "bulk_archive_result", "pending_retry_task"):
        operation = st.session_state.get(key)
        if operation and job_id in {int(value) for value in operation.get("job_ids", [])}:
            return True
    if any(key[1] == job_id for key in st.session_state.get("preference_override_tasks", {})):
        return True
    return False


def _rebuild_listing_dashboard_summary(
    client: SupabaseRestClient, *, user_id: str, job_id: int,
) -> None:
    from .dashboard_summary import build_dashboard_summaries

    result = build_dashboard_summaries(
        client, user_id=user_id, max_batches=1, target_job_id=job_id
    )
    if result["stale"]:
        raise PersistenceError(
            "The listing changed while its summary was rebuilding. The background worker will retry it."
        )


def _refresh_listing_summary_after_action(
    client: SupabaseRestClient, *, user_id: str, job_id: int,
) -> None:
    try:
        _rebuild_listing_dashboard_summary(client, user_id=user_id, job_id=job_id)
    except Exception:
        logging.exception("Could not immediately rebuild dashboard summary for job %s", job_id)
        st.warning(
            "Your decision was saved, but this listing is still updating. "
            "The background worker will retry it."
        )


def _hydrate_dashboard_job(
    client: SupabaseRestClient, *, user_id: str, job: DashboardJob,
    include_description: bool = False,
) -> DashboardJob:
    """Load/revalidate heavy content only for a requested card action."""
    if not job.summary_backed:
        from .dashboard_summary import load_assessment_detail

        detail = load_assessment_detail(
            client, user_id=user_id, job_id=job.id, assessment_id=job.fit_assessment_id,
            include_snapshot=True,
        )
        return replace(job, **detail)
    from .dashboard_summary import load_job_detail

    detail = load_job_detail(
        client, user_id=user_id, job_id=job.id,
        include_description=include_description,
    )
    updates: dict[str, Any] = {
        "fit_strengths": tuple(str(item) for item in detail.get("fit_strengths", []) if isinstance(item, str)),
        "fit_gaps": tuple(str(item) for item in detail.get("fit_gaps", []) if isinstance(item, str)),
        "fit_job_snapshot": detail.get("fit_job_snapshot"),
    }
    if include_description:
        updates["description"] = detail.get("description")
        updates["description_available"] = bool(detail.get("description"))
    return replace(job, **updates)
