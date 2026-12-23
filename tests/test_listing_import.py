import json
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from ui.listing_import import (
    FetchedListing,
    ListingFetchError,
    existing_job_jd,
    fetch_listing,
    find_existing_jobs,
    listing_source_ids,
    listing_url_variants,
    normalized_listing_url,
    parse_fetch_output,
)

FIXTURE = Path(__file__).parent / "fixtures" / "add_job_app.py"
JD = "Security Engineer\n\n" + "Build the secure SDLC, review designs, run threat models and lead vulnerability management. " * 4


def ok_payload(**overrides):
    payload = {
        "ok": True, "inputUrl": "https://jobs.example.com/1", "finalUrl": "https://jobs.example.com/1",
        "method": "json_ld", "source": None, "title": "Security Engineer", "company": "Acme",
        "location": "Remote · Austria", "employmentType": "full time", "description": JD,
        "applicationUrl": "https://jobs.example.com/1/apply", "closed": False, "warnings": ["check it"],
    }
    payload.update(overrides)
    return json.dumps(payload)


class FakeJobsClient:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.paths = []

    def get_json(self, path):
        self.paths.append(path)
        return self.rows


# -- fetch output -------------------------------------------------------------


def test_parse_fetch_output_maps_fields():
    listing = parse_fetch_output(ok_payload())
    assert listing.title == "Security Engineer"
    assert listing.company == "Acme"
    assert listing.location == "Remote · Austria"
    assert listing.application_url == "https://jobs.example.com/1/apply"
    assert listing.warnings == ("check it",)
    assert listing.method_label == "the page's structured job data"


def test_parse_fetch_output_raises_the_fetchers_reason():
    with pytest.raises(ListingFetchError, match="taken down") as error:
        parse_fetch_output(json.dumps({"ok": False, "code": "not_found", "reason": "It may have been taken down."}))
    assert error.value.code == "not_found"
    with pytest.raises(ListingFetchError, match="invalid result"):
        parse_fetch_output("not json")
    with pytest.raises(ListingFetchError, match="No job description"):
        parse_fetch_output(ok_payload(description="  "))


def test_fetch_listing_runs_the_tool_without_secrets(monkeypatch):
    monkeypatch.setenv("SUPABASE_SECRET_KEY", "secret")
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    monkeypatch.setenv("HOME_HINT", "kept")
    monkeypatch.setattr("ui.listing_import.bun_command", lambda: "/usr/bin/bun")
    seen = {}

    def run(command, **kwargs):
        seen["command"] = command
        seen["env"] = kwargs["env"]
        return subprocess.CompletedProcess(command, 0, stdout=ok_payload(), stderr="")

    listing = fetch_listing("  https://jobs.example.com/1  ", run=run)
    assert listing.company == "Acme"
    assert seen["command"][2:] == ["--url", "https://jobs.example.com/1"]
    assert seen["command"][1].endswith("tools/fetch_listing.ts")
    assert "SUPABASE_SECRET_KEY" not in seen["env"]
    assert "OPENAI_API_KEY" not in seen["env"]
    assert seen["env"]["HOME_HINT"] == "kept"


def test_fetch_listing_reports_invalid_urls_and_tool_failures(monkeypatch):
    with pytest.raises(ListingFetchError) as error:
        fetch_listing("jobs.example.com/1")
    assert error.value.code == "invalid_url"
    monkeypatch.setattr("ui.listing_import.bun_command", lambda: "/usr/bin/bun")
    crashed = lambda command, **_kwargs: subprocess.CompletedProcess(command, 1, stdout="", stderr="boom")  # noqa: E731
    with pytest.raises(ListingFetchError, match="fetcher failed"):
        fetch_listing("https://jobs.example.com/1", run=crashed)

    def slow(command, **_kwargs):
        raise subprocess.TimeoutExpired(command, 90)

    with pytest.raises(ListingFetchError, match="too long"):
        fetch_listing("https://jobs.example.com/1", run=slow)


# -- duplicate detection --------------------------------------------------------


def test_normalized_listing_url_drops_tracking_fragment_and_trailing_slash():
    assert normalized_listing_url("HTTPS://Jobs.Example.com:443/a/b/?utm_source=x&id=7&trk=y#apply") == "https://jobs.example.com/a/b?id=7"
    assert normalized_listing_url("mailto:jobs@example.com") is None


def test_listing_url_variants_cover_common_spellings():
    variants = listing_url_variants("https://www.example.com/jobs/7/?utm_campaign=x")
    assert "https://www.example.com/jobs/7/?utm_campaign=x" in variants
    assert "https://www.example.com/jobs/7" in variants
    assert "https://www.example.com/jobs/7/" in variants
    assert "https://example.com/jobs/7" in variants


@pytest.mark.parametrize(("url", "expected"), [
    ("https://job-boards.greenhouse.io/vercel/jobs/6093255004?gh_src=x", [("greenhouse", "6093255004")]),
    ("https://careers.nebius.com/job?gh_jid=4945568101", [("greenhouse", "4945568101")]),
    ("https://boards.greenhouse.io/embed/job_app?for=acme&token=123", [("greenhouse", "123")]),
    ("https://jobs.lever.co/acme/3B64145A-39a1-41c9-8b65-f8d5c9c1d5b6/apply", [("lever", "3b64145a-39a1-41c9-8b65-f8d5c9c1d5b6")]),
    ("https://jobs.ashbyhq.com/secfix/64322bdb-0479-4eb0-b1c0-cc97558c517b", [("ashby", "64322bdb-0479-4eb0-b1c0-cc97558c517b")]),
    ("https://jobs.smartrecruiters.com/Canva/744000012345678-security-engineer", [("smartrecruiters", "744000012345678")]),
    ("https://pt.linkedin.com/jobs/view/cyber-security-engineer-at-affinity-4500801320", [("linkedin-search", "4500801320")]),
    ("https://www.linkedin.com/jobs/view/4500801320/?trk=abc", [("linkedin-search", "4500801320")]),
    ("https://www.linkedin.com/jobs/search/?currentJobId=4500801320", [("linkedin-search", "4500801320")]),
    ("https://jobgether.com/offer/6b208a6301fb81cd015effcc-principal-cybersecurity-engineer", [("jobgether-search", "6b208a6301fb81cd015effcc")]),
    ("https://jobicy.com/jobs/165218-senior-cloud-security-engineer", [("jobicy-search", "165218")]),
    ("https://remotive.com/remote-jobs/software-development/engineer-2091149", [("remotive-search", "2091149")]),
    ("https://example.com/jobs/1", []),
])
def test_listing_source_ids(url, expected):
    assert listing_source_ids(url) == expected


def test_find_existing_jobs_builds_one_visibility_scoped_query():
    client = FakeJobsClient(rows=[{"id": 5, "title": "Security Engineer"}])
    rows = find_existing_jobs(client, user_id="user-1", urls=["https://job-boards.greenhouse.io/acme/jobs/42", None])
    assert rows == [{"id": 5, "title": "Security Engineer"}]
    assert len(client.paths) == 1
    params = parse_qs(urlparse(client.paths[0]).query)
    condition = params["and"][0]
    assert 'application_url.in.("https://job-boards.greenhouse.io/acme/jobs/42"' in condition
    assert 'source_url.in.(' in condition
    assert 'and(source.eq."greenhouse",source_job_id.eq."42")' in condition
    assert condition.endswith('or(manual_owner_user_id.is.null,manual_owner_user_id.eq."user-1"))')
    assert params["limit"] == ["5"]


def test_find_existing_jobs_quotes_reserved_characters():
    client = FakeJobsClient()
    find_existing_jobs(client, user_id="user-1", urls=['https://example.com/job?a=1,2&b="x"'])
    condition = parse_qs(urlparse(client.paths[0]).query)["and"][0]
    assert '"https://example.com/job?a=1,2&b=\\"x\\""' in condition


def test_find_existing_jobs_skips_the_query_without_urls():
    client = FakeJobsClient()
    assert find_existing_jobs(client, user_id="user-1", urls=[None, ""]) == []
    assert client.paths == []


def test_existing_job_jd_prefers_the_jobs_own_full_description():
    assert existing_job_jd({"description_kind": "full", "description": "Stored JD"}, "Fetched JD") == "Stored JD"
    assert existing_job_jd({"description_kind": "snippet", "description": "Short"}, " Fetched JD ") == "Fetched JD"
    assert existing_job_jd({"description_kind": "missing"}, "  ") is None


# -- Add Job page ----------------------------------------------------------------


def listing(**overrides):
    values = {
        "url": "https://jobs.example.com/1", "final_url": "https://jobs.example.com/1", "method": "greenhouse_api",
        "source": "greenhouse", "title": "Security Engineer", "company": "Acme", "location": "Vienna",
        "employment_type": None, "description": JD, "application_url": "https://jobs.example.com/1",
        "warnings": ("The company name was guessed from the URL.",),
    }
    values.update(overrides)
    return FetchedListing(**values)


def add_job_app(scenario):
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_file(str(FIXTURE), default_timeout=20)
    at.session_state["scenario"] = scenario
    return at.run()


def fetch(at, url="https://jobs.example.com/1"):
    at.text_input(key="manual_job_fetch_url").set_value(url)
    at.button[0].click()
    return at.run()


def test_add_job_fetches_and_fills_the_review_form():
    at = fetch(add_job_app({"listing": listing()}))
    assert not at.exception
    assert at.text_input(key="manual_job_title").value == "Security Engineer"
    assert at.text_input(key="manual_job_company").value == "Acme"
    assert at.text_input(key="manual_job_location").value == "Vienna"
    assert at.text_input(key="manual_job_listing_url").value == "https://jobs.example.com/1"
    assert at.text_area(key="manual_job_jd").value == JD
    assert any("Greenhouse job board" in item.value for item in at.success)
    assert any("guessed from the URL" in item.value for item in at.warning)

    at.button(key="FormSubmitter:add-manual-job-Add & Rate").click()
    at = at.run()
    created = [call for call in at.session_state["calls"] if call[0] == "create"]
    assert created and created[0][1]["location"] == "Vienna"
    assert created[0][1]["title"] == "Security Engineer"
    assert any("Job added · AI Fit 81" in item.value for item in at.success)


def test_add_job_fetch_failure_keeps_the_paste_form():
    at = fetch(add_job_app({"fetch_error": "The site refused the request."}))
    assert not at.exception
    assert any("refused the request" in item.value and "paste the description" in item.value for item in at.error)
    assert at.text_input(key="manual_job_listing_url").value == "https://jobs.example.com/1"
    assert at.text_area(key="manual_job_jd").value == ""


def test_add_job_offers_the_existing_job_instead_of_a_copy():
    match = {"id": 7, "title": "Security Engineer", "company": "Acme", "location": "Vienna", "source": "greenhouse",
             "description_kind": "full", "description": "Stored full JD", "availability_status": "active"}
    at = fetch(add_job_app({"listing": listing(), "matches": [match]}))
    assert not at.exception
    assert any("already on your board" in item.value for item in at.warning)
    assert not [widget for widget in at.text_area if widget.key == "manual_job_jd"]

    at.button(key="rate-existing-job-7").click()
    at = at.run()
    assert ("rate", 7, "Stored full JD") in at.session_state["calls"]
    assert not [call for call in at.session_state["calls"] if call[0] == "create"]
    at = at.run()
    assert any("Already on your board · AI Fit 77" in item.value for item in at.success)


def test_add_job_can_add_a_duplicate_on_request_and_keeps_fetched_values():
    match = {"id": 7, "title": "Security Engineer", "company": "Acme", "source": "manual",
             "description_kind": "full", "description": "Stored", "availability_status": "active"}
    at = fetch(add_job_app({"listing": listing(), "matches": [match]}))
    at.button(key="add-duplicate-manual-job").click()
    at = at.run().run()
    assert not at.exception
    assert at.text_input(key="manual_job_title").value == "Security Engineer"
    assert at.text_area(key="manual_job_jd").value == JD


def test_add_job_checks_typed_urls_for_duplicates_before_creating():
    match = {"id": 3, "title": "Security Engineer", "company": "Acme", "source": "lever",
             "description_kind": "snippet", "description": None, "availability_status": "active"}
    at = add_job_app({"matches": [match]})
    at.text_input(key="manual_job_title").set_value("Security Engineer")
    at.text_input(key="manual_job_company").set_value("Acme")
    at.text_input(key="manual_job_listing_url").set_value("https://jobs.lever.co/acme/x")
    at.text_area(key="manual_job_jd").set_value(JD)
    at.button(key="FormSubmitter:add-manual-job-Add & Rate").click()
    at = at.run()
    assert ("find", ("https://jobs.lever.co/acme/x",)) in at.session_state["calls"]
    assert not [call for call in at.session_state["calls"] if call[0] == "create"]
    at = at.run()
    assert any("already on your board" in item.value for item in at.warning)

    # The snippet-only job is rated with the JD typed into the hidden form.
    at.button(key="rate-existing-job-3").click()
    at = at.run()
    assert ("rate", 3, JD.strip()) in at.session_state["calls"]


def test_add_job_failed_refetch_clears_the_previous_listing():
    at = fetch(add_job_app({"listing": listing()}))
    at.session_state["scenario"] = {"fetch_error": "The listing was not found."}
    at = fetch(at, "https://jobs.example.com/2")
    assert not at.exception
    assert at.text_input(key="manual_job_title").value == ""
    assert at.text_area(key="manual_job_jd").value == ""
    assert at.text_input(key="manual_job_listing_url").value == "https://jobs.example.com/2"
