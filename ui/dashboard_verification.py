"""Manual verification of listing metadata (location, language, URL)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import streamlit as st

from matching.candidate_profile_persistence import (
    PersistenceError,
    SupabaseRestClient,
)
from matching.job_eligibility import assess_discovered_job

from .dashboard_common import (
    _reload_app,
)
from .dashboard_context import (
    _get_rows,
    _record_dashboard_lifecycle_override,
    _refresh_listing_summary_after_action,
)
from .dashboard_data import (
    DashboardJob,
)
from .dashboard_lifecycle import (
    archive_job,
)


def save_manual_verification(
    client: SupabaseRestClient,
    *,
    user_id: str,
    job_id: int,
    verification_status: str,
    reason: str | None = None,
) -> None:
    allowed = {"confirmed_live", "confirmed_closed", "unable_to_verify"}
    if verification_status not in allowed:
        raise ValueError("Choose a valid verification outcome.")
    normalized_reason = (reason or "").strip() or None
    if verification_status != "confirmed_live" and not normalized_reason:
        raise ValueError("Choose or enter a reason for the unsuccessful check.")
    try:
        client.json_request(
            "POST",
            "/rest/v1/user_job_verifications?on_conflict=user_id,job_id",
            {
                "user_id": user_id,
                "job_id": job_id,
                "verification_status": verification_status,
                "verification_reason": normalized_reason,
                "checked_at": datetime.now(UTC).isoformat(),
            },
            prefer="resolution=merge-duplicates,return=minimal",
        )
    except PersistenceError as exc:
        message = str(exc).lower()
        if "user_job_verifications" in message and any(code in message for code in ("pgrst205", "42p01", "404")):
            raise PersistenceError("Manual verification is not set up in Supabase yet. Apply the latest migration, then reload.") from exc
        raise


def save_manual_language_status(
    client: SupabaseRestClient,
    *,
    user_id: str,
    job_id: int,
    language_status: str,
) -> None:
    if language_status not in {"accepted", "rejected"}:
        raise ValueError("Choose whether the language fits your preferences.")
    try:
        client.json_request(
            "POST",
            "/rest/v1/user_job_language_verifications?on_conflict=user_id,job_id",
            {
                "user_id": user_id,
                "job_id": job_id,
                "language_status": language_status,
                "verified_at": datetime.now(UTC).isoformat(),
            },
            prefer="resolution=merge-duplicates,return=minimal",
        )
    except PersistenceError as exc:
        message = str(exc).lower()
        if "user_job_language_verifications" in message and any(code in message for code in ("pgrst205", "42p01", "404")):
            raise PersistenceError("Manual language confirmation needs the latest Supabase migration. Apply it, then reload.") from exc
        raise


def save_manual_location_status(
    client: SupabaseRestClient,
    *,
    user_id: str,
    job_id: int,
    location_status: str,
) -> None:
    """Persist a user's location preference decision without changing the global job."""
    if location_status not in {"accepted", "rejected"}:
        raise ValueError("Choose whether the listing location fits your preferences.")
    try:
        client.json_request(
            "POST",
            "/rest/v1/user_job_location_verifications?on_conflict=user_id,job_id",
            {
                "user_id": user_id,
                "job_id": job_id,
                "location_status": location_status,
                "verified_at": datetime.now(UTC).isoformat(),
            },
            prefer="resolution=merge-duplicates,return=minimal",
        )
    except PersistenceError as exc:
        message = str(exc).lower()
        if "user_job_location_verifications" in message and any(code in message for code in ("pgrst205", "42p01", "404")):
            raise PersistenceError("Manual location confirmation needs the latest Supabase migration. Apply it, then reload.") from exc
        raise


def save_location_and_update_card(
    client: SupabaseRestClient, *, user_id: str, job: DashboardJob, location_status: str
) -> DashboardJob:
    """Save the user's location decision and update only the affected card."""
    profiles = _get_rows(client, "search_profiles", {
        "select": "id,definition", "user_id": f"eq.{user_id}",
        "is_active": "eq.true", "limit": "2",
    })
    eligibility = assess_discovered_job(
        title=job.title, location=job.location, remote_scope=job.remote_scope,
        description=job.description, profile=profiles[0] if len(profiles) == 1 else None,
        manual=job.is_manual, employment_type=job.employment_type,
        description_kind=job.description_kind, verified_work_model=job.verified_work_model,
        verified_language=job.verified_language_status,
        verified_location_status=location_status,
    )
    fields = {
        "verified_location_status": location_status,
        "eligibility_reason": eligibility.reason,
    }
    for name in ("role", "location", "work_model", "language", "employment_type", "seniority"):
        fields[f"{name}_eligibility"] = getattr(eligibility, name)
        fields[f"{name}_reason"] = getattr(eligibility, f"{name}_reason")
    save_manual_location_status(client, user_id=user_id, job_id=job.id, location_status=location_status)
    fields["location_checked_at"] = datetime.now(UTC).isoformat()
    _record_dashboard_lifecycle_override(user_id, job.id, **fields)
    return replace(job, **fields)


def _render_manual_language_control(job: DashboardJob, client: SupabaseRestClient, *, user_id: str, disabled: bool) -> None:
    if job.language_eligibility != "unclear":
        return
    with st.form(f"manual-language-form-{job.id}"):
        decision = st.radio(
            "Does the listing language fit your preferences?",
            ["Yes, approve this language", "No, reject this listing"],
            key=f"manual-language-choice-{job.id}",
        )
        submitted = st.form_submit_button("Save language decision", disabled=disabled)
    if not submitted:
        return
    status = "accepted" if decision == "Yes, approve this language" else "rejected"
    try:
        save_manual_language_status(client, user_id=user_id, job_id=job.id, language_status=status)
    except (PersistenceError, ValueError) as exc:
        st.error(f"Could not save the language decision: {exc}")
        return
    st.session_state["language_verification_unavailable"] = False
    _record_dashboard_lifecycle_override(
        user_id,
        job.id,
        language_eligibility="eligible" if status == "accepted" else "ineligible",
        language_reason="Language compatibility manually approved." if status == "accepted" else "Language manually rejected by the user.",
    )
    _refresh_listing_summary_after_action(client, user_id=user_id, job_id=job.id)
    st.rerun(scope="fragment")


def _render_manual_location_control(job: DashboardJob, client: SupabaseRestClient, *, user_id: str, disabled: bool) -> None:
    if st.session_state.get("location_verification_unavailable"):
        return
    if job.verified_location_status == "rejected":
        st.warning("You marked this location as outside your preferences. Find it under Archive → Preference mismatches.")
    elif job.verified_location_status == "accepted":
        st.success("You approved this location for this listing, overriding the configured location preference.")
    if job.location_eligibility not in {"unclear", "ineligible"}:
        return
    with st.form(f"manual-location-form-{job.id}"):
        if job.location_eligibility == "ineligible":
            st.caption("The location conflicts with your saved preferences. You can explicitly allow it after checking the listing.")
        else:
            st.caption("Check the listing location and confirm whether it fits your configured preferences.")
        st.caption("If it does not fit, it will leave Jobs and remain available under Archive → Preference mismatches.")
        decision = st.radio(
            "Does this location fit your preferences?",
            ["Yes, this location fits", "No, this location does not fit"],
            key=f"manual-location-choice-{job.id}",
        )
        submitted = st.form_submit_button("Save location decision", disabled=disabled)
    if not submitted:
        return
    status = "accepted" if decision == "Yes, this location fits" else "rejected"
    try:
        with st.spinner("Saving location decision…"):
            save_location_and_update_card(client, user_id=user_id, job=job, location_status=status)
    except (PersistenceError, ValueError) as exc:
        st.error(f"Could not save the location decision: {exc}")
        return
    _refresh_listing_summary_after_action(client, user_id=user_id, job_id=job.id)
    st.session_state["location_verification_unavailable"] = False
    message = (
        f"{job.company} · {job.title}: location approved for this listing."
        if status == "accepted"
        else f"{job.company} · {job.title}: marked as outside your location preferences. It is now under Archive → Preference mismatches."
    )
    st.session_state["manual_location_flash"] = (status, message)
    st.rerun(scope="fragment")


def validate_listing_url(value: str) -> str:
    """Validate and normalize a user-supplied listing URL before writing it."""

    url = value.strip()
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Enter a complete http:// or https:// listing URL.")
    return url


def save_listing_url(client: SupabaseRestClient, *, job_id: int, url: str) -> None:
    """Attach a user-provided listing URL without changing job identity or metadata."""

    normalized = validate_listing_url(url)
    client.json_request(
        "PATCH",
        f"/rest/v1/jobs?id=eq.{job_id}",
        {"application_url": normalized},
        prefer="return=minimal",
    )


def _manual_verification_control(
    output: Any,
    job: DashboardJob,
    client: SupabaseRestClient,
    *,
    user_id: str,
    disabled: bool,
) -> None:
    if not job.direct_url or st.session_state.get("manual_verification_unavailable"):
        return
    with output.container():
        _render_manual_verification_control(job, client, user_id=user_id, disabled=disabled)


def _render_manual_verification_control(
    job: DashboardJob,
    client: SupabaseRestClient,
    *,
    user_id: str,
    disabled: bool,
) -> None:
    if job.user_verification_status is not None and st.session_state.get("manual_verification_job_id") != job.id:
        st.caption("Manual verification already recorded.")
        return
    if st.session_state.get("manual_verification_job_id") != job.id:
        if not st.button("Verify manually", key=f"manual-verify-{job.id}", disabled=disabled):
            return
        st.session_state["manual_verification_job_id"] = job.id

    # Plain widgets, not st.form: the reason fields depend on the outcome chosen,
    # and form widgets don't rerun until submit, so they would never show.
    with st.container(border=True, key=f"manual-verification-form-{job.id}"):
        open_label = "I confirmed this exact listing is open"
        closed_label = "I confirmed it is closed"
        unsuitable_label = "It is open, but it does not fit my preferences"
        unable_label = "I could not verify it"
        outcome_label = st.radio(
            "What did you find?",
            [open_label, unsuitable_label, closed_label, unable_label],
            key=f"manual-verification-outcome-{job.id}",
            label_visibility="visible",
        )
        reason = None
        if outcome_label == unsuitable_label:
            reason = st.selectbox(
                "Why is it not a fit?",
                [
                    "Location does not fit my preferences",
                    "Work arrangement does not fit my preferences",
                    "Role does not fit my search",
                    "Other",
                ],
                key=f"manual-verification-reason-unsuitable-{job.id}",
            )
            st.caption("Saving moves this listing to Archive.")
            if reason == "Other":
                detail = st.text_input("Add a short reason", key=f"manual-verification-detail-{job.id}")
                reason = f"Other: {detail.strip()}" if detail.strip() else "Other"
        elif outcome_label not in {open_label}:
            reason_choices = (
                ["The listing says applications are closed", "The requisition is no longer listed", "The link points to a different role", "Other"]
                if outcome_label == closed_label
                else ["The page is blocked or inaccessible", "The link is broken", "Only a generic careers page is available", "I could not determine its status", "Other"]
            )
            reason_kind = "closed" if outcome_label == closed_label else "unable"
            reason_choice = st.selectbox(
                "Why?", reason_choices, key=f"manual-verification-reason-{reason_kind}-{job.id}"
            )
            reason_detail = st.text_input(
                "Add details" if reason_choice == "Other" else "Optional details",
                key=f"manual-verification-detail-{job.id}",
            )
            reason = reason_choice + (f": {reason_detail.strip()}" if reason_detail.strip() else "")
        save_column, cancel_column = st.columns(2)
        with save_column:
            submitted = st.button("Save verification", key=f"manual-verification-save-{job.id}", disabled=disabled)
        with cancel_column:
            if st.button("Cancel", key=f"manual-verification-cancel-{job.id}", disabled=disabled):
                st.session_state.pop("manual_verification_job_id", None)
                st.rerun(scope="fragment")
        if submitted:
            if "Other" in (reason or "") and ":" not in (reason or ""):
                st.error("Add details for the Other reason.")
            else:
                verification_status = {
                    open_label: "confirmed_live",
                    unsuitable_label: "confirmed_live",
                    closed_label: "confirmed_closed",
                    unable_label: "unable_to_verify",
                }[outcome_label]
                verification_reason = (
                    f"Open listing; {reason.lower()}." if outcome_label == unsuitable_label else reason
                )
                try:
                    save_manual_verification(
                        client,
                        user_id=user_id,
                        job_id=job.id,
                        verification_status=verification_status,
                        reason=verification_reason,
                    )
                    if outcome_label == unsuitable_label:
                        archive_job(
                            client,
                            user_id=user_id,
                            job_id=job.id,
                            has_current_fit=job.fit_score is not None,
                        )
                except (PersistenceError, ValueError) as exc:
                    st.error(f"Could not save your verification: {exc}")
                else:
                    _record_dashboard_lifecycle_override(
                        user_id, job.id,
                        user_verification_status=verification_status,
                        user_verification_reason=verification_reason,
                        availability_status=("expired" if verification_status == "confirmed_closed" else "active"),
                        **({"review_status": "archived"} if outcome_label == unsuitable_label else {}),
                    )
                    _refresh_listing_summary_after_action(client, user_id=user_id, job_id=job.id)
                    st.session_state.pop("manual_verification_job_id", None)
                    _reload_app()
