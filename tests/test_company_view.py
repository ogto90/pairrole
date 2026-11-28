from dataclasses import replace

import pytest

from tests.test_dashboard_actions import _dashboard_job
from ui.company_view import (
    company_relation,
    group_company_jobs,
    normalize_company,
    search_terms,
    status_group,
)


@pytest.mark.parametrize("name, expected", [
    ("Lead Forensics Ltd.", "lead forensics"),
    ("SoftwareOne AG", "softwareone"),
    ("Procter & Gamble", "procter and gamble"),
    ("Insider.", "insider"),
])
def test_normalize_company_strips_punctuation_and_legal_suffix(name, expected):
    assert normalize_company(name) == expected


@pytest.mark.parametrize("target, candidate, expected", [
    ("Lead Forensics", "Lead Forensics Ltd", "exact"),
    ("Insider.", "Insider", "exact"),
    ("Escape - GraphQL Security", "Escape", "possible"),
    ("Hitachi Energy", "Hitachi Energy Sweden", "possible"),
    ("Hitachi Energy", "Hitachi Rail", None),
    ("6sense", "Paddle", None),
    ("Box", "Box Hill Institute", None),  # too short to call a likely alias
])
def test_company_relation(target, candidate, expected):
    assert company_relation(target, candidate) == expected


def test_search_terms_reach_shorter_and_longer_aliases():
    assert search_terms("Escape - GraphQL Security") == ["escape"]
    assert search_terms("Hitachi Energy") == ["hitachi energy", "hitachi"]
    assert search_terms("Lead Forensics") == ["lead forensics"]  # "lead" is too generic


def test_listings_are_grouped_by_status_in_display_order():
    base = _dashboard_job(1, "Engineer")
    jobs = [
        replace(base, id=1, review_status="rejected"),
        replace(base, id=2, review_status="applied"),
        replace(base, id=3, review_status="archived"),
        replace(base, id=4, review_status="rated", fit_score=80),
        replace(base, id=5, review_status="interview"),
        replace(base, id=6, review_status="ignored"),
    ]
    groups = group_company_jobs(jobs)
    assert [label for label, _ in groups] == ["Interview", "Applied", "Rejected", "Rated", "Archived"]
    assert sorted(job.id for job in dict(groups)["Archived"]) == [3, 6]


def test_preference_mismatch_is_its_own_group():
    job = replace(_dashboard_job(7, "Engineer"), location_eligibility="ineligible")
    assert status_group(job) == "Preference mismatch"
