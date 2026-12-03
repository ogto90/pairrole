"""Styles for the Jobs and Applications pages."""

from __future__ import annotations

from ui.css import inject_css


def _post_it_styles() -> None:
    inject_css("dashboard.css")
