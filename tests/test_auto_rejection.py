"""Applications left at "applied" are rejected after 40 days, and a rejection can be undone."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

import ui.dashboard_lifecycle as dashboard_lifecycle
from matching.application_lifecycle import (
    AUTO_REJECT_AFTER_DAYS,
    can_transition,
    due_for_auto_rejection,
    stage_before_rejection,
)
from matching.candidate_profile_persistence import PersistenceError
from tests.dashboard_patching import patch_dashboard

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def _days_ago(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat()


class ApplicationsClient:
    """Fake PostgREST over applications; PATCH honours its id and status filters."""

    def __init__(self, rows):
        self.rows = [dict(row) for row in rows]
        self.writes = []

    def get_json(self, path):
        table, _, query = path.removeprefix("/rest/v1/").partition("?")
        params = {key: values[0] for key, values in parse_qs(query).items()}
        if table == "job_reviews":
            return []
        assert table == "applications", path
        rows = [row for row in self.rows if f"eq.{row['job_id']}" == params.get("job_id", f"eq.{row['job_id']}")]
        if "status" in params:
            rows = [row for row in rows if f"eq.{row['status']}" == params["status"]]
        if "applied_at" in params:
            cutoff = datetime.fromisoformat(params["applied_at"].removeprefix("lt."))
            rows = [row for row in rows if row.get("applied_at") and datetime.fromisoformat(row["applied_at"]) < cutoff]
        return [dict(row) for row in rows]

    def json_request(self, method, path, payload, *, prefer=None):
        assert method == "PATCH" and path.startswith("/rest/v1/applications?"), path
        self.writes.append((path, payload))
        params = {key: values[0] for key, values in parse_qs(path.partition("?")[2]).items()}
        changed = []
        for row in self.rows:
            if f"eq.{row['id']}" != params["id"]:
                continue
            if "status" in params and f"eq.{row['status']}" != params["status"]:
                continue
            row.update(payload)
            changed.append(dict(row))
        return changed

    def by_id(self, app_id):
        return next(row for row in self.rows if row["id"] == app_id)


@pytest.fixture
def session(monkeypatch):
    state = {}
    reruns = []
    patch_dashboard(monkeypatch, "st", SimpleNamespace(
        session_state=state, rerun=lambda **kwargs: reruns.append(kwargs),
    ))
    return SimpleNamespace(state=state, reruns=reruns)


# --- rules -----------------------------------------------------------------

@pytest.mark.parametrize("application, expected", [
    ({"applied_at": _days_ago(50)}, "applied"),
    ({"applied_at": _days_ago(50), "interview_at": _days_ago(20)}, "interview"),
    ({"applied_at": _days_ago(50), "interview_at": _days_ago(20), "offer_at": _days_ago(5)}, "offer"),
    # Reopened and applied again: the newer applied date beats an old interview.
    ({"applied_at": _days_ago(3), "interview_at": _days_ago(90)}, "applied"),
    ({"applied_at": _days_ago(10), "interview_at": _days_ago(10)}, "interview"),
    ({}, None),
])
def test_stage_before_rejection_is_the_latest_stage_reached(application, expected):
    assert stage_before_rejection(application) == expected


@pytest.mark.parametrize("application, expected", [
    ({"status": "applied", "applied_at": _days_ago(AUTO_REJECT_AFTER_DAYS)}, True),
    ({"status": "applied", "applied_at": _days_ago(AUTO_REJECT_AFTER_DAYS - 0.01)}, False),
    ({"status": "applied", "applied_at": _days_ago(60), "status_changed_at": _days_ago(60)}, True),
    # Undone auto-rejection: the undo restarts the wait.
    ({"status": "applied", "applied_at": _days_ago(60), "status_changed_at": _days_ago(2)}, False),
    ({"status": "interview", "applied_at": _days_ago(90)}, False),
    ({"status": "rejected", "applied_at": _days_ago(90)}, False),
    ({"status": "applied", "applied_at": None}, False),
])
def test_due_for_auto_rejection_after_forty_days_without_change(application, expected):
    assert due_for_auto_rejection(application, NOW) is expected


def test_only_rejected_applications_can_be_undone():
    assert can_transition("rejected", "undo_rejection")
    for state in ("applied", "interview", "offer", "hired", "withdrawn", "no_response", "archived"):
        assert not can_transition(state, "undo_rejection")


# --- sweep -----------------------------------------------------------------

def test_sweep_rejects_only_stale_applied_rows():
    from ui.dashboard_lifecycle import auto_reject_stale_applications

    client = ApplicationsClient([
        {"id": 1, "job_id": 11, "status": "applied", "applied_at": _days_ago(45), "status_changed_at": _days_ago(45)},
        {"id": 2, "job_id": 12, "status": "applied", "applied_at": _days_ago(10), "status_changed_at": _days_ago(10)},
        {"id": 3, "job_id": 13, "status": "interview", "applied_at": _days_ago(80), "status_changed_at": _days_ago(30)},
        {"id": 4, "job_id": 14, "status": "applied", "applied_at": _days_ago(70), "status_changed_at": _days_ago(1)},
    ])

    assert auto_reject_stale_applications(client, user_id="u1", now=NOW) == [11]

    rejected = client.by_id(1)
    assert rejected["status"] == "rejected"
    assert rejected["rejected_at"] == rejected["status_changed_at"] == NOW.isoformat()
    assert rejected["applied_at"] == _days_ago(45)
    assert [client.by_id(i)["status"] for i in (2, 3, 4)] == ["applied", "interview", "applied"]
    path, _ = client.writes[0]
    assert "user_id=eq.u1" in path and "status=eq.applied" in path


def test_sweep_never_overwrites_a_status_set_meanwhile():
    from ui.dashboard_lifecycle import auto_reject_stale_applications

    client = ApplicationsClient([
        {"id": 1, "job_id": 11, "status": "applied", "applied_at": _days_ago(45)},
    ])
    original_get = client.get_json

    def get_then_user_moves_to_interview(path):
        rows = original_get(path)
        client.by_id(1)["status"] = "interview"
        return rows

    client.get_json = get_then_user_moves_to_interview
    assert auto_reject_stale_applications(client, user_id="u1", now=NOW) == []
    assert client.by_id(1)["status"] == "interview"


# --- undo ------------------------------------------------------------------

@pytest.mark.parametrize("dates, expected", [
    ({"applied_at": _days_ago(45)}, "applied"),
    ({"applied_at": _days_ago(45), "interview_at": _days_ago(10)}, "interview"),
])
def test_undo_rejection_returns_to_the_previous_stage(session, dates, expected):
    from ui.dashboard_lifecycle import transition_job_lifecycle

    client = ApplicationsClient([{
        "id": 1, "job_id": 11, "status": "rejected", "rejected_at": _days_ago(1), **dates,
    }])
    transition_job_lifecycle(client, user_id="u1", job_id=11, target="undo_rejection", has_current_fit=True)

    row = client.by_id(1)
    assert row["status"] == expected
    assert row["rejected_at"] is None
    assert {key: row[key] for key in dates} == dates
    assert "status=eq.rejected" in client.writes[0][0]
    override = session.state["dashboard_lifecycle_overrides"]["u1"][11]
    assert override["application_status"] == override["review_status"] == expected


def test_undone_auto_rejection_then_interview_is_never_auto_rejected_again(session):
    from ui.dashboard_lifecycle import (
        auto_reject_stale_applications,
        transition_job_lifecycle,
    )

    client = ApplicationsClient([
        {"id": 1, "job_id": 11, "status": "applied", "applied_at": _days_ago(45), "status_changed_at": _days_ago(45)},
    ])
    assert auto_reject_stale_applications(client, user_id="u1", now=NOW) == [11]
    transition_job_lifecycle(client, user_id="u1", job_id=11, target="undo_rejection", has_current_fit=True)
    assert client.by_id(1)["status"] == "applied"

    # Right after the undo the sweep leaves it alone, even though applied_at is old.
    assert auto_reject_stale_applications(client, user_id="u1") == []
    transition_job_lifecycle(client, user_id="u1", job_id=11, target="interview", has_current_fit=True)
    assert client.by_id(1)["status"] == "interview"
    assert auto_reject_stale_applications(client, user_id="u1", now=NOW + timedelta(days=400)) == []


@pytest.mark.parametrize("row, message", [
    ({"status": "rejected"}, "no earlier stage"),
    ({"status": "applied", "applied_at": _days_ago(3)}, "Only a rejected application"),
    ({"status": "withdrawn", "applied_at": _days_ago(3)}, "Only a rejected application"),
])
def test_undo_rejection_refuses_without_writing(session, row, message):
    from ui.dashboard_lifecycle import transition_job_lifecycle

    client = ApplicationsClient([{"id": 1, "job_id": 11, **row}])
    with pytest.raises(PersistenceError, match=message):
        transition_job_lifecycle(client, user_id="u1", job_id=11, target="undo_rejection")
    assert client.writes == []


# --- session check and notice ------------------------------------------------

def test_check_runs_hourly_and_leaves_a_notice(session, monkeypatch):
    import ui.dashboard as dashboard

    calls = []
    invalidations = []
    patch_dashboard(monkeypatch, "auto_reject_stale_applications",
                        lambda client, *, user_id: calls.append(user_id) or [11, 12])
    patch_dashboard(monkeypatch, "invalidate_supabase_read_cache", lambda: invalidations.append(1))
    clock = iter([1000.0, 2000.0, 5000.0, 5000.0])  # set; check; check; set
    monkeypatch.setattr(dashboard.time, "monotonic", lambda: next(clock))

    dashboard_lifecycle.run_auto_rejection_check(object(), user_id="u1")
    dashboard_lifecycle.run_auto_rejection_check(object(), user_id="u1")  # 1000 s later: skipped
    assert calls == ["u1"] and invalidations == [1]
    assert session.state["auto_rejected_flash"] == 2
    overrides = session.state["dashboard_lifecycle_overrides"]["u1"]
    assert {job_id: o["application_status"] for job_id, o in overrides.items()} == {11: "rejected", 12: "rejected"}

    dashboard_lifecycle.run_auto_rejection_check(object(), user_id="u1")  # 4000 s after the first: runs
    assert calls == ["u1", "u1"]
    assert session.state["auto_rejected_flash"] == 4


def test_failed_check_is_quiet_and_retried_next_hour(session, monkeypatch):

    def fail(client, *, user_id):
        raise PersistenceError("offline")

    patch_dashboard(monkeypatch, "auto_reject_stale_applications", fail)
    dashboard_lifecycle.run_auto_rejection_check(object(), user_id="u1")
    assert "auto_rejected_flash" not in session.state
    assert "auto_reject_checked_at" in session.state


def test_show_closed_switches_page_with_a_full_rerun(session):

    dashboard_lifecycle._open_closed_applications()
    assert session.state["_pending_app_page"] == "Applications"
    assert session.state["application_stage_filter"] == "Closed"

    dashboard_lifecycle._honor_app_rerun_request()
    assert session.reruns == [{"scope": "app"}]
    dashboard_lifecycle._honor_app_rerun_request()
    assert session.reruns == [{"scope": "app"}]
