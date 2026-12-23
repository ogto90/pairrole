import sys
from pathlib import Path
from unittest.mock import patch

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import app  # noqa: E402
from ui import listing_import, manual_jd  # noqa: E402

scenario = st.session_state.setdefault("scenario", {})
calls = st.session_state.setdefault("calls", [])


def fake_fetch(url):
    calls.append(("fetch", url))
    if scenario.get("fetch_error"):
        raise listing_import.ListingFetchError(scenario["fetch_error"])
    return scenario["listing"]


def fake_find(_client, *, user_id, urls):
    calls.append(("find", tuple(url for url in urls if url)))
    return scenario.get("matches", [])


def fake_rate(_client, **kwargs):
    calls.append(("rate", kwargs["job_id"], kwargs["jd_text"]))
    return {"fit_score": 77}


def fake_create(_client, **kwargs):
    calls.append(("create", kwargs))
    return {"job": {"id": 99, "title": kwargs["title"], "company": kwargs["company"]}, "rating": {"fit_score": 81}}


# AppTest can't do fragment-scoped reruns; stopping the run stands in for a rerun
# (it halts the script the same way) and the test runs the app again.
with (
    patch.object(listing_import, "fetch_listing", fake_fetch),
    patch.object(listing_import, "find_existing_jobs", fake_find),
    patch.object(manual_jd, "rate_job_with_manual_jd", fake_rate),
    patch.object(app, "create_and_rate_manual_job", fake_create),
    patch.object(st, "rerun", lambda **_kwargs: st.stop()),
):
    app.render_add_job(object(), user_id="user-1", cv_version_id=1, active_profile_id=2)
