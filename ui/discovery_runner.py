"""Local background runner for the dashboard's existing discovery pipeline."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4
from matching.discovery_runtime import bun_command as _bun_command


ROOT = Path(__file__).resolve().parents[1]
STATUS_FILE = ROOT / ".diagnostics" / "dashboard-discovery.json"
LOG_FILE = ROOT / ".diagnostics" / "dashboard-discovery.log"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def format_elapsed(started_at: str | None, finished_at: str | None) -> str:
    """Format a discovery run's persisted timestamps as a concise duration."""
    if not started_at or not finished_at:
        return "duration unavailable"
    try:
        started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        finished = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return "duration unavailable"
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    if finished.tzinfo is None:
        finished = finished.replace(tzinfo=timezone.utc)
    seconds = max(0, int((finished - started).total_seconds()))
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    temporary.replace(path)


# A search normally takes minutes; one still "running" after this long, whose
# process can't be checked (no recorded pid), is treated as abandoned.
STALE_RUN_SECONDS = 3 * 60 * 60
INTERRUPTED_ERROR = (
    "The search stopped unexpectedly, possibly because the app or computer restarted. "
    "You can start a new search."
)


def _is_discovery_command(cmdline: bytes) -> bool:
    """Whether /proc cmdline is ``python .../run_dashboard_discovery.py ...`` (see start_discovery).

    Only the script argument counts: a substring match also accepted e.g.
    ``pytest tests/test_run_dashboard_discovery.py`` as a live search.
    """
    args = cmdline.split(b"\0")
    return len(args) > 1 and Path(os.fsdecode(args[1])).name == "run_dashboard_discovery.py"


def _discovery_process_alive(pid: Any) -> bool | None:
    """True/False when it can be determined, None when it cannot."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    proc = Path("/proc") / str(pid)
    if Path("/proc/self").exists():
        try:
            # A reused pid or an unreaped (zombie) child is not our live search.
            if proc.joinpath("stat").read_text().split(")")[-1].split()[0] == "Z":
                return False
            return _is_discovery_command(proc.joinpath("cmdline").read_bytes())
        except (FileNotFoundError, ProcessLookupError):
            return False
        except OSError:
            return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return None
    return True


def _run_age_seconds(status: dict[str, Any]) -> float | None:
    try:
        started = datetime.fromisoformat(str(status.get("started_at")).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - started).total_seconds()


def _is_abandoned(status: dict[str, Any]) -> bool:
    alive = _discovery_process_alive(status.get("pid"))
    if alive is not None:
        return not alive
    age = _run_age_seconds(status)
    return age is not None and age > STALE_RUN_SECONDS


def read_discovery_status(path: Path = STATUS_FILE) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    if not isinstance(value, dict):
        return None
    if value.get("status") == "running" and _is_abandoned(value):
        # Record the failure so the search button unlocks and the user is told.
        value.update(status="failed", finished_at=_now(), error=INTERRUPTED_ERROR)
        try:
            _write_json(path, value)
        except OSError:
            pass
    return value


def start_discovery(*, user_id: str, limit: int | None = None) -> dict[str, Any]:
    """Start one combined discovery pass in a detached process."""
    if not user_id.strip():
        raise ValueError("A current user ID is required to start discovery.")
    current = read_discovery_status(STATUS_FILE)
    if current and current.get("status") == "running":
        return current

    bun = _bun_command()  # Fail before claiming that a background search started.

    run_id = uuid4().hex
    status = {
        "run_id": run_id,
        "passes": ["broad"],
        "status": "running",
        "stage": "starting",
        "started_at": _now(),
        "finished_at": None,
        "result": None,
        "error": None,
    }
    _write_json(STATUS_FILE, status)
    command = [sys.executable, str(ROOT / "scripts" / "run_dashboard_discovery.py"), "--status-file", str(STATUS_FILE), "--log-file", str(LOG_FILE), "--user-id", user_id]
    if limit is not None:
        command.extend(["--limit", str(limit)])
    environment = os.environ.copy()
    environment['PATH'] = str(Path(bun).parent) + os.pathsep + environment.get('PATH', '')
    try:
        subprocess.Popen(
            command, cwd=ROOT, env=environment, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        status.update(status='failed', stage='starting', finished_at=_now(),
                      error='Could not launch discovery. Check the local Python environment.')
        _write_json(STATUS_FILE, status)
        raise RuntimeError(status['error']) from None
    return status
