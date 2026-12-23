import json
from pathlib import Path

import pytest

from matching.job_eligibility import assess_discovered_job
from matching.work_model import classify_work_model

CASES = json.loads((Path(__file__).parent / "fixtures" / "work_model_cases.json").read_text())
PROFILE = {"definition": {"remote_only": True, "work_models": ["remote"], "allowed_regions": ["Austria", "Europe", "worldwide"]}}
# PROFILE accepts only remote work. An unstated work model needs the user's review
# only when the listing mentions remote work at all ("remote_only_status").
EXPECTED_STATUS = {"remote": "eligible", "unknown": "unclear", "hybrid": "ineligible", "onsite": "ineligible"}


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_shared_work_model_case(case):
    assert classify_work_model(
        title=case.get("title", ""), location=case.get("location", ""),
        remote_scope=case.get("remote_scope", ""), description=case.get("description", ""),
        structured_work_model=case.get("structured_work_model", ""),
    ) == case["expected"]
    result = assess_discovered_job(
        title=case.get("title", "Security Engineer"), location=case.get("location", "Vienna, Austria"),
        remote_scope=case.get("structured_work_model") or case.get("remote_scope"),
        description=case.get("description", ""), profile=PROFILE,
    )
    assert result.work_model == case.get("remote_only_status", EXPECTED_STATUS[case["expected"]])



def test_city_only_listing_needs_work_model_review_until_confirmed_or_accepted():
    profile = {
        "definition": {
            "target_titles": ["Senior Product Security Engineer"],
            "work_models": ["remote"],
            "allowed_regions": ["Austria", "Europe", "EEA", "EU"],
            "accepted_languages": ["English"],
            "eligibility_constraints": {"remote_scope": "Austria/EU/EEA/Europe"},
        }
    }
    description = (
        "Senior Product Security Engineer. English required. " + "Build product security practices. " * 12
        + "Benefits include a home office allowance."
    )
    silent = assess_discovered_job(
        title="Senior Product Security Engineer", location="Vienna, Austria",
        remote_scope=None, description=description.replace("Benefits include a home office allowance.", ""),
        profile=profile,
    )
    unresolved = assess_discovered_job(
        title="Senior Product Security Engineer", location="Vienna, Austria",
        remote_scope=None, description=description, profile=profile,
    )
    confirmed = assess_discovered_job(
        title="Senior Product Security Engineer", location="Vienna, Austria",
        remote_scope=None, description=description, profile=profile,
        verified_work_model="remote",
    )

    accepted = assess_discovered_job(
        title="Senior Product Security Engineer", location="Vienna, Austria",
        remote_scope=None, description=description, profile=profile,
        preference_overrides=["work_model"],
    )

    # No word about remote work: a remote-only profile rules it out.
    assert silent.work_model == "ineligible"
    assert "doesn't mention remote work" in silent.work_model_reason
    # A vague mention ("home office allowance") still needs the user's review.
    assert unresolved.work_model == "unclear"
    assert unresolved.location == "eligible"
    assert not unresolved.actionable
    assert accepted.work_model == "eligible"
    assert accepted.actionable
    assert confirmed.work_model == "eligible"
    assert confirmed.location == "eligible"
    assert confirmed.actionable


def test_manual_work_model_confirmation_does_not_override_profile_mismatch():
    remote_profile = {"definition": {"work_models": ["remote"]}}
    onsite = assess_discovered_job(
        title="Security Engineer", location="Vienna, Austria", remote_scope=None,
        description="", profile=remote_profile, verified_work_model="onsite",
    )
    assert onsite.work_model == "ineligible"
    assert not onsite.actionable
    flexible = assess_discovered_job(
        title="Security Engineer", location="Vienna, Austria", remote_scope=None,
        description="", profile=remote_profile, verified_work_model="flexible",
    )
    assert flexible.work_model == "eligible"


def test_profile_without_work_model_preference_is_unrestricted():
    result = assess_discovered_job(
        title="Security Engineer", location="Vienna, Austria", remote_scope="On-site",
        description="", profile={"definition": {"target_titles": ["Security Engineer"]}},
    )
    assert result.work_model == "eligible"
    assert result.actionable


def test_profile_accepting_hybrid_keeps_unstated_work_model_unclear():
    result = assess_discovered_job(
        title="Security Engineer", location="London, United Kingdom", remote_scope=None,
        description="Build security tooling. " * 20,
        profile={"definition": {"target_titles": ["Security Engineer"], "work_models": ["remote", "hybrid"]}},
    )
    assert result.work_model == "unclear"
