"""Role-level work-model evidence, separate from geography and general benefits."""

from __future__ import annotations

import re
from typing import Literal

WorkModel = Literal["remote", "hybrid", "onsite", "unknown"]

# Keep these three patterns and _REMOTE_MENTION in sync with tools/work_model.ts.
_HYBRID = re.compile(
    r"\b(?:hybrid (?:role|position|job|working model)|hybrid (?:in|based in) [A-Z][^.!?\n]{0,60}|(?:role|position|job|work(?:ing)? model|workplace type)\s*(?::|is|—|-)\s*hybrid|\d+\s+days?\s+in(?: the)? office[^.!?\n]{0,80}\d+\s+days?\s+remote"
    # Office-attendance statements: "2 days a week in office", "in the office
    # minimum twice per week", "60% of your week ... office", "based 3 days per
    # week at our support centre".
    r"|\d+(?:[-/]\d+)?\s*(?:days?|x)\s*(?:a|per|each|every)\s*week\s*(?:in|at)\s*(?:the\s+|our\s+)?(?:office|support cent(?:re|er)|site|hub)"
    r"|(?:in|at)\s+(?:the|our)\s+office\s+(?:at least\s+|minimum\s+)?(?:\d+|one|two|three|four|once|twice)\b"
    r"|in[- ]office\s+(?:expectation|minimum\s+(?:\d+|one|two|three|four|once|twice))"
    r"|(?:at least|minimum)\s+(?:\d+|one|two|three|four)\s+days?\s+(?:a|per)\s+week"
    r"|\d+\s*%\s+of\s+(?:your|the)\s+(?:working\s+)?week"
    r"|(?:spend|expected to spend)\s+\d+\s*%[^.!?\n]{0,60}(?:office|locations?|sites?)"
    r"|based\s+\d+\s+days?\s+(?:a|per)\s+week\s+(?:in|at)"
    r"|hybrid (?:working|work(?:ing)? (?:policy|model|environment|pattern|arrangement)|opportunity|workplace|office environment|form of work)"
    r"|(?:we|you)\s+(?:work|will work)\s+in\s+a\s+hybrid\s+way|(?:embracing|operates? an?) hybrid"
    r"|hybrides arbeitsmodell|anteilig im home ?office|modalit[aà] di lavoro:?\s*ibrid\w*"
    r"|sede di lavoro:[^.!?\n]{0,40}smart ?working|t[ée]l[ée]travail\w*\s+\d+(?:/\d+)?\s+jours"
    r"|\d+\s+jours?\s+de\s+pr[ée]sence|(?:de fa[çc]on|en mode|travail|mod[eè]le) hybride"
    r"|(?:trabajo|modelo|regime|modalidad) h[ií]brid[oa])\b", re.I,
)
_ONSITE = re.compile(
    r"\b(?:on[- ]?site (?:role|position|job|in\b)|office[- ]based (?:role|position|job)|(?:role|position|job|work(?:ing)? model|workplace type)\s*(?::|is|—|-)\s*(?:on[- ]?site|in[- ]?office)|must work from (?:our|the) [^.!?\n]{0,60}office"
    r"|(?:you will|you'll) be based in our [^.!?\n]{0,40}office"
    r"|remote (?:work )?is not (?:available|possible|an option)|no remote (?:work|option)|not a remote (?:role|position|job))\b", re.I,
)
_REMOTE = re.compile(
    r"\b(?:(?:fully|100%|completely|entirely) remote\b|remote[- ]first (?:role|position|job)\b|remote (?:role|position|job)\b|(?:role|position|job|work(?:ing)? model|workplace type|location)\s*(?::|is|—|-)\s*(?:fully )?remote\b|remote (?:within|across|throughout|in|from)\b|work remotely from\b|(?:role|position|job) can be performed remotely from\b|work from anywhere\b"
    r"|all (?:of )?our (?:roles|positions|jobs) are remote\b|(?:predominantly|primarily|mostly) remote\b"
    r"|location type\s*:\s*remote\b|100\s*%\s*(?:remoto|home ?office)\b)", re.I,
)
# Any mention of remote work, however vague ("home office", "Remote work
# allowance", "Homeoffice"). Security vocabulary ("remote code execution",
# "remote access") and hiring logistics ("remote interview") do not count.
_REMOTE_MENTION = re.compile(
    r"\b(?:remote(?:ly)?(?![- /]?(?:code|access|execution|desktop|management|monitoring|operat\w*|controll?ed"
    r"|exploit\w*|attacks?|connect\w*|sessions?|shell|login|wipe|devices?|endpoints?|administration|servers?"
    r"|interviews?|onboarding|hiring|recruit\w*)\b)"
    r"|work(?:ing)? from home|home[- ]?office|tele-?work\w*|telecommut\w*|t[ée]l[ée]travail\w*|teletrabajo"
    r"|remoto|smart ?working|mobile[ns]? arbeiten|distributed (?:team|company)|work(?:ing)? from anywhere"
    r"|anywhere in (?:the world|europe|the eu)|(?:hire|hiring|based) anywhere)\b", re.I,
)


def _source_model(value: str) -> WorkModel:
    text = value.strip()
    if re.fullmatch(r"(?:hybrid|hybrid work(?:ing)?|hybrid[ ,/-].+)", text, re.I):
        return "hybrid"
    if re.fullmatch(r"(?:on[- ]?site|in[- ]?office|office[- ]based)(?:[ ,/-].*)?", text, re.I):
        return "onsite"
    if re.fullmatch(r"(?:remote|fully remote|full remote|100% remote)(?:[ ,/-].*)?", text, re.I):
        return "remote"
    if re.search(r"(?:\s[-—]\s|\s/\s)(?:fully |full |100% )?remote$", text, re.I):
        return "remote"
    return "unknown"


def mentions_remote_work(*, title: str = "", location: str = "", remote_scope: str = "", description: str = "") -> bool:
    """True when any listing field mentions remote work, even vaguely."""
    text = re.sub(r"<[^<>]*>", " ", f"{title}\n{location}\n{remote_scope}\n{description}")
    if _REMOTE_MENTION.search(text):
        return True
    # "Anywhere in France" in a location field still says where remote work is allowed.
    return bool(re.search(r"\banywhere\b", f"{location} {remote_scope}", re.I))


def classify_work_model(
    *, title: str = "", location: str = "", remote_scope: str = "", description: str = "",
    structured_work_model: str = "",
) -> WorkModel:
    structured = _source_model(structured_work_model)
    if structured != "unknown":
        return structured
    text = re.sub(r"<[^<>]*>", " ", f"{title}\n{description}")
    text = re.sub(r"\bThis (?:is )?a (?:Full|Fully|100%)? ?Remote job,? the offer is available from:", "", text, flags=re.I)
    patterns: tuple[tuple[WorkModel, re.Pattern[str]], ...] = (
        ("hybrid", _HYBRID), ("onsite", _ONSITE), ("remote", _REMOTE),
    )
    exact: set[WorkModel] = {model for model, pattern in patterns if pattern.search(text)}
    if re.search(r"\bhybrid\b", title, re.I):
        exact.add("hybrid")
    if re.search(r"\b(?:on[- ]?site|in[- ]?office)\b", title, re.I):
        exact.add("onsite")
    if re.search(r"\bremote\b", title, re.I):
        exact.add("remote")
    if len(exact) > 1:
        return "unknown"
    if exact:
        return next(iter(exact))
    scope = _source_model(remote_scope)
    return scope if scope != "unknown" else _source_model(location)
