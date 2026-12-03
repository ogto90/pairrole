"""Whether a job description is written in English, for a note on job cards.

Deliberately separate from the eligibility rules in job_eligibility: those also
react to languages a posting *mentions* ("fluent German required"), while this
only looks at the words the description is written in.

It counts common English words. In English descriptions they are at least 9%
of all words; in descriptions in other languages, at most about 3%. Short
texts and anything between the two thresholds are "unknown", so a note is only
shown when the description is clearly not English.
"""

from __future__ import annotations

import html
import re

ENGLISH = "english"
NON_ENGLISH = "non_english"
UNKNOWN = "unknown"
NOTE = "Job description not in English"

MIN_WORDS = 30
NON_ENGLISH_BELOW = 0.05
ENGLISH_FROM = 0.08

ENGLISH_MARKERS = frozenset(
    "the and with your our you will have this for are we that experience team work role skills "
    "responsibilities required candidate position".split()
)

_TAGS = re.compile(r"<[^<>]*>")
_WORDS = re.compile(r"[^\W\d_]+", re.UNICODE)


def description_language(text: str | None) -> str:
    """Return "english", "non_english" or "unknown"."""
    plain = html.unescape(_TAGS.sub(" ", text or "")).casefold()
    words = _WORDS.findall(plain)
    if len(words) < MIN_WORDS:
        return UNKNOWN
    share = sum(word in ENGLISH_MARKERS for word in words) / len(words)
    if share < NON_ENGLISH_BELOW:
        return NON_ENGLISH
    if share >= ENGLISH_FROM:
        return ENGLISH
    return UNKNOWN
