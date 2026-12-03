"""User-specific application workflow states and action rules."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone


APPLICATION_STATES = frozenset({"applied", "interview", "offer", "hired", "rejected", "withdrawn", "no_response"})
REVIEW_STATES = frozenset({"interested", "ignored", "archived"})
CLOSED_STATES = frozenset({"hired", "rejected", "withdrawn", "no_response", "ignored", "archived"})
ACTIVE_APPLICATION_STATES = frozenset({"applied", "interview", "offer"})

# An application still at "applied" this long after it was sent, with no other
# status change in that time, is treated as rejected.
AUTO_REJECT_AFTER_DAYS = 40

# Stages a rejection can be undone to, earliest first, with their date columns.
_UNDO_STAGES = (("applied", "applied_at"), ("interview", "interview_at"), ("offer", "offer_at"))

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "new": frozenset({"applied", "archived"}),
    "rated": frozenset({"applied", "archived"}),
    "applied": frozenset({"interview", "offer", "rejected", "withdrawn", "archived"}),
    "interview": frozenset({"offer", "rejected", "withdrawn", "archived"}),
    "offer": frozenset({"hired", "rejected", "withdrawn", "archived"}),
    "hired": frozenset({"reopen"}),
    "rejected": frozenset({"reopen", "undo_rejection"}),
    "withdrawn": frozenset({"reopen"}),
    "no_response": frozenset({"reopen"}),
    "ignored": frozenset({"reopen"}),
    "archived": frozenset({"reopen"}),
}


def lifecycle_state(
    application: Mapping[str, object] | None,
    review: Mapping[str, object] | None,
    *,
    has_current_fit: bool,
) -> str:
    """Derive the visible state from user-owned status and the current Fit."""

    application_status = str((application or {}).get("status") or "")
    if application_status in APPLICATION_STATES:
        return application_status
    review_status = str((review or {}).get("status") or "")
    if review_status in {"ignored", "archived"}:
        return review_status
    return "rated" if has_current_fit else "new"


def can_rate_state(state: str) -> bool:
    return state in {"new", "rated", "applied", "interview", "offer"}


def can_generate_cv_state(state: str) -> bool:
    return state in {"new", "rated", "applied", "interview", "offer"}


def can_apply_state(state: str) -> bool:
    return state in {"new", "rated"}


def can_archive_state(state: str) -> bool:
    return state in {"new", "rated", "applied", "interview", "offer"}


def can_transition(state: str, target: str) -> bool:
    return target in ALLOWED_TRANSITIONS.get(state, frozenset())


def workflow_timestamp_column(status: str) -> str | None:
    return {
        "applied": "applied_at",
        "interview": "interview_at",
        "offer": "offer_at",
        "hired": "hired_at",
        "rejected": "rejected_at",
        "withdrawn": "withdrawn_at",
    }.get(status)


def _parse_timestamp(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def stage_before_rejection(application: Mapping[str, object]) -> str | None:
    """The latest active stage the application reached, from its stage dates.

    Each stage records its date when entered, so the most recent of them is
    where the application was when it was rejected. On equal dates the later
    stage wins.
    """
    reached = [
        (when, rank, stage)
        for rank, (stage, column) in enumerate(_UNDO_STAGES)
        if (when := _parse_timestamp(application.get(column))) is not None
    ]
    return max(reached)[2] if reached else None


def due_for_auto_rejection(application: Mapping[str, object], now: datetime) -> bool:
    """Still "applied" AUTO_REJECT_AFTER_DAYS after applying, with no later status change.

    The last status change counts too, so an undone auto-rejection (which
    sets it to the undo time) gets a fresh waiting period.
    """
    if application.get("status") != "applied":
        return False
    applied = _parse_timestamp(application.get("applied_at"))
    if applied is None:
        return False
    last_change = _parse_timestamp(application.get("status_changed_at")) or applied
    cutoff = now - timedelta(days=AUTO_REJECT_AFTER_DAYS)
    return applied <= cutoff and last_change <= cutoff
