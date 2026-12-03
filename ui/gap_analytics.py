"""Gap analytics page: recurring gaps across rated jobs and improvement plans."""

from __future__ import annotations

import hashlib
import json
from html import escape
from typing import Any
from urllib.parse import urlencode

import streamlit as st

from matching.candidate_profile import CandidateProfile
from matching.candidate_profile_persistence import (
    PersistenceError,
    SupabaseRestClient,
    supabase_card_revision,
    supabase_data_revision,
)
from matching.gap_generalization import (
    CandidateProfileOption,
    GapAssessment,
    analyze_unmapped_gaps,
    calculate_gap_analytics,
    load_candidate_profile_options,
    load_gap_assessments,
)
from matching.gap_generalization import (
    load_mappings as load_gap_mappings,
)
from matching.gap_recommendations import (
    GAP_IMPROVEMENT_VERSION,
    candidate_improvement_evidence,
    recommend_gap_improvement_plans,
)

from .dashboard_common import (
    _cache_plain_data,
    _plural,
)
from .dashboard_styles import (
    _post_it_styles,
)


def _gap_analysis_error_message(exc: Exception) -> str:
    from openai import APIConnectionError, APIStatusError, APITimeoutError

    if isinstance(exc, APITimeoutError):
        return "The AI service timed out. Please retry."
    if isinstance(exc, APIConnectionError):
        return "The server could not connect to the AI service. Check its network connection and retry."
    if isinstance(exc, APIStatusError):
        return f"The AI service returned HTTP {exc.status_code}. Please retry later."
    if isinstance(exc, ValueError):
        return str(exc)
    if isinstance(exc, PersistenceError):
        return "The gap results could not be saved. Please retry."
    return "An unexpected error occurred. Please retry."


@st.cache_data(max_entries=16, show_spinner=False)
def load_gap_analytics_data_cached(
    _client: SupabaseRestClient, user_id: str, project_url: str, data_revision: int | tuple[int, int]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    profiles = load_candidate_profile_options(_client, user_id=user_id)
    profile_ids = sorted({profile.id for profile in profiles})
    if not profile_ids:
        return [_cache_plain_data(item) for item in profiles], [], []
    labels = {profile.id: profile.label for profile in profiles}
    jobs = load_gap_assessments(
        _client, user_id=user_id, candidate_profile_ids=profile_ids, profile_labels=labels
    )
    mappings = load_gap_mappings(_client, user_id=user_id, candidate_profile_ids=profile_ids)
    return (
        [_cache_plain_data(item) for item in profiles],
        [_cache_plain_data(item) for item in jobs],
        [_cache_plain_data(item) for item in mappings],
    )


def _load_gap_analytics_data(
    client: SupabaseRestClient, user_id: str, project_url: str, data_revision: int | tuple[int, int]
) -> tuple[list[CandidateProfileOption], list[GapAssessment], list[dict[str, Any]]]:
    profiles, jobs, mappings = load_gap_analytics_data_cached(client, user_id, project_url, data_revision)
    return (
        [CandidateProfileOption(
            id=int(row["id"]), cv_version_id=int(row.get("cv_version_id", 0)),
            label=str(row.get("label") or "CandidateProfile"), is_current=bool(row.get("is_current", False)),
        ) for row in profiles],
        [GapAssessment(**{**row, "fit_gaps": tuple(row.get("fit_gaps", ()))}) for row in jobs],
        mappings,
    )


def _gap_plan_cache_key(
    *, user_id: str, candidate_profile_id: int | None, category: Any,
) -> str:
    examples = [
        {"title": item.title, "text": item.text}
        for item in getattr(category, "examples", ())[:8]
    ]
    identity = json.dumps(
        {
            "version": GAP_IMPROVEMENT_VERSION,
            "user_id": user_id,
            "candidate_profile_id": candidate_profile_id,
            "category": category.category,
            "description": category.description,
            "examples": examples,
        },
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _render_gap_analytics(
    client: SupabaseRestClient,
    *,
    user_id: str,
) -> None:
    st.subheader("Top recurring gaps")
    try:
        profiles, gap_jobs, mappings = _load_gap_analytics_data(
            client, user_id, getattr(client, "base_url", ""), (supabase_data_revision(), supabase_card_revision())
        )
    except PersistenceError as exc:
        st.error(f"Recurring gap data could not be loaded. ({exc})")
        return
    if not profiles:
        st.info("No recurring gaps to show yet.")
        return

    selected_ids = sorted({profile.id for profile in profiles})
    analytics = calculate_gap_analytics(gap_jobs, mappings)
    if flash := st.session_state.pop("gap_analysis_flash", None):
        st.success(
            f"Analyzed {_plural(flash['analyzed'], 'new gap')} and prepared {_plural(flash['plans'], 'improvement plan')}."
            if flash.get("plans") is not None
            else (f"Analyzed {_plural(flash['analyzed'], 'new gap')}." if flash["analyzed"] else "Gap analysis is up to date.")
        )
    if st.button("Analyze gaps", key="analyze-existing-gaps"):
        current_profiles = [profile for profile in profiles if profile.is_current]
        if len(current_profiles) != 1:
            st.error("A single active CandidateProfile is required to build personalized gap plans.")
        else:
            current_profile_id = current_profiles[0].id
            st.session_state["busy_job_id"] = "gap-analysis"
            try:
                with st.spinner("Analyzing gaps and preparing improvement plans…"):
                    profile_rows = client.get_json("/rest/v1/candidate_profiles?" + urlencode({
                        "select": "id,user_id,profile_json",
                        "user_id": f"eq.{user_id}",
                        "id": f"eq.{current_profile_id}",
                        "limit": "2",
                    }))
                    if (
                        not isinstance(profile_rows, list) or len(profile_rows) != 1
                        or str(profile_rows[0].get("user_id")) != user_id
                    ):
                        raise PersistenceError("The active CandidateProfile could not be loaded for gap recommendations.")
                    current_profile = CandidateProfile.model_validate(profile_rows[0].get("profile_json"))
                    candidate_evidence = candidate_improvement_evidence(current_profile)
                    result = (
                        analyze_unmapped_gaps(
                            client,
                            user_id=user_id,
                            candidate_profile_ids=selected_ids,
                            jobs=gap_jobs,
                        )
                        if analytics["pending_gaps"] else {"analyzed": 0}
                    )
                    if analytics["pending_gaps"]:
                        mappings = load_gap_mappings(
                            client, user_id=user_id, candidate_profile_ids=selected_ids
                        )
                        analytics = calculate_gap_analytics(gap_jobs, mappings)
                    categories = analytics["top_categories"]
                    plans_by_category = recommend_gap_improvement_plans(
                        categories=[
                            {
                                "normalized_key": category.normalized_key,
                                "category": category.category,
                                "description": category.description,
                                "percentage": category.percentage,
                                "examples": [
                                    {"title": item.title, "text": item.text}
                                    for item in category.examples[:8]
                                ],
                            }
                            for category in categories
                        ],
                        candidate_evidence=candidate_evidence,
                    )
                    saved_plans = st.session_state.setdefault("gap_improvement_plans", {})
                    for category in categories:
                        saved_plans[_gap_plan_cache_key(
                            user_id=user_id,
                            candidate_profile_id=current_profile_id,
                            category=category,
                        )] = plans_by_category[category.normalized_key].model_dump(mode="json")
                    result["plans"] = len(plans_by_category)
            except Exception as exc:  # noqa: BLE001 - UI boundary: show any failure to the user
                st.error(f"Gap analysis failed: {_gap_analysis_error_message(exc)}")
            else:
                st.session_state["gap_analysis_flash"] = result
                st.rerun(scope="fragment")
            finally:
                st.session_state.pop("busy_job_id", None)
    categories = analytics["top_categories"]
    if not categories:
        st.info("No recurring gaps to show yet.")
        return
    for category in categories:
        percentage = max(0.0, min(float(category.percentage), 100.0))
        label = f"{percentage:g}%"
        plan_key = _gap_plan_cache_key(
            user_id=user_id,
            candidate_profile_id=next((profile.id for profile in profiles if profile.is_current), None),
            category=category,
        )
        with st.expander(f"{category.category} · {label}", expanded=False):
            st.markdown(
                f'<div class="gap-item-meter" role="progressbar" aria-label="{escape(category.category, quote=True)}" '
                f'aria-valuemin="0" aria-valuemax="100" aria-valuenow="{percentage:g}">'
                f'<div class="gap-item-meter-fill" style="width: {label}"></div></div>',
                unsafe_allow_html=True,
            )
            if category.description:
                st.caption(category.description)
            saved_plans = st.session_state.setdefault("gap_improvement_plans", {})
            plan_payload = saved_plans.get(plan_key)
            if plan_payload is None:
                st.caption("Select Analyze gaps above to prepare an improvement plan.")
            else:
                st.markdown(f"**Plan**\n\n{plan_payload['overview']}")
                for heading, field in (
                    ("Hands-on experience", "hands_on_experience"),
                    ("Learning", "learning"),
                    ("Optional certifications", "certifications"),
                    ("Evidence to build", "evidence_to_build"),
                ):
                    items = plan_payload.get(field) or []
                    if items:
                        st.markdown(f"**{heading}**")
                        for item in items:
                            st.markdown(f"- {item}")


@st.fragment
def render_gap_analytics_page(client: SupabaseRestClient, *, user_id: str) -> None:
    st.title("Gap analytics")
    _post_it_styles()
    _render_gap_analytics(client, user_id=user_id)
