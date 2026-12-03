"""Tailored CV generation and download on job cards."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from urllib.parse import urlencode

import streamlit as st

from matching.candidate_profile_persistence import (
    PersistenceError,
    SupabaseRestClient,
)
from matching.tailored_cv import TailoredCVError, generate_or_reuse_tailored_cv

from .dashboard_context import (
    _dashboard_job_overrides,
    _hydrate_dashboard_job,
    _job_operation_busy,
    _record_dashboard_lifecycle_override,
)
from .dashboard_data import (
    DashboardJob,
    can_generate_cv,
    job_pdf_filename,
)

_CV_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tailored-cv")


@st.cache_data(ttl=30, max_entries=16, show_spinner=False)
def tailoring_readiness(_client: SupabaseRestClient, user_id: str, cv_version_id: int) -> str | None:
    """Why tailoring is unavailable for the base CV, or None when it may run.

    This only disables the button; generation enforces the same rules itself.
    """
    rows = _client.get_json("/rest/v1/cv_versions?" + urlencode({
        "select": "id,user_id,tailoring_guardrails_sha256,tailoring_guardrails_confirmed_at,cv_template_contract",
        "id": f"eq.{cv_version_id}", "user_id": f"eq.{user_id}", "is_base": "eq.true",
    }))
    if not isinstance(rows, list) or len(rows) != 1:
        return None  # let generation report the precise problem
    row = rows[0]
    if not row.get("cv_template_contract"):
        return "The base CV does not follow the PairRole CV template. See Profile for what to fix."
    if row.get("tailoring_guardrails_sha256") and not row.get("tailoring_guardrails_confirmed_at"):
        return "Confirm the tailoring guardrails in Profile first."
    return None


@st.cache_data(ttl=30, max_entries=128, show_spinner=False)
def _download_tailored_pdf_cached(
    _client: SupabaseRestClient, bucket: str, path: str, user_id: str
) -> bytes:
    """Reuse recently rendered card artifacts instead of rereading Storage per rerun."""
    if not path.startswith(f"{user_id}/tailored/"):
        raise PersistenceError("The tailored CV path is outside the current user's storage scope.")
    return _client.download_storage_object(bucket, path)


def _generate_cv(
    job: DashboardJob, client, user_id: str, cv_version_id: int,
    profile_id: int | None, storage_bucket: str, *, force: bool,
) -> None:
    if profile_id is None or not can_generate_cv(job) or job.description_kind != "full":
        st.error("A full verified JD and active CandidateProfile are required.")
        return
    try:
        job = _hydrate_dashboard_job(client, user_id=user_id, job=job, include_description=True)
    except PersistenceError as exc:
        st.error(str(exc))
        return
    if not job.description:
        st.error("The verified job description is unavailable.")
        return
    tasks = st.session_state.setdefault("tailored_cv_tasks", {})
    key = (user_id, job.id)
    if key in tasks:
        return
    st.session_state.setdefault("tailored_cv_errors", {}).pop(key, None)
    tasks[key] = {
        "future": _CV_EXECUTOR.submit(
            generate_or_reuse_tailored_cv,
            client,
            user_id=user_id,
            cv_version_id=cv_version_id,
            candidate_profile_id=profile_id,
            job_id=job.id,
            title=job.title,
            company=job.company,
            description=job.description,
            source_url=job.direct_url,
            location=job.location,
            remote_scope=job.remote_scope,
            force_regenerate=force,
        ),
    }


def _collect_cv_task(user_id: str, job_id: int, storage_bucket: str) -> bool:
    """Only the UI thread updates session state; workers return ordinary data."""
    tasks = st.session_state.get("tailored_cv_tasks", {})
    key = (user_id, job_id)
    task = tasks.get(key)
    if task is None or not task["future"].done():
        return False
    try:
        result = task["future"].result()
    except Exception as exc:  # noqa: BLE001 - background task: unknown errors get a generic retry message
        message = str(exc) if isinstance(exc, (TailoredCVError, PersistenceError)) else "Generation could not complete. Please retry."
        st.session_state.setdefault("tailored_cv_errors", {})[key] = message
        return False
    finally:
        tasks.pop(key, None)
    tailored = result["row"]
    _record_dashboard_lifecycle_override(
        user_id, job_id,
        tailored_cv_id=int(tailored["id"]),
        tailored_cv_bucket=str(tailored.get("storage_bucket") or storage_bucket),
        tailored_tex_path=tailored.get("tex_file_path"),
        tailored_pdf_path=tailored.get("pdf_file_path"),
        tailored_expires_at=tailored.get("expires_at"),
        tailored_artifacts_deleted_at=tailored.get("artifacts_deleted_at"),
    )
    return True


@st.fragment
def _render_cv_controls(job, client, user_id, cv_version_id, profile_id, storage_bucket):
    # Only a card with a submitted task needs a polling fragment.
    if (user_id, job.id) in st.session_state.get("tailored_cv_tasks", {}):
        _poll_cv_controls(job, client, user_id, cv_version_id, profile_id, storage_bucket)
    else:
        _render_cv_actions(job, client, user_id, cv_version_id, profile_id, storage_bucket)


@st.fragment(run_every="2s")
def _poll_cv_controls(job, client, user_id, cv_version_id, profile_id, storage_bucket):
    if _collect_cv_task(user_id, job.id, storage_bucket):
        st.toast(f"CV ready: {job.company} - {job.title}")
        # The Apply control is rendered outside this fragment. Refresh the full
        # page so its eligibility check sees the newly persisted CV artifact.
        st.rerun()
    _render_cv_actions(job, client, user_id, cv_version_id, profile_id, storage_bucket)


def _render_cv_actions(job, client, user_id, cv_version_id, profile_id, storage_bucket):
    key = (user_id, job.id)
    if key in st.session_state.get("tailored_cv_tasks", {}):
        st.button("Generating CV...", key=f"cv-progress-{job.id}", disabled=True)
        return
    job = replace(job, **_dashboard_job_overrides(user_id, job.id, job=job))
    error = st.session_state.get("tailored_cv_errors", {}).get(key)
    if error:
        st.error(f"Tailored CV generation failed: {error}")
    busy = _job_operation_busy(job.id)
    if job.tailored_pdf_path:
        try:
            pdf_bucket, pdf_path = job.tailored_cv_bucket or storage_bucket, job.tailored_pdf_path
            if not pdf_path.startswith(f"{user_id}/tailored/"):
                raise PersistenceError("The tailored CV path is outside the current user's storage scope.")
            with st.popover("Download CV ▾", help="Download or manage this tailored CV", use_container_width=True, disabled=busy):
                # A callable defers the Storage read until the user clicks, so
                # rendering a page of cards doesn't download every PDF first.
                st.download_button(
                    "Download CV",
                    data=partial(_download_tailored_pdf_cached, client, pdf_bucket, pdf_path, user_id),
                    mime="application/pdf",
                    file_name=job_pdf_filename(job.company, job.title),
                    key=f"download-cv-{job.id}-{job.tailored_cv_id}", disabled=busy,
                    use_container_width=True, on_click="ignore",
                )
                try:
                    blocked = tailoring_readiness(client, user_id, cv_version_id)
                except PersistenceError:
                    blocked = None
                st.button(
                    "Regenerate", key=f"regenerate-cv-{job.id}", disabled=busy or blocked is not None, help=blocked,
                    use_container_width=True, on_click=_generate_cv,
                    args=(job, client, user_id, cv_version_id, profile_id, storage_bucket),
                    kwargs={"force": True},
                )
                st.link_button("View diff", f"?view=cv_diff&cv_version_id={job.tailored_cv_id}", disabled=busy, use_container_width=True)
        except PersistenceError as exc:
            st.error(f"Tailored CV download failed: {exc}")
    else:
        try:
            blocked = tailoring_readiness(client, user_id, cv_version_id)
        except PersistenceError:
            blocked = None
        st.button(
            "Generate CV", key=f"generate-cv-{job.id}", disabled=busy or blocked is not None,
            help=blocked, on_click=_generate_cv,
            args=(job, client, user_id, cv_version_id, profile_id, storage_bucket),
            kwargs={"force": False},
        )
