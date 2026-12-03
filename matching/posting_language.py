"""Which language a job description is written in, for display on job cards.

Deliberately separate from the eligibility rules in job_eligibility: those also
react to languages a posting *mentions* ("fluent German required"), while this
only looks at the words the description is written in. It is conservative:
short or mixed texts are "unknown", and only clear cases are reported.
"""

from __future__ import annotations

import html
import re

ENGLISH = "english"
UNKNOWN = "unknown"
OTHER = "non_english"  # not English, but not one of the languages below

MIN_WORDS = 30
MIN_MARKERS = 8

ENGLISH_MARKERS = frozenset(
    "the and with your our you will have this for are we that experience team work role skills "
    "responsibilities required candidate position".split()
)

# Common words that occur in one of these languages and not in the others or in
# English, so a description's count for its own language stands out.
LANGUAGE_MARKERS: dict[str, frozenset[str]] = {
    "german": frozenset(
        "und die wir sie der das mit für ist sind werden eine einen auf im von zu dem auch nicht "
        "erfahrung kenntnisse bewerbung ihre unser unsere sowie".split()
    ),
    "french": frozenset(
        "les des une dans avec pour nous vous votre notre sont est expérience équipe poste travail "
        "aux sur".split()
    ),
    "spanish": frozenset(
        "el los las y con nuestro nuestra nuestros experiencia equipo trabajo requisitos del "
        "buscamos conocimientos".split()
    ),
    # Spanish and Portuguese share "para", "como" and "por", so neither list has them;
    # "com", "na" and "em" are left out because they also turn up in English text.
    "portuguese": frozenset(
        "não você uma nossos nossa são também experiência conhecimento ao dos seu sua vaga atuar "
        "pessoas trabalho".split()
    ),
    "danish": frozenset(
        "og af er ikke skal vores erfaring arbejde stillingen hos kan gerne dig har vil også".split()
    ),
    "swedish": frozenset(
        "och är av inte ska våra erfarenhet arbete tjänsten hos också söker vill".split()
    ),
    "dutch": frozenset(
        "het een van zijn wij jouw onze niet ervaring werken functie bij ook naar".split()
    ),
    "italian": frozenset(
        "il della gli sono nostro esperienza lavoro che degli nella alla siamo".split()
    ),
}

_TAGS = re.compile(r"<[^<>]*>")
_WORDS = re.compile(r"[^\W\d_]+", re.UNICODE)


def description_language(text: str | None) -> str:
    """Return "english", a language name such as "german", "non_english" or "unknown"."""
    plain = html.unescape(_TAGS.sub(" ", text or "")).casefold()
    words = _WORDS.findall(plain)
    if len(words) < MIN_WORDS:
        return UNKNOWN
    non_latin = sum(1 for word in words if not word.isascii() and not _latin_word(word))
    if non_latin > len(words) / 2:
        return OTHER
    english = sum(word in ENGLISH_MARKERS for word in words)
    counts = {language: sum(word in markers for word in words) for language, markers in LANGUAGE_MARKERS.items()}
    language, best = max(counts.items(), key=lambda item: item[1])
    if best >= MIN_MARKERS and best > english * 2:
        return language
    if english >= MIN_MARKERS and english > best * 2:
        return ENGLISH
    return UNKNOWN


def is_non_english(language: str) -> bool:
    return language not in {ENGLISH, UNKNOWN, ""}


def language_label(language: str) -> str:
    """Card text for a non-English description."""
    if language == OTHER:
        return "Job description is not in English"
    return f"Job description in {language.capitalize()}, not English"


def _latin_word(word: str) -> bool:
    # Accented Latin letters (é, ø, ß, å, ...) sit below U+0250.
    return all(ord(char) < 0x250 for char in word)
