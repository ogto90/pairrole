"""Workaround for a Streamlit race that blanks the page after a full rerun."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import streamlit as st


def run_isolated(fragment: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Call an auto-rerunning (``run_every``) fragment inside its own container.

    When an auto fragment run starts right after a full app rerun, Streamlit
    (seen in 1.67) drops that fragment's not-yet-sent container from the full
    run. The browser then removes the old container, the following siblings
    shift up one index, and the fragment run writes into the sibling now at its
    old index: if that is the page body, the browser clears it and the page
    goes blank (seen after archiving a few listings).

    The wrapper is created by the full run itself, so losing the fragment's
    container only empties this wrapper and no sibling changes index.
    """
    with st.container():
        return fragment(*args, **kwargs)
