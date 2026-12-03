import json
from datetime import UTC
from unittest.mock import patch

import pytest

from ui.discovery_runner import format_elapsed, read_discovery_status, start_discovery


def test_format_elapsed_shows_discovery_duration():
    assert format_elapsed("2026-10-06T08:00:00Z", "2026-10-06T08:02:09Z") == "2m 9s"
    assert format_elapsed("2026-10-06T08:00:00+02:00", "2026-10-06T09:01:00+02:00") == "1h 1m"
    assert format_elapsed("2026-10-06T08:00:00", "2026-10-06T08:00:06") == "6s"


def test_format_elapsed_handles_invalid_or_missing_timestamps():
    assert format_elapsed(None, "2026-10-06T08:00:00Z") == "duration unavailable"
    assert format_elapsed("bad", "also bad") == "duration unavailable"


def test_read_discovery_status_returns_saved_status(tmp_path):
    path = tmp_path / "status.json"
    path.write_text(json.dumps({"status": "completed", "run_id": "abc"}), encoding="utf-8")
    assert read_discovery_status(path) == {"status": "completed", "run_id": "abc"}


def test_read_discovery_status_handles_missing_or_invalid_file(tmp_path):
    assert read_discovery_status(tmp_path / "missing.json") is None
    invalid = tmp_path / "invalid.json"
    invalid.write_text("not json", encoding="utf-8")
    assert read_discovery_status(invalid) is None


def test_start_discovery_requires_and_forwards_resolved_user_id(monkeypatch, tmp_path):
    import ui.discovery_runner as runner

    monkeypatch.setattr(runner, "STATUS_FILE", tmp_path / "status.json")
    monkeypatch.setattr(runner, "LOG_FILE", tmp_path / "log.txt")
    with patch("ui.discovery_runner.subprocess.Popen") as popen:
        status = start_discovery(user_id="resolved-user")

    assert status["status"] == "running"
    assert status["passes"] == ["broad"]
    command = popen.call_args.args[0]
    assert command[-2:] == ["--user-id", "resolved-user"]


def _running_status(path, **fields):
    from datetime import datetime, timedelta

    age = fields.pop("age", timedelta(minutes=1))
    status = {
        "run_id": "run-1", "status": "running", "stage": "broad search",
        "started_at": (datetime.now(UTC) - age).isoformat(), **fields,
    }
    path.write_text(json.dumps(status), encoding="utf-8")


def test_running_search_whose_process_died_is_marked_failed(tmp_path):
    import subprocess
    import sys

    finished = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
    path = tmp_path / "status.json"
    _running_status(path, pid=int(finished.stdout))

    status = read_discovery_status(path)

    assert status["status"] == "failed"
    assert "stopped unexpectedly" in status["error"]
    assert json.loads(path.read_text())["status"] == "failed"


def test_pid_reused_by_another_program_is_not_a_live_search(tmp_path):
    import os

    path = tmp_path / "status.json"
    _running_status(path, pid=os.getpid())  # pytest, not the discovery script
    assert read_discovery_status(path)["status"] == "failed"


@pytest.mark.parametrize("cmdline, expected", [
    (b"/usr/bin/python3\0/repo/scripts/run_dashboard_discovery.py\0--status-file\0s.json\0", True),
    (b"python\0-m\0pytest\0tests/test_run_dashboard_discovery.py\0-q\0", False),
    (b"python\0/repo/scripts/run_dashboard_discovery.py.bak\0", False),
    (b"run_dashboard_discovery.py\0", False),
    (b"", False),
])
def test_only_the_discovery_script_counts_as_a_live_search(cmdline, expected):
    from ui.discovery_runner import _is_discovery_command

    assert _is_discovery_command(cmdline) is expected


def test_live_search_stays_running(monkeypatch, tmp_path):
    import ui.discovery_runner as runner

    monkeypatch.setattr(runner, "_discovery_process_alive", lambda pid: True)
    path = tmp_path / "status.json"
    _running_status(path, pid=4242)
    assert read_discovery_status(path)["status"] == "running"


def test_search_without_pid_is_abandoned_only_after_the_stale_window(tmp_path):
    from datetime import timedelta

    recent = tmp_path / "recent.json"
    _running_status(recent, age=timedelta(minutes=5))
    assert read_discovery_status(recent)["status"] == "running"

    old = tmp_path / "old.json"
    _running_status(old, age=timedelta(hours=14))
    assert read_discovery_status(old)["status"] == "failed"
