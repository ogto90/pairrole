"""Turn backend exceptions into messages fit to show users."""

from __future__ import annotations

import logging

from matching.candidate_profile_persistence import PersistenceError


def user_facing_error(exc: BaseException) -> str:
    """Hide raw Supabase request details (paths, HTTP bodies); log them instead."""
    message = str(exc).strip()
    if isinstance(exc, PersistenceError) and "active base CV" in message and message.endswith("found 0."):
        return "No CV has been uploaded yet. Upload your CV on the Profile page first."
    if isinstance(exc, PersistenceError) and message.startswith("Supabase "):
        logging.getLogger(__name__).warning("Database request failed: %s", message)
        return "A database request failed. Please try again; the details were written to the app log."
    return message or "An unexpected error occurred."
