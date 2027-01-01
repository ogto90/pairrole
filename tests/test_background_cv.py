from concurrent.futures import Future
from dataclasses import replace
from types import SimpleNamespace

import pytest

import ui.dashboard as dashboard
import ui.dashboard_context as dashboard_context
import ui.dashboard_cv as dashboard_cv
from matching.tailored_cv import TailoredCVError
from tests.dashboard_patching import patch_dashboard
from tests.test_dashboard_actions import _dashboard_job


@pytest.fixture
def setup(monkeypatch):
    state = {}
    submitted = []

    def submit(fn, *args, **kwargs):
        future = Future()
        submitted.append((future, fn, args, kwargs))
        return future

    patch_dashboard(monkeypatch, "st", SimpleNamespace(session_state=state, error=lambda text: None))
    patch_dashboard(monkeypatch, "_CV_EXECUTOR", SimpleNamespace(submit=submit))
    job = replace(_dashboard_job(8, "Engineer"), fit_score=78, review_status="rated", description_kind="full", description="Full JD")
    return state, submitted, job


def test_generation_submits_without_blocking_or_rerunning_and_deduplicates(setup):
    state, submitted, job = setup
    for _ in range(2):
        dashboard_cv._generate_cv(job, object(), "user-1", 2, 7, "private", force=False)
    assert len(submitted) == 1
    future, fn, _, kwargs = submitted[0]
    assert not future.done()
    assert fn is dashboard_cv.generate_or_reuse_tailored_cv
    assert kwargs["candidate_profile_id"] == 7
    assert dashboard_context._job_operation_busy(8)
    assert not dashboard_context._job_operation_busy(9)
    assert not dashboard_cv._collect_cv_task("user-1", 8, "private")


def test_completion_patches_only_target_card_and_collects_once(setup):
    state, submitted, job = setup
    other = _dashboard_job(9, "Other")
    state["dashboard_jobs_snapshot_by_user"] = {"user-1": [job, other]}
    dashboard_cv._generate_cv(job, object(), "user-1", 2, 7, "private", force=False)
    submitted[0][0].set_result({"row": {"id": 42, "pdf_file_path": "user-1/tailored/8/cv.pdf", "tex_file_path": "user-1/tailored/8/cv.tex"}})
    assert dashboard_cv._collect_cv_task("user-1", 8, "private")
    updated, unchanged = state["dashboard_jobs_snapshot_by_user"]["user-1"]
    assert updated.tailored_cv_id == 42
    assert unchanged is other
    assert not dashboard_context._job_operation_busy(8)
    assert not dashboard_cv._collect_cv_task("user-1", 8, "private")


def test_completed_cv_keeps_snapshot_valid_and_does_not_request_another_refresh(setup, monkeypatch):
    from matching.candidate_profile_persistence import supabase_data_revision

    state, submitted, job = setup
    other = _dashboard_job(9, "Other")
    context = ([job, other], 7, "user-1", 2, "private")
    dashboard_context.save_dashboard_context_snapshot("user-1", context, change_cursor="2026-10-08T00:00:00Z")
    revision = supabase_data_revision()
    dashboard_cv._generate_cv(job, object(), "user-1", 2, 7, "private", force=False)
    submitted[0][0].set_result({"row": {"id": 42, "pdf_file_path": "user-1/tailored/8/cv.pdf"}})
    assert dashboard_cv._collect_cv_task("user-1", 8, "private")
    updated = dashboard_context.get_dashboard_context_snapshot("user-1")
    assert updated is not None and updated[0][1] is other
    assert state["dashboard_context_revision_by_user"]["user-1"] == revision
    patch_dashboard(monkeypatch, "_changed_job_ids_since", lambda *args: ({8}, False))
    patch_dashboard(monkeypatch, "_load_dashboard_context_rows", lambda *args, **kwargs: ([updated[0][0]], *updated[1:]))
    client = SimpleNamespace(
        resolve_active_base_cv=lambda user: SimpleNamespace(id=2),
        list_profiles=lambda *args: [{"id": 7, "is_active": True}],
    )
    assert dashboard_context.sync_dashboard_context(client, "user-1") == 0
    assert dashboard_context.get_dashboard_context_snapshot("user-1")[0][1] is other


def test_failure_preserves_existing_cv_and_allows_retry(setup):
    state, submitted, job = setup
    job = replace(job, tailored_cv_id=4, tailored_pdf_path="old.pdf")
    state["dashboard_jobs_snapshot_by_user"] = {"user-1": [job]}
    dashboard_cv._generate_cv(job, object(), "user-1", 2, 7, "private", force=True)
    submitted[0][0].set_exception(TailoredCVError("Compilation failed"))
    assert not dashboard_cv._collect_cv_task("user-1", 8, "private")
    assert state["dashboard_jobs_snapshot_by_user"]["user-1"][0] is job
    assert state["tailored_cv_errors"][("user-1", 8)] == "Compilation failed"
    dashboard_cv._generate_cv(job, object(), "user-1", 2, 7, "private", force=True)
    assert len(submitted) == 2
    assert not state["tailored_cv_errors"]


def test_different_cards_can_generate_independently(setup):
    _, submitted, job = setup
    for job_id in (8, 9):
        dashboard_cv._generate_cv(replace(job, id=job_id), object(), "user-1", 2, 7, "private", force=False)
    assert len(submitted) == 2
    assert dashboard_context._job_operation_busy(8) and dashboard_context._job_operation_busy(9)


def test_poll_notifies_once_and_reloads_apply_eligibility(setup, monkeypatch):
    _, submitted, job = setup
    notifications = []
    renders = []
    reruns = []

    class AppRerun(Exception):
        pass

    dashboard.st.toast = notifications.append
    dashboard.st.rerun = lambda: (reruns.append(True), (_ for _ in ()).throw(AppRerun()))
    patch_dashboard(monkeypatch, "_render_cv_actions", lambda *args: renders.append(args[0].id))
    dashboard_cv._generate_cv(job, object(), "user-1", 2, 7, "private", force=False)
    submitted[0][0].set_result({"row": {"id": 42, "pdf_file_path": "user-1/tailored/8/cv.pdf"}})
    poll = dashboard_cv._poll_cv_controls.__wrapped__
    with pytest.raises(AppRerun):
        poll(job, object(), "user-1", 2, 7, "private")
    assert len(notifications) == 1
    assert reruns == [True]
    assert renders == []


def test_ready_download_is_read_only_on_click_and_keeps_existing_actions(setup, monkeypatch):
    from contextlib import nullcontext

    state, _, job = setup
    job = replace(job, tailored_cv_id=42, tailored_pdf_path="user-1/tailored/8/cv.pdf")
    downloads = []
    buttons = []
    reads = []
    dashboard.st.popover = lambda *args, **kwargs: nullcontext()
    dashboard.st.download_button = lambda *args, **kwargs: downloads.append(kwargs)
    dashboard.st.button = lambda label, **kwargs: buttons.append(label)
    dashboard.st.link_button = lambda label, *args, **kwargs: buttons.append(label)
    patch_dashboard(monkeypatch, "_download_tailored_pdf_cached", lambda *args: reads.append(args) or b"%PDF-fake")
    patch_dashboard(monkeypatch, "tailoring_readiness", lambda *args: None)
    for _ in range(2):
        dashboard_cv._render_cv_actions(job, object(), "user-1", 2, 7, "private")
    assert reads == []  # rendering cards must not download PDFs
    assert all(callable(item["data"]) and item["on_click"] == "ignore" for item in downloads)
    assert downloads[0]["data"]() == b"%PDF-fake"
    assert len(reads) == 1
    assert "Regenerate" in buttons and "View diff" in buttons


def test_streamlit_generate_click_only_reruns_cv_fragment(monkeypatch):
    from streamlit.testing.v1 import AppTest

    submitted = []
    def submit(*args, **kwargs):
        future = Future()
        submitted.append(future)
        return future
    patch_dashboard(monkeypatch, "_CV_EXECUTOR", SimpleNamespace(submit=submit))
    patch_dashboard(monkeypatch, "tailoring_readiness", lambda *args: None)
    app = AppTest.from_string('''
import streamlit as st
from dataclasses import replace
from tests.test_dashboard_actions import _dashboard_job
from ui.dashboard_cv import _render_cv_controls
st.session_state["page_runs"] = st.session_state.get("page_runs", 0) + 1
job = replace(_dashboard_job(8, "Engineer"), fit_score=78, review_status="rated", description_kind="full", description="Full JD")
_render_cv_controls(job, object(), "user-1", 2, 7, "private")
''', default_timeout=10).run()
    assert not app.exception
    app.button(key="generate-cv-8").click().run()
    assert not app.exception
    assert len(submitted) == 1
    assert app.button(key="cv-progress-8").disabled


def test_generate_is_disabled_until_tailoring_is_ready(monkeypatch):
    from streamlit.testing.v1 import AppTest

    reason = "Confirm the tailoring guardrails in Profile first."
    patch_dashboard(monkeypatch, "tailoring_readiness", lambda *args: reason)
    app = AppTest.from_string('''
from dataclasses import replace
from tests.test_dashboard_actions import _dashboard_job
from ui.dashboard_cv import _render_cv_controls
job = replace(_dashboard_job(8, "Engineer"), fit_score=78, review_status="rated", description_kind="full", description="Full JD")
_render_cv_controls(job, object(), "user-1", 2, 7, "private")
''', default_timeout=10).run()
    assert not app.exception
    button = app.button(key="generate-cv-8")
    assert button.disabled and button.help == reason


def test_tailoring_readiness_reads_the_base_cv_state():
    from ui.dashboard_cv import tailoring_readiness

    class Client:
        def __init__(self, row):
            self.row, self.paths = row, []

        def get_json(self, path):
            self.paths.append(path)
            return [self.row]

    tailoring_readiness.clear()
    client = Client({"cv_template_contract": None})
    assert "does not follow the PairRole CV template" in tailoring_readiness(client, "user-1", 2)
    assert "is_base=eq.true" in client.paths[0] and "user_id=eq.user-1" in client.paths[0]
    tailoring_readiness.clear()
    # An old unconfirmed guardrails block no longer gates tailoring; rules live on Profile.
    assert tailoring_readiness(
        Client({"cv_template_contract": "v1", "tailoring_guardrails_sha256": "a" * 64}), "user-1", 2) is None
    tailoring_readiness.clear()
    assert tailoring_readiness(Client({"cv_template_contract": "v1"}), "user-1", 2) is None
    tailoring_readiness.clear()
