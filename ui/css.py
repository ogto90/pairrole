"""Load page stylesheets from ui/styles/ into a Streamlit page."""

from __future__ import annotations

from functools import cache
from pathlib import Path

import streamlit as st

STYLES_DIR = Path(__file__).resolve().parent / "styles"


@cache
def _stylesheet(name: str) -> str:
    return (STYLES_DIR / name).read_text(encoding="utf-8")


def inject_css(name: str) -> None:
    """Add ui/styles/<name> to the page."""
    st.markdown(f"<style>\n{_stylesheet(name)}</style>", unsafe_allow_html=True)
