"""Fetch a job listing from its URL, and find jobs already on the board for it."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from matching.candidate_profile_persistence import PersistenceError, SupabaseRestClient
from matching.discovery_runtime import bun_command

ROOT = Path(__file__).resolve().parents[1]
FETCH_SCRIPT = ROOT / "tools" / "fetch_listing.ts"
FETCH_TIMEOUT_SECONDS = 90
MAX_EXISTING_MATCHES = 5

_TRACKING_PARAM = re.compile(r"^(utm_|fbclid$|gclid$|msclkid$|mc_cid$|mc_eid$|trk$|trackingid$|refid$)", re.IGNORECASE)
_SECRET_ENV = re.compile(r"(SECRET|TOKEN|PASSWORD|API_KEY|SERVICE_ROLE|PRIVATE)", re.IGNORECASE)

METHOD_LABELS = {
    "greenhouse_api": "the Greenhouse job board",
    "lever_api": "the Lever job board",
    "ashby_api": "the Ashby job board",
    "smartrecruiters_api": "the SmartRecruiters job board",
    "json_ld": "the page's structured job data",
    "source_detail": "the job board",
    "page_text": "the page text",
}


class ListingFetchError(RuntimeError):
    """The listing could not be fetched; the message is safe to show the user."""

    def __init__(self, message: str, *, code: str = "fetch_failed"):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class FetchedListing:
    url: str
    final_url: str
    method: str
    source: str | None
    title: str | None
    company: str | None
    location: str | None
    employment_type: str | None
    description: str
    application_url: str | None
    closed: bool = False
    warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def method_label(self) -> str:
        return METHOD_LABELS.get(self.method, "the listing page")


def _optional_text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def parse_fetch_output(stdout: str) -> FetchedListing:
    try:
        data = json.loads(stdout)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ListingFetchError("The listing fetcher returned an invalid result.") from exc
    if not isinstance(data, dict):
        raise ListingFetchError("The listing fetcher returned an invalid result.")
    if data.get("ok") is not True:
        reason = _optional_text(data.get("reason")) or "The listing could not be fetched."
        raise ListingFetchError(reason, code=str(data.get("code") or "fetch_failed"))
    description = data.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ListingFetchError("No job description was found on this page.", code="no_listing")
    warnings = data.get("warnings")
    return FetchedListing(
        url=str(data.get("inputUrl") or ""),
        final_url=str(data.get("finalUrl") or data.get("inputUrl") or ""),
        method=str(data.get("method") or ""),
        source=_optional_text(data.get("source")),
        title=_optional_text(data.get("title")),
        company=_optional_text(data.get("company")),
        location=_optional_text(data.get("location")),
        employment_type=_optional_text(data.get("employmentType")),
        description=description.strip(),
        application_url=_optional_text(data.get("applicationUrl")),
        closed=data.get("closed") is True,
        warnings=tuple(str(item) for item in warnings if isinstance(item, str)) if isinstance(warnings, list) else (),
    )


def _fetch_environment() -> dict[str, str]:
    # The fetcher only reads public pages; keep service credentials out of it.
    return {key: value for key, value in os.environ.items() if not _SECRET_ENV.search(key)}


def fetch_listing(url: str, *, run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run) -> FetchedListing:
    """Fetch and parse one listing for review. Nothing is saved."""

    from .dashboard_verification import validate_listing_url

    try:
        normalized = validate_listing_url(url)
    except ValueError as exc:
        raise ListingFetchError(str(exc), code="invalid_url") from exc
    try:
        bun = bun_command()
    except RuntimeError as exc:
        raise ListingFetchError("The local Bun runtime is unavailable, so listings can't be fetched. Paste the description instead.") from exc
    try:
        completed = run(
            [str(bun), str(FETCH_SCRIPT), "--url", normalized],
            cwd=ROOT,
            env=_fetch_environment(),
            capture_output=True,
            text=True,
            timeout=FETCH_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ListingFetchError("Fetching the listing took too long. Paste the description instead.") from exc
    except OSError as exc:
        raise ListingFetchError("The listing fetcher could not start.") from exc
    if completed.returncode != 0:
        raise ListingFetchError("The listing fetcher failed. Paste the description instead.")
    return parse_fetch_output(completed.stdout)


# ---------------------------------------------------------------------------
# Duplicate detection


def normalized_listing_url(url: str) -> str | None:
    """Comparable form of a listing URL: no fragment, tracking params or trailing slash."""

    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    if parsed.port and not ((parsed.scheme == "https" and parsed.port == 443) or (parsed.scheme == "http" and parsed.port == 80)):
        host = f"{host}:{parsed.port}"
    query = urlencode(sorted((key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True) if not _TRACKING_PARAM.match(key)))
    path = parsed.path.rstrip("/") or "/"
    return urlunparse((parsed.scheme, host, path, "", query, ""))


def listing_url_variants(url: str) -> list[str]:
    """Spellings of the same listing URL that may be stored on a job row."""

    raw = url.strip()
    variants = [raw]
    normalized = normalized_listing_url(raw)
    if normalized:
        variants.append(normalized)
        if "?" not in normalized and not normalized.endswith("/"):
            variants.append(normalized + "/")
        if normalized.startswith("https://"):
            variants.append("http://" + normalized[len("https://"):])
        parsed = urlparse(normalized)
        if parsed.hostname and parsed.hostname.startswith("www."):
            variants.append(normalized.replace("://www.", "://", 1))
        elif parsed.hostname:
            variants.append(normalized.replace("://", "://www.", 1))
    return list(dict.fromkeys(value for value in variants if value))


def _host_is(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def listing_source_ids(url: str) -> list[tuple[str, str]]:
    """(source, source_job_id) pairs that discovery stores for this listing URL."""

    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return []
    host = (parsed.hostname or "").lower()
    path = parsed.path
    parts = [part for part in path.split("/") if part]
    query = dict(parse_qsl(parsed.query))
    ids: list[tuple[str, str]] = []

    gh_jid = query.get("gh_jid")
    if gh_jid and gh_jid.isdigit():
        ids.append(("greenhouse", gh_jid))
    if _host_is(host, "greenhouse.io"):
        if len(parts) >= 3 and parts[1] == "jobs" and parts[2].isdigit():
            ids.append(("greenhouse", parts[2]))
        token = query.get("token")
        if parts[:1] == ["embed"] and token and token.isdigit():
            ids.append(("greenhouse", token))
    elif host in {"jobs.lever.co", "jobs.eu.lever.co"} and len(parts) >= 2:
        ids.append(("lever", parts[1].lower()))
    elif host == "jobs.ashbyhq.com" and len(parts) >= 2:
        ids.append(("ashby", parts[1].lower()))
    elif host in {"jobs.smartrecruiters.com", "careers.smartrecruiters.com"} and len(parts) >= 2:
        match = re.match(r"(\d{6,})", parts[2] if parts[1] == "job" and len(parts) >= 3 else parts[1])
        if match:
            ids.append(("smartrecruiters", match.group(1)))
    elif _host_is(host, "linkedin.com"):
        match = re.search(r"(?:-|/)(\d{6,})(?:/|$)", path) or re.fullmatch(r"(\d{6,})", query.get("currentJobId", ""))
        if match:
            ids.append(("linkedin-search", match.group(1)))
    elif _host_is(host, "jobgether.com"):
        match = re.search(r"/offer/([0-9a-f]{24})", path, re.IGNORECASE)
        if match:
            ids.append(("jobgether-search", match.group(1).lower()))
    elif _host_is(host, "jobicy.com"):
        match = re.search(r"/jobs/(\d+)", path)
        if match:
            ids.append(("jobicy-search", match.group(1)))
    elif _host_is(host, "remotive.com"):
        match = re.search(r"-(\d+)/?$", path)
        if match:
            ids.append(("remotive-search", match.group(1)))
    elif (_host_is(host, "remoteok.com") or _host_is(host, "remoteok.io")) and parts:
        ids.append(("remoteok-search", parts[-1]))
    elif _host_is(host, "arbeitnow.com") and parts:
        ids.append(("arbeitnow-search", parts[-1]))
    return list(dict.fromkeys(ids))


def _quoted(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def find_existing_jobs(client: SupabaseRestClient, *, user_id: str, urls: list[str | None]) -> list[dict[str, Any]]:
    """Jobs visible to this user that already represent one of these listing URLs."""

    variants: list[str] = []
    source_ids: list[tuple[str, str]] = []
    for url in urls:
        if url:
            variants += listing_url_variants(url)
            source_ids += listing_source_ids(url)
    variants = list(dict.fromkeys(variants))
    source_ids = list(dict.fromkeys(source_ids))
    if not variants and not source_ids:
        return []
    conditions: list[str] = []
    if variants:
        in_list = ",".join(_quoted(value) for value in variants)
        conditions += [f"application_url.in.({in_list})", f"source_url.in.({in_list})"]
    conditions += [f"and(source.eq.{_quoted(source)},source_job_id.eq.{_quoted(job_id)})" for source, job_id in source_ids]
    visibility = f"or(manual_owner_user_id.is.null,manual_owner_user_id.eq.{_quoted(user_id)})"
    params = urlencode({
        "select": "id,source,source_job_id,source_url,application_url,company,title,location,description,description_kind,availability_status,manual_owner_user_id",
        "and": f"(or({','.join(conditions)}),{visibility})",
        "order": "id.asc",
        "limit": str(MAX_EXISTING_MATCHES),
    })
    rows = client.get_json(f"/rest/v1/jobs?{params}")
    if not isinstance(rows, list):
        raise PersistenceError("Supabase returned invalid job data.")
    return [row for row in rows if isinstance(row, dict)]


def existing_job_jd(row: dict[str, Any], fallback: str | None) -> str | None:
    """The JD to rate an existing job with: its own full JD, else the reviewed one."""

    if row.get("description_kind") == "full" and isinstance(row.get("description"), str) and row["description"].strip():
        return row["description"]
    return fallback.strip() if fallback and fallback.strip() else None
