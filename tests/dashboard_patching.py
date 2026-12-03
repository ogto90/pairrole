"""Patch a name across the Jobs dashboard modules.

The dashboard is split over several modules that import names from each
other, so a fake must replace every binding to reach all callers.
"""

from __future__ import annotations

from typing import Any

import ui.dashboard
import ui.dashboard_bulk
import ui.dashboard_cards
import ui.dashboard_common
import ui.dashboard_context
import ui.dashboard_cv
import ui.dashboard_lifecycle
import ui.dashboard_styles
import ui.dashboard_verification
import ui.gap_analytics

DASHBOARD_MODULES = (
    ui.dashboard,
    ui.dashboard_bulk,
    ui.dashboard_cards,
    ui.dashboard_common,
    ui.dashboard_context,
    ui.dashboard_cv,
    ui.dashboard_lifecycle,
    ui.dashboard_styles,
    ui.dashboard_verification,
    ui.gap_analytics,
)


def patch_dashboard(monkeypatch: Any, name: str, value: Any) -> None:
    """Set `name` to `value` in every dashboard module that binds it."""
    patched = False
    for module in DASHBOARD_MODULES:
        if hasattr(module, name):
            monkeypatch.setattr(module, name, value)
            patched = True
    if not patched:
        raise AttributeError(f"no dashboard module defines {name!r}")
