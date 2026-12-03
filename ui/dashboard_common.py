"""Constants and small session helpers shared by the Jobs dashboard modules."""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from typing import Any

import streamlit as st

MATCHER_VERSION = "holistic_fit_v1"
MAX_PENDING_RETRY_BATCH = 25
RATE_BATCH_SIZE = 5


def _select_section_jobs(job_ids: list[int], state_key: str) -> None:
    selected = bool(st.session_state.get(state_key))
    for job_id in job_ids:
        st.session_state[f"archive-select-{job_id}"] = selected


def _sync_section_selection(job_ids: list[int], state_key: str) -> None:
    st.session_state[state_key] = all(
        bool(st.session_state.get(f"archive-select-{job_id}", False)) for job_id in job_ids
    )


def _reload_app() -> None:
    """Re-run the whole app after a change that moves listings between views.

    The paged dashboard is fetched outside the dashboard fragments, so a
    fragment-only rerun would redraw the stale page; a full run re-reads it.
    """
    st.rerun(scope="app")


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _display_date(value: str | None) -> str:
    return value[:10] if value else "Not available"


def _cache_plain_data(value: Any) -> Any:
    """Keep Streamlit cache payloads independent of hot-reloaded Python classes."""
    if is_dataclass(value):
        return _cache_plain_data(asdict(value))
    if isinstance(value, dict):
        return {key: _cache_plain_data(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_cache_plain_data(item) for item in value]
    if hasattr(value, "__dict__"):
        return _cache_plain_data(vars(value))
    return value
