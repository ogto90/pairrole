"""Rendering a single job card and its actions."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from html import escape

import streamlit as st

from matching.application_lifecycle import (
    can_apply_state,
    can_archive_state,
    stage_before_rejection,
)
from matching.candidate_profile import CandidateProfile
from matching.candidate_profile_persistence import (
    PersistenceError,
    SupabaseRestClient,
)
from matching.holistic_matcher import (
    DEFAULT_MODEL,
    VerifiedJob,
    evaluation_fingerprint,
)
from matching.job_metadata_overrides import (
    MetadataField,
    reset_job_metadata_override,
    save_job_metadata_override,
)
from matching.posting_language import NON_ENGLISH
from matching.posting_language import NOTE as NON_ENGLISH_NOTE

from .dashboard_bulk import (
    _retry_pending_jobs,
)
from .dashboard_common import (
    MATCHER_VERSION,
    _display_date,
    _reload_app,
    _sync_section_selection,
)
from .dashboard_context import (
    _dashboard_job_overrides,
    _hydrate_dashboard_job,
    _job_operation_busy,
    _rebuild_listing_dashboard_summary,
    _record_dashboard_lifecycle_override,
    _refresh_listing_summary_after_action,
)
from .dashboard_cv import (
    _render_cv_controls,
)
from .dashboard_data import (
    DashboardJob,
    can_apply_job,
    can_generate_cv,
    can_record_past_application,
    can_rerate_job,
    can_retry_pending_evidence,
    can_select_job,
    compact_location,
    pending_reason,
)
from .dashboard_lifecycle import (
    _mark_applied_and_notify,
    _record_past_application_and_notify,
    archive_job,
    transition_job_lifecycle,
)
from .dashboard_verification import (
    _manual_verification_control,
    save_listing_url,
    validate_listing_url,
)
from .manual_jd import (
    ManualEmploymentTypeDecisionRequired,
    ManualJDOperationError,
    ManualJDReviewRequired,
    ManualJDValidationError,
    manual_jd_sha256,
    normalize_manual_jd,
    rate_job_with_manual_jd,
)
from .preference_override import remove_preference_override, save_preference_override

_PREFERENCE_OVERRIDE_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="listing-preference")


def _persist_preference_override_and_rebuild(
    client: SupabaseRestClient, *, user_id: str, job_id: int,
    fields: tuple[str, ...] | None,
) -> None:
    if fields:
        save_preference_override(client, user_id=user_id, job_id=job_id, fields=fields)
    else:
        remove_preference_override(client, user_id=user_id, job_id=job_id)
    _rebuild_listing_dashboard_summary(client, user_id=user_id, job_id=job_id)


def _start_preference_override_task(
    client: SupabaseRestClient, *, user_id: str, job_id: int,
    fields: tuple[str, ...] | None,
) -> None:
    key = (user_id, int(job_id))
    tasks = st.session_state.setdefault("preference_override_tasks", {})
    if key in tasks:
        return
    tasks[key] = _PREFERENCE_OVERRIDE_EXECUTOR.submit(
        _persist_preference_override_and_rebuild,
        client, user_id=user_id, job_id=int(job_id), fields=fields,
    )


def _listing_acceptance_fields(job: DashboardJob) -> tuple[str, ...]:
    fields = []
    accepted = set(job.preference_override_fields)
    if job.role_eligibility == "target_adjacent" and "role" not in accepted:
        fields.append("role")
    if job.location_eligibility in {"unclear", "ineligible"} and "location" not in accepted:
        fields.append("location")
    if job.employment_type_eligibility in {"unclear", "ineligible"} and "employment_type" not in accepted:
        fields.append("employment_type")
    if job.seniority_eligibility in {"unclear", "ineligible"} and "seniority" not in accepted:
        fields.append("seniority")
    return tuple(fields)


def _has_full_job_description(job: DashboardJob) -> bool:
    return job.description_kind == "full" and (
        bool(job.description) if job.description_available is None else job.description_available
    )


def _can_add_jd_for_review(job: DashboardJob) -> bool:
    """Whether this card can open the manual JD editor without bypassing review gates."""
    has_full_jd = _has_full_job_description(job)
    if has_full_jd:
        return False
    if job.jd_required:
        return True
    return (
        bool(job.preference_override_fields)
        and not _listing_acceptance_fields(job)
        and job.review_status == "new"
        and job.live_for_user
        and not job.metadata_unresolved
        and job.duplicate_review_status != "pending"
    )


def _listing_acceptance_blockers(job: DashboardJob, *, active_profile_id: int | None) -> tuple[str, ...]:
    blockers = []
    if job.role_eligibility in {"excluded", "unrelated"}:
        blockers.append("This role is excluded by the active profile and cannot be overridden here.")
    if job.metadata_unresolved:
        blockers.append("Resolve the company or title details first.")
    if job.duplicate_review_status == "pending":
        blockers.append("Resolve the possible duplicate first.")
    if not job.live_for_user:
        blockers.append("Verify that this exact listing is still open first.")
    if active_profile_id is None and not job.is_manual:
        blockers.append("An active SearchProfile is required to review this listing.")
    if job.review_status in {"applied", "interview", "offer", "hired", "rejected", "no_response", "withdrawn", "ignored", "archived", "closed"}:
        blockers.append("This listing already has a recorded outcome.")
    return tuple(blockers)


def _poll_preference_override_tasks(user_id: str) -> bool:
    """Collect finished per-card writes; return whether the page should reload."""
    tasks = st.session_state.get("preference_override_tasks", {})
    finished = False
    for key, future in list(tasks.items()):
        if key[0] != user_id or not future.done():
            continue
        tasks.pop(key, None)
        try:
            future.result()
        except Exception as exc:  # noqa: BLE001 - background task: surface the error on the card
            st.session_state.setdefault("preference_override_errors", {})[key] = str(exc)
            st.toast("The preference save needs attention; the listing remains queued for refresh.")
        else:
            st.session_state.setdefault("preference_override_errors", {}).pop(key, None)
            st.toast("Listing preference saved and its card refreshed.")
        finished = True
    return finished


def _open_interview_prep(job_id: int) -> None:
    st.session_state["interview_prep_job_id"] = job_id
    st.session_state.pop("interview_prep_record_id", None)
    st.session_state.pop("interview_prep_request_key", None)


def _render_job(
    job: DashboardJob,
    client: SupabaseRestClient,
    *,
    user_id: str,
    cv_version_id: int,
    active_profile_id: int | None,
    storage_bucket: str,
    application_view: bool = False,
    archive_view: bool = False,
    application_action_blocked: bool = False,
    selection_job_ids: list[int] | None = None,
    selection_state_key: str | None = None,
) -> None:
    job = replace(job, **_dashboard_job_overrides(user_id, job.id, job=job))
    failed_fingerprints: dict[int, str] = {
        int(job_id): str(fingerprint)
        for job_id, fingerprint in st.session_state.get("fit_failed_fingerprints", {}).items()
        if str(job_id).isdigit() and isinstance(fingerprint, str)
    }
    card_busy = _job_operation_busy(job.id)
    selected_job_id = st.session_state.get("manual_jd_job_id")
    selected_link_job_id = st.session_state.get("listing_url_job_id")
    with st.container(border=True):
        heading, score = st.columns([4, 1])
        with heading:
            status_badges = {
                "applied": "APPLIED",
                "interview": "INTERVIEW",
                "offer": "OFFER",
                "hired": "HIRED",
                "rejected": "REJECTED",
                "withdrawn": "WITHDRAWN",
                "no_response": "NO RESPONSE",
                "ignored": "ARCHIVED",
                "archived": "ARCHIVED",
                "rated": "RATED",
            }
            badge = (
                "EXPIRED / CLOSED"
                if job.decision.primary_reason_code == "listing_closed" and job.review_status not in status_badges
                else status_badges.get(job.review_status, "NEW" if job.review_status == "new" else "SEEN")
            )
            if job.source == "manual":
                badge = "MANUAL · " + badge
            with st.container(key=f"job-status-row-{job.id}"):
                status_row = st.columns([0.05, 1], gap="small")
                with status_row[0]:
                    if not archive_view and can_select_job(job) and not card_busy:
                        st.checkbox(
                            "Select listing",
                            key=f"archive-select-{job.id}",
                            help="Select this listing for bulk rating or archiving.",
                            label_visibility="collapsed",
                            on_change=_sync_section_selection if selection_state_key else None,
                            args=(selection_job_ids or [job.id], selection_state_key) if selection_state_key else (),
                        )
                with status_row[1]:
                    st.markdown(f"<div class='job-status'>{badge}</div>", unsafe_allow_html=True)
            _render_metadata_field(
                job, "title", job.title,
                client=client, user_id=user_id, disabled=card_busy,
            )
            _render_metadata_field(
                job, "company", job.company,
                client=client, user_id=user_id, disabled=card_busy,
            )
        with score:
            if job.fit_score is not None:
                st.markdown(
                    f"<div class='fit-badge'><span class='fit-badge-label'>AI FIT</span><span class='fit-badge-score'>{job.fit_score}</span></div>",
                    unsafe_allow_html=True,
                )
            elif job.historical_fit_score is not None:
                st.markdown(
                    f"<div class='fit-badge'><span class='fit-badge-label'>OLD RATING</span><span class='fit-badge-score'>{job.historical_fit_score}</span></div>",
                    unsafe_allow_html=True,
                )
            elif job.rating_failed:
                st.markdown("<div class='fit-badge fit-badge-muted'>RATING FAILED</div>", unsafe_allow_html=True)
            elif job.jd_required:
                st.markdown("<div class='fit-badge fit-badge-muted'>JD REQUIRED</div>", unsafe_allow_html=True)
            elif job.ready_to_rate:
                st.markdown("<div class='fit-badge fit-badge-muted'>READY TO RATE</div>", unsafe_allow_html=True)
            elif job.pending_category:
                badge_text = {
                    "confirmed_closed": "MANUALLY CHECKED · CLOSED",
                    "unable_to_verify": "NOT VERIFIED",
                }.get(job.user_verification_status)
                if badge_text is None:
                    badge_text = "NOT VERIFIED" if job.pending_category == "Verification needed" else job.pending_category.upper()
                st.markdown(f"<div class='fit-badge fit-badge-muted'>{escape(badge_text)}</div>", unsafe_allow_html=True)
            else:
                st.markdown("<div class='fit-badge fit-badge-muted'>NOT ACTIONABLE</div>", unsafe_allow_html=True)
        if job.fit_score is None and job.historical_fit_score is not None:
            # Full width: in the narrow badge column it ran a word per line and
            # squeezed the title and company.
            st.caption("This rating is from an older profile. Add the full job description, then rate it with your current profile.")

        metadata: list[str] = []
        place = " · ".join(value for value in (job.location, job.remote_scope) if value)
        if place:
            short_place = " · ".join(compact_location(value) for value in (job.location, job.remote_scope) if value)
            if short_place == place:
                metadata.append(escape(place))
            else:
                metadata.append(f"<span title='{escape(place, quote=True)}'>{escape(short_place)}</span>")
        if job.employment_type:
            employment_type = job.employment_type.strip().casefold()
            employment_label = {
                "full_time": "Full-time",
                "part_time": "Part-time",
                "contract": "Contract",
                "temporary": "Temporary",
                "internship": "Internship",
                "permanent": "Permanent",
            }.get(employment_type, job.employment_type.strip().replace("_", " ").replace("-", " ").title())
            metadata.append(f"Employment type: {escape(employment_label)}")
        if job.posted_at:
            metadata.append(f"Posted {_display_date(job.posted_at)}")
        if job.first_seen_at:
            metadata.append(f"First seen {_display_date(job.first_seen_at)}")
        if job.source:
            metadata.append(escape(job.source))
        st.markdown(f"<div class='job-meta'>{'<br>'.join(metadata)}</div>", unsafe_allow_html=True)
        if job.posting_language == NON_ENGLISH:
            st.markdown(f"<div class='jd-language-note'>{NON_ENGLISH_NOTE}</div>", unsafe_allow_html=True)
        if (user_id, job.id) in st.session_state.get("preference_override_tasks", {}):
            st.caption("Saving this listing preference and refreshing its summary…")
        if job.duplicate_review_status == "pending":
            st.warning("Possible match to a previously handled listing. Confirm before rating or applying.")
            st.caption(f"Previous record: {job.duplicate_match_company} — {job.duplicate_match_title}")
            choices = st.columns(2)
            for column, label, decision in (
                (choices[0], "Yes, same opening", "same_listing"),
                (choices[1], "No, different opening", "different_listing"),
            ):
                with column:
                    if st.button(label, key=f"duplicate-{decision}-{job.id}", disabled=card_busy):
                        try:
                            client.json_request(
                                "POST", "/rest/v1/user_job_duplicate_reviews?on_conflict=user_id,job_id",
                                {"user_id": user_id, "job_id": job.id,
                                 "matched_job_id": job.duplicate_match_job_id,
                                 "decision": decision, "updated_at": datetime.now(UTC).isoformat()},
                                prefer="resolution=merge-duplicates,return=minimal",
                            )
                        except PersistenceError as exc:
                            st.error(f"Could not save this duplicate decision: {exc}")
                        else:
                            st.rerun()
            return
        milestone = {
            "applied": job.applied_at,
            "interview": job.interview_at,
            "offer": job.offer_at,
            "hired": job.hired_at,
            "rejected": job.rejected_at,
            "withdrawn": job.withdrawn_at,
        }.get(job.review_status)
        if milestone:
            st.caption(f"{job.review_status.replace('_', ' ').title()} · {_display_date(milestone)}")
        if job.review_status == "archived" and job.user_verification_status == "confirmed_live" and job.user_verification_reason:
            st.caption(f"Manual note · {job.user_verification_reason}")
        if job.tailored_artifact_available and job.tailored_expires_at:
            st.caption(f"CV expires {job.tailored_expires_at[:10]}")
        elif job.tailored_artifact_available and job.review_status in {"applied", "interview", "offer", "hired"}:
            st.caption("CV retained while application is active")
        if job.pending_category:
            st.caption(f"**{job.pending_category}** · {pending_reason(job)}")
            if job.pending_category == "SearchProfile needs review":
                st.caption("Review the Profile page to complete this user's search preferences.")
        elif job.decision.state == "not_actionable":
            decision = job.decision
            st.markdown(f"**{escape(decision.primary_reason_label)}**")
            st.caption(decision.primary_reason_detail)
            if decision.secondary_reasons:
                with st.expander("Why else?"):
                    for reason in decision.secondary_reasons:
                        st.caption(f"• {escape(reason)}")
        acceptance_fields = _listing_acceptance_fields(job)
        if acceptance_fields and not archive_view:
            st.markdown("**Needs your review**")
            st.caption(
                "Accept applies an exception only to this listing; it does not change your saved preferences. "
                "After accepting, add the full job description to calculate Fit."
            )
            for field in acceptance_fields:
                detail = {
                    "role": job.role_reason,
                    "location": job.location_reason,
                    "employment_type": job.employment_type_reason,
                    "seniority": job.seniority_reason,
                }.get(field)
                st.caption(f"{field.replace('_', ' ').title()}: {detail or 'Please check this listing.'}")
            blockers = _listing_acceptance_blockers(job, active_profile_id=active_profile_id)
            if blockers:
                for blocker in blockers:
                    st.warning(blocker)
            if acceptance_fields:
                if st.button(
                    "Accept for this listing",
                    key=f"accept-pref-override-{job.id}",
                    disabled=card_busy or bool(blockers),
                ):
                    _start_preference_override_task(
                        client, user_id=user_id, job_id=job.id, fields=acceptance_fields
                    )
                    st.rerun()
        if not archive_view and _can_add_jd_for_review(job):
            if st.button("Add JD", key=f"review-add-jd-{job.id}", disabled=card_busy):
                st.session_state["manual_jd_job_id"] = job.id
                st.rerun(scope="fragment")
        if job.preference_override_fields:
            st.caption(
                "Preference accepted for this listing: "
                + ", ".join(field.replace("_", " ") for field in job.preference_override_fields)
            )
            if not archive_view and st.button("Restore saved preferences", key=f"remove-pref-override-{job.id}", disabled=card_busy):
                _start_preference_override_task(
                    client, user_id=user_id, job_id=job.id, fields=None
                )
                st.rerun()
        if job.fit_score is not None and not (job.fit_strengths or job.fit_gaps):
            detail_key = f"fit-detail-{user_id}-{job.id}-{job.fit_assessment_id}"
            if st.button("Show Fit details", key=f"show-fit-{job.id}", disabled=card_busy):
                try:
                    from .dashboard_summary import load_assessment_detail
                    details = load_assessment_detail(
                        client, user_id=user_id, job_id=job.id, assessment_id=job.fit_assessment_id,
                    )
                    st.session_state[detail_key] = details
                except PersistenceError as exc:
                    st.error(str(exc))
            details = st.session_state.get(detail_key)
            if details:
                if rated := _format_rated_at(details.get("fit_rated_at")):
                    st.caption(f"Rated {rated}")
                for label, field in (("Strengths", "fit_strengths"), ("Gaps", "fit_gaps")):
                    values = details.get(field) or []
                    if values:
                        st.markdown(f"**{label}**")
                        st.markdown("\n".join(f"- {escape(str(item))}" for item in values))
        elif job.fit_score is not None and (job.fit_strengths or job.fit_gaps):
            if rated := _format_rated_at(job.fit_rated_at):
                st.caption(f"Rated {rated}")
            if job.fit_strengths:
                st.markdown("<div class='fit-reasons-label'>STRENGTHS</div>", unsafe_allow_html=True)
                st.markdown("\n".join(f"- {escape(item)}" for item in job.fit_strengths))
            if job.fit_gaps:
                st.markdown("<div class='fit-reasons-label'>GAPS</div>", unsafe_allow_html=True)
                st.markdown("\n".join(f"- {escape(item)}" for item in job.fit_gaps))
        with st.container(horizontal=True, vertical_alignment="center", gap="small"):
            if job.direct_url:
                st.link_button("Open listing", job.direct_url, width="content", type="primary", disabled=card_busy)
                if st.button(
                    ":material/edit:", key=f"edit-listing-url-{job.id}",
                    help="Edit listing URL", type="tertiary", width="content",
                    disabled=card_busy,
                ):
                    st.session_state["listing_url_job_id"] = job.id
                    st.session_state[f"listing-url-{job.id}"] = job.direct_url
                    st.rerun(scope="fragment")
            elif st.button("Add listing URL", key=f"add-link-{job.id}", disabled=card_busy):
                st.session_state["listing_url_job_id"] = job.id
                st.session_state[f"listing-url-{job.id}"] = ""
                st.rerun(scope="fragment")

        if selected_link_job_id == job.id:
            listing_url = st.text_input("Listing URL", key=f"listing-url-{job.id}", placeholder="https://...")
            link_columns = st.columns(2)
            with link_columns[0]:
                if st.button("Save link", key=f"save-link-{job.id}", disabled=card_busy):
                    try:
                        with st.spinner("Saving listing link…"):
                            save_listing_url(client, job_id=job.id, url=listing_url)
                    except (ValueError, PersistenceError) as exc:
                        st.error(str(exc))
                    else:
                        st.session_state.pop("listing_url_job_id", None)
                        _record_dashboard_lifecycle_override(
                            user_id, job.id, application_url=validate_listing_url(listing_url)
                        )
                        _refresh_listing_summary_after_action(client, user_id=user_id, job_id=job.id)
                        st.rerun(scope="fragment")
            with link_columns[1]:
                if st.button("Cancel", key=f"cancel-link-{job.id}", disabled=card_busy):
                    st.session_state.pop("listing_url_job_id", None)
                    st.session_state.pop(f"listing-url-{job.id}", None)
                    st.rerun(scope="fragment")
        if can_generate_cv(job):
            can_tailor = job.description_kind == "full" and active_profile_id is not None
            if can_tailor:
                _render_cv_controls(job, client, user_id, cv_version_id, active_profile_id, storage_bucket)
        if application_view and job.application_status:
            st.button("Interview Prep", key=f"interview-prep-{job.id}", disabled=card_busy,
                      on_click=_open_interview_prep, args=(job.id,))
        _render_lifecycle_actions(
            job, client, user_id=user_id, cv_version_id=cv_version_id,
            active_profile_id=active_profile_id, failed_fingerprints=failed_fingerprints,
            disabled=card_busy, allow_archive=not application_view, archive_view=archive_view,
            application_action_blocked=(
                application_action_blocked or job.duplicate_review_status == "pending"
            ),
        )

        if selected_job_id == job.id and (job.jd_required or _can_add_jd_for_review(job)):
            st.markdown("**Paste job description**")
            pasted = st.text_area("Job description", key=f"manual-jd-text-{job.id}", height=240, label_visibility="collapsed")
            pending_type = st.session_state.get("manual_employment_type_decision")
            if (
                isinstance(pending_type, dict)
                and pending_type.get("job_id") == job.id
                and pending_type.get("jd_sha256") == manual_jd_sha256(normalize_manual_jd(pasted))
            ):
                label = str(pending_type["employment_type"]).replace("_", " ").title()
                detection_source = "Detected in the job description" if pending_type.get("detected_in_jd") else "Detected in listing metadata"
                st.info(f"{detection_source}: **{label}**. {pending_type['reason']} Review the listing and approve this type for this job, or decline the listing.")
                decision_columns = st.columns(2)
                with decision_columns[0]:
                    if st.button(f"Approve {label} for this job", key=f"approve-employment-{job.id}", disabled=card_busy):
                        _save_and_rate(
                            job, pasted, client, user_id, cv_version_id, active_profile_id,
                            failed_fingerprints,
                            employment_type_decision={
                                "employment_type": pending_type["employment_type"],
                                "decision": "accepted",
                                "jd_sha256": pending_type["jd_sha256"],
                            },
                        )
                with decision_columns[1]:
                    if st.button("Decline listing", key=f"decline-employment-{job.id}", disabled=card_busy):
                        _save_and_rate(
                            job, pasted, client, user_id, cv_version_id, active_profile_id,
                            failed_fingerprints,
                            employment_type_decision={
                                "employment_type": pending_type["employment_type"],
                                "decision": "rejected",
                                "jd_sha256": pending_type["jd_sha256"],
                            },
                        )
            form_columns = st.columns(2)
            with form_columns[0]:
                if st.button("Save & rate", key=f"save-rate-{job.id}", disabled=card_busy):
                    _save_and_rate(job, pasted, client, user_id, cv_version_id, active_profile_id, failed_fingerprints)
            with form_columns[1]:
                if st.button("Cancel", key=f"cancel-jd-{job.id}", disabled=card_busy):
                    st.session_state.pop("manual_jd_job_id", None)
                    st.rerun(scope="fragment")


def _render_lifecycle_actions(
    job: DashboardJob,
    client: SupabaseRestClient,
    *,
    user_id: str,
    cv_version_id: int,
    active_profile_id: int | None,
    failed_fingerprints: dict[int, str],
    disabled: bool,
    allow_archive: bool = True,
    archive_view: bool = False,
    application_action_blocked: bool = False,
) -> None:
    state = job.lifecycle_status
    if state in {"hired", "rejected", "withdrawn", "no_response", "ignored", "archived"}:
        previous = stage_before_rejection(
            {"applied_at": job.applied_at, "interview_at": job.interview_at, "offer_at": job.offer_at}
        ) if state == "rejected" else None
        if previous and st.button(
            "Undo rejection", key=f"undo-rejection-{job.id}", disabled=disabled,
            help=f"Move this application back to {previous.capitalize()}.",
        ):
            try:
                transition_job_lifecycle(
                    client, user_id=user_id, job_id=job.id, target="undo_rejection",
                    has_current_fit=job.fit_score is not None,
                )
            except (PersistenceError, ValueError) as exc:
                st.error(str(exc))
            else:
                _reload_app()
        if st.button("Reopen / Restore", key=f"reopen-{job.id}", disabled=disabled):
            try:
                transition_job_lifecycle(
                    client, user_id=user_id, job_id=job.id, target="reopen",
                    has_current_fit=job.fit_score is not None,
                )
            except (PersistenceError, ValueError) as exc:
                st.error(str(exc))
            else:
                _reload_app()
        return

    if state in {"applied", "interview", "offer"}:
        next_actions = {
            "applied": [("Mark interview", "interview"), ("Mark offer", "offer"), ("Mark rejected", "rejected"), ("Withdraw", "withdrawn")],
            "interview": [("Mark offer", "offer"), ("Mark rejected", "rejected"), ("Withdraw", "withdrawn")],
            "offer": [("Mark hired", "hired"), ("Mark rejected", "rejected"), ("Withdraw", "withdrawn")],
        }[state]
        columns = st.columns(2)
        for index, (label, target) in enumerate(next_actions):
            with columns[index % 2]:
                if st.button(label, key=f"lifecycle-{target}-{job.id}", disabled=disabled):
                    try:
                        with st.spinner("Updating application status…"):
                            transition_job_lifecycle(
                                client, user_id=user_id, job_id=job.id, target=target,
                                has_current_fit=job.fit_score is not None,
                            )
                    except (PersistenceError, ValueError) as exc:
                        st.error(str(exc))
                    else:
                        _reload_app()
        if allow_archive and can_archive_state(state):
            with st.container(key=f"archive-action-{job.id}"):
                archive_clicked = st.button("Archive", key=f"archive-{job.id}", disabled=disabled)
            if archive_clicked:
                try:
                    archive_job(client, user_id=user_id, job_id=job.id, has_current_fit=job.fit_score is not None)
                except (PersistenceError, ValueError) as exc:
                    st.error(str(exc))
                else:
                    _reload_app()
        return

    if job.rating_failed and can_rerate_job(job):
        if st.button("Retry rating", key=f"retry-{job.id}", disabled=disabled):
            _retry_rating(job, client, user_id, cv_version_id, active_profile_id, failed_fingerprints)
    elif job.ready_to_rate and can_rerate_job(job):
        if st.button("Rate job", key=f"rate-{job.id}", disabled=disabled):
            _retry_rating(job, client, user_id, cv_version_id, active_profile_id, failed_fingerprints)
    elif job.fit_score is not None and can_rerate_job(job):
        if st.button("Re-rate", key=f"rerate-{job.id}", disabled=disabled):
            _retry_rating(job, client, user_id, cv_version_id, active_profile_id, failed_fingerprints, refresh=True)
    elif job.previous_profile_rating and can_rerate_job(job):
        if st.button("Rate with current profile", key=f"rate-current-{job.id}", disabled=disabled):
            _retry_rating(job, client, user_id, cv_version_id, active_profile_id, failed_fingerprints)
    if job.pending_category:
        pending_actions = st.columns(2)
        retry_label = None
        if job.pending_category == "Verification needed" and can_retry_pending_evidence(job):
            retry_label = "Retry verification"
        elif can_retry_pending_evidence(job):
            retry_label = "Retry evidence"
        if retry_label:
            with pending_actions[0]:
                if st.button(retry_label, key=f"pending-retry-{job.id}", disabled=disabled):
                    _retry_pending_jobs([job], user_id=user_id)
        if not archive_view and job.pending_category == "Verification needed" and job.user_verification_status is None:
            _manual_verification_control(st.container(), job, client, user_id=user_id, disabled=disabled)
    elif job.jd_required and can_retry_pending_evidence(job):
        if st.button("Fetch JD", key=f"fetch-jd-{job.id}", disabled=disabled,
                     help="Check the listing is live and fetch its full job description. No AI Fit runs."):
            _retry_pending_jobs([job], user_id=user_id)

    columns = st.columns([1, 1])
    if can_apply_state(state) and job.actionable and job.live_for_user:
        can_apply = can_apply_job(job)
        if can_apply:
            with columns[0]:
                if st.button(
                    "Mark applied",
                    key=f"applied-{job.id}",
                    disabled=disabled or application_action_blocked,
                ):
                    _mark_applied_and_notify(
                        client, user_id=user_id, job_id=job.id, cv_version_id=cv_version_id, job=job,
                    )
                    if "application_action_error" in st.session_state:
                        st.rerun(scope="fragment")
                    _reload_app()
        elif job.fit_score is None:
            st.caption("To continue: add the full job description, rate it with your current profile, then generate a tailored CV.")
        else:
            st.caption("Generate a usable tailored CV before marking this listing as applied.")
    elif can_record_past_application(job):
        with columns[0]:
            with st.popover(
                "Record application", use_container_width=True,
                disabled=disabled or application_action_blocked,
            ):
                st.caption(
                    "Already applied? Record it here. This skips the open-listing, preference "
                    "and tailored-CV checks, and only records that you applied."
                )
                if st.button("Record as applied", key=f"record-applied-{job.id}", disabled=disabled):
                    _record_past_application_and_notify(
                        client, user_id=user_id, job_id=job.id, cv_version_id=cv_version_id, job=job,
                    )
                    if "application_action_error" in st.session_state:
                        st.rerun(scope="fragment")
                    _reload_app()
    if allow_archive and can_archive_state(state):
        with columns[1]:
            if job.tailored_artifact_available:
                # Archiving an unapplied listing deletes its tailored CV, so confirm first.
                with st.popover("Archive", use_container_width=True, disabled=disabled):
                    st.caption(
                        "Archiving permanently deletes this listing's tailored CV. "
                        "Restoring the listing later won't bring it back."
                    )
                    with st.container(key=f"archive-action-{job.id}"):
                        archive_clicked = st.button("Archive and delete CV", key=f"archive-{job.id}", disabled=disabled)
            else:
                with st.container(key=f"archive-action-{job.id}"):
                    archive_clicked = st.button("Archive", key=f"archive-{job.id}", disabled=disabled)
            if archive_clicked:
                try:
                    archive_job(client, user_id=user_id, job_id=job.id, has_current_fit=job.fit_score is not None)
                except (PersistenceError, ValueError) as exc:
                    st.error(str(exc))
                else:
                    _reload_app()


def _render_metadata_field(
    job: DashboardJob,
    field: MetadataField,
    current_value: str,
    *,
    client: SupabaseRestClient,
    user_id: str,
    disabled: bool,
) -> None:
    with st.container():
        _render_metadata_field_content(
            job, field, current_value, client=client, user_id=user_id, disabled=disabled
        )


def _render_metadata_field_content(
    job: DashboardJob,
    field: MetadataField,
    current_value: str,
    *,
    client: SupabaseRestClient,
    user_id: str,
    disabled: bool,
) -> None:
    """Render one compact inline title/company editor on a job card."""

    edit_key = "job_metadata_edit"
    is_editing = st.session_state.get(edit_key) == (job.id, field)
    override_value = (job.metadata_override or {}).get(f"{field}_override")
    has_override = isinstance(override_value, str) and bool(override_value.strip())
    nonce_key = f"metadata-edit-nonce-{job.id}-{field}"
    nonce = int(st.session_state.get(nonce_key, 0))
    value_key = f"metadata-edit-value-{job.id}-{field}-{nonce}"

    if is_editing:
        with st.form(f"metadata-form-{job.id}-{field}-{nonce}"):
            st.text_input(
                "Job title" if field == "title" else "Company",
                key=value_key,
                max_chars=180 if field == "title" else 140,
                label_visibility="collapsed",
                disabled=disabled,
            )
            save, cancel = st.columns([1, 1])
            with save:
                submitted = st.form_submit_button("Save", type="primary", disabled=disabled)
            with cancel:
                canceled = st.form_submit_button("Cancel", disabled=disabled)
        if canceled:
            st.session_state.pop(edit_key, None)
            st.rerun(scope="fragment")
        if submitted:
            try:
                changed = save_job_metadata_override(
                    client,
                    user_id=user_id,
                    job_id=job.id,
                    field=field,
                    value=st.session_state.get(value_key, ""),
                    current_value=current_value,
                )
            except (PersistenceError, ValueError) as exc:
                st.error(str(exc))
            else:
                st.session_state.pop(edit_key, None)
                st.session_state["metadata_override_flash"] = (
                    f"{field.title()} saved." if changed else f"{field.title()} unchanged."
                )
                value = st.session_state.get(value_key, "").strip()
                metadata = dict(job.metadata_override or {})
                metadata[f"{field}_override"] = value
                _record_dashboard_lifecycle_override(
                    user_id, job.id,
                    **{field: value, "metadata_override": metadata},
                )
                if changed:
                    _refresh_listing_summary_after_action(client, user_id=user_id, job_id=job.id)
                st.rerun(scope="fragment")
        return

    # No wrapping: the edit/reset icons stay right of the text, which wraps itself.
    with st.container(
        horizontal=True, vertical_alignment="center", gap="small", wrap=False,
        key=f"metadata-row-{job.id}-{field}",
    ):
        if field == "title":
            st.subheader(current_value, width="content")
        elif st.button(
            re.sub(r"([\\`*_\[\]<>#|~])", r"\\\1", current_value),
            key=f"company-link-{job.id}",
            help="Show every listing for this company",
            type="tertiary",
            width="content",
        ):
            from .company_view import show_company_dialog

            show_company_dialog(client, user_id, current_value)
        if st.button(
            ":material/edit:", key=f"edit-metadata-{job.id}-{field}",
            help=f"Edit {field}", disabled=disabled, type="tertiary",
            width="content",
        ):
            nonce += 1
            st.session_state[nonce_key] = nonce
            st.session_state[f"metadata-edit-value-{job.id}-{field}-{nonce}"] = current_value
            st.session_state[edit_key] = (job.id, field)
            st.rerun(scope="fragment")
        if has_override:
            reset_clicked = st.button(
                ":material/undo:", key=f"reset-metadata-{job.id}-{field}",
                help=f"Restore source {field}",
                disabled=disabled, type="tertiary", width="content",
            )
            if reset_clicked:
                try:
                    reset_job_metadata_override(
                        client, user_id=user_id, job_id=job.id, field=field
                    )
                except (PersistenceError, ValueError) as exc:
                    st.error(f"Could not reset {field}: {exc}")
                else:
                    metadata = dict(job.metadata_override or {})
                    metadata.pop(f"{field}_override", None)
                    _record_dashboard_lifecycle_override(
                        user_id, job.id,
                        **{field: getattr(job, f"source_{field}") or current_value,
                           "metadata_override": metadata},
                    )
                    _refresh_listing_summary_after_action(client, user_id=user_id, job_id=job.id)
                    st.session_state["metadata_override_flash"] = f"Source {field} restored."
                    st.rerun(scope="fragment")

def _fit_fingerprint_for_job(client, job, user_id, cv_version_id, profile_id, description: str) -> str:
    profiles = client.list_profiles(user_id, cv_version_id)
    candidates = [row for row in profiles if int(row["id"]) == profile_id and row.get("is_active") is True]
    if len(candidates) != 1:
        raise PersistenceError("The active CandidateProfile could not be resolved for rating status.")
    profile = CandidateProfile.model_validate(candidates[0]["profile_json"])
    verified = VerifiedJob(
        title=job.title,
        company=job.company,
        description=description,
        source_url=job.direct_url or f"manual://job/{job.id}",
        location=job.location,
        remote_scope=job.remote_scope,
    )
    return evaluation_fingerprint(
        candidate_profile=profile,
        job=verified,
        matcher_version=MATCHER_VERSION,
        model=DEFAULT_MODEL,
    )


def _save_and_rate(job, pasted, client, user_id, cv_version_id, profile_id, failed_fingerprints, employment_type_decision=None) -> None:
    if profile_id is None:
        st.error("No active CandidateProfile is available for rating.")
        return
    st.session_state["busy_job_id"] = job.id
    try:
        with st.spinner("Saving JD and calculating AI Fit…"):
            result = rate_job_with_manual_jd(
                client, user_id=user_id, cv_version_id=cv_version_id,
                candidate_profile_id=profile_id, job_id=job.id, jd_text=pasted,
                employment_type_decision=employment_type_decision,
            )
    except ManualJDValidationError as exc:
        st.session_state.pop("busy_job_id", None)
        st.error(str(exc))
        return
    except ManualEmploymentTypeDecisionRequired as exc:
        st.session_state.pop("busy_job_id", None)
        st.session_state["manual_employment_type_decision"] = {
            "job_id": job.id,
            "employment_type": exc.employment_type,
            "reason": exc.reason,
            "jd_sha256": exc.jd_sha256,
            "detected_in_jd": exc.detected_in_jd,
        }
        st.rerun(scope="fragment")
    except ManualJDReviewRequired as exc:
        st.session_state.pop("busy_job_id", None)
        from .manual_jd import normalize_manual_jd
        _record_dashboard_lifecycle_override(
            user_id, job.id,
            description=normalize_manual_jd(pasted),
            description_kind="full",
            description_available=True,
        )
        st.session_state.pop("manual_jd_job_id", None)
        st.session_state.pop("manual_employment_type_decision", None)
        _refresh_listing_summary_after_action(client, user_id=user_id, job_id=job.id)
        st.session_state["manual_jd_review_flash"] = str(exc)
        _reload_app()
    except ManualJDOperationError as exc:
        st.session_state.pop("busy_job_id", None)
        if exc.jd_saved:
            from .manual_jd import normalize_manual_jd
            try:
                failed_fingerprints[job.id] = _fit_fingerprint_for_job(
                    client, job, user_id, cv_version_id, profile_id, normalize_manual_jd(pasted)
                )
                st.session_state["fit_failed_fingerprints"] = {
                    str(key): value for key, value in failed_fingerprints.items()
                }
            except (PersistenceError, ValueError):
                pass
            normalized_jd = normalize_manual_jd(pasted)
            _record_dashboard_lifecycle_override(
                user_id, job.id,
                description=normalized_jd,
                description_kind="full",
                description_available=True,
            )
            _refresh_listing_summary_after_action(client, user_id=user_id, job_id=job.id)
            st.session_state.pop("manual_jd_job_id", None)
            st.session_state["manual_jd_flash"] = (
                f"The job description was saved, but Fit could not be calculated: {exc} "
                "You can retry rating from this card."
            )
            _reload_app()
        st.error(str(exc))
        return
    except PersistenceError as exc:
        st.session_state.pop("busy_job_id", None)
        st.error(str(exc))
        return
    finally:
        st.session_state.pop("busy_job_id", None)
    if result.get("declined"):
        st.session_state.pop("manual_employment_type_decision", None)
        st.session_state.pop("manual_jd_job_id", None)
        st.session_state["employment_type_decision_flash"] = "Listing declined. No JD or Fit assessment was saved."
        _refresh_listing_summary_after_action(client, user_id=user_id, job_id=job.id)
        _reload_app()
    failed_fingerprints.pop(job.id, None)
    st.session_state["fit_failed_fingerprints"] = {str(key): value for key, value in failed_fingerprints.items()}
    st.session_state.pop("manual_jd_job_id", None)
    st.session_state.pop("manual_employment_type_decision", None)
    from .manual_jd import normalize_manual_jd

    _record_dashboard_lifecycle_override(
        user_id, job.id,
        description=normalize_manual_jd(pasted),
        _expected_fit_fingerprint=job.fit_fingerprint,
        _expected_profile_id=profile_id,
        description_kind="full",
        description_available=True,
        fit_score=int(result["fit_score"]),
        fit_assessment_id=(int(result["fit_assessment_id"]) if result.get("fit_assessment_id") else job.fit_assessment_id),
        fit_fingerprint=result.get("fit_fingerprint") or job.fit_fingerprint,
        fit_strengths=tuple(result.get("strengths", [])),
        fit_gaps=tuple(result.get("gaps", [])),
        fit_attempt_failed=False,
        review_status="rated",
    )
    _refresh_listing_summary_after_action(client, user_id=user_id, job_id=job.id)
    _reload_app()


def _format_rated_at(value: str | None) -> str | None:
    """Local "3 Dec 2026, 19:12" for a stored rating time, or None."""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    local = moment.astimezone()
    return f"{local.day} {local:%b %Y, %H:%M}"


def rerate_message(company: str, title: str, old: int | None, new: int) -> str:
    if old is None or old == new:
        return f"{company} — {title} re-rated: {new} (unchanged)." if old == new else f"{company} — {title} rated: {new}."
    return f"{company} — {title} re-rated: {old} → {new}."


def _retry_rating(job, client, user_id, cv_version_id, profile_id, failed_fingerprints, *, refresh: bool = False) -> None:
    if profile_id is None or not can_rerate_job(job):
        st.error("The saved full JD or active CandidateProfile is unavailable.")
        return
    st.session_state["busy_job_id"] = job.id
    try:
        job = _hydrate_dashboard_job(client, user_id=user_id, job=job, include_description=True)
        if not job.description:
            raise PersistenceError("The verified job description is unavailable for rating.")
        with st.spinner("Re-rating AI Fit…" if refresh else "Retrying AI Fit…"):
            result = rate_job_with_manual_jd(client, user_id=user_id, cv_version_id=cv_version_id, candidate_profile_id=profile_id, job_id=job.id, jd_text=job.description, refresh=refresh)
    except ManualJDOperationError as exc:
        if job.fit_fingerprint:
            failed_fingerprints[job.id] = job.fit_fingerprint
            st.session_state["fit_failed_fingerprints"] = {
                str(key): value for key, value in failed_fingerprints.items()
            }
        st.error(str(exc))
        return
    except ManualJDValidationError as exc:
        st.error(str(exc))
        return
    except PersistenceError as exc:
        st.error(str(exc))
        return
    finally:
        st.session_state.pop("busy_job_id", None)
    failed_fingerprints.pop(job.id, None)
    st.session_state["fit_failed_fingerprints"] = {str(key): value for key, value in failed_fingerprints.items()}
    _record_dashboard_lifecycle_override(
        user_id,
        job.id,
        _expected_fit_fingerprint=job.fit_fingerprint,
        _expected_profile_id=profile_id,
        fit_score=int(result["fit_score"]),
        fit_assessment_id=(int(result["fit_assessment_id"]) if result.get("fit_assessment_id") else job.fit_assessment_id),
        fit_fingerprint=result.get("fit_fingerprint") or job.fit_fingerprint,
        fit_strengths=tuple(result.get("strengths", [])),
        fit_gaps=tuple(result.get("gaps", [])),
        fit_rated_at=result.get("rated_at"),
        fit_attempt_failed=False,
        review_status="rated",
    )
    if refresh:
        st.session_state["rerate_flash"] = rerate_message(job.company, job.title, job.fit_score, int(result["fit_score"]))
    _refresh_listing_summary_after_action(client, user_id=user_id, job_id=job.id)
    # Changing Fit moves the card to another dashboard group, so re-read the page.
    _reload_app()
