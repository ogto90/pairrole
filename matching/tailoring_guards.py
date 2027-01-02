"""Deterministic guards G1–G10 for a tailoring plan and its rendered result.

Every guard collects all violations. Messages are short and never echo
job-description text: a token is named only when it is the candidate's own
evidence or a fixed word from these lists.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from pydantic import BaseModel, ConfigDict

from .cv_template import (
    CVTemplate,
    CVTemplateError,
    latex_plain_text,
    locked_skeleton,
    parse_cv_template,
    section_plain_texts,
)
from .holistic_matcher import CandidateProjection
from .tailoring_guardrails import TailoringGuardrails, bank_container, kept_bullets
from .tailoring_plan import ContainerOrder, TailoringPlan

EVIDENCE_MARKER = re.compile(
    r"\b(?:skills[- ]level(?:\s+knowledge)?|evidence\s+level|fundamentals[- ]level|"
    r"historical[- ]only|non[- ]professional\s+evidence|professional\s+evidence)\b",
    re.IGNORECASE,
)

MAX_NEW_TEXT = 700
MAX_REASON = 400
MAX_READING = 2000
MAX_LIST = 120
HEADLINE_MAX = 90


class Violation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    rule: str
    unit_id: str | None
    message: str


@dataclass(frozen=True)
class GuardContext:
    template: CVTemplate
    guardrails: TailoringGuardrails
    job_description: str
    profile_terms: tuple[str, ...] = ()
    bank: dict[str, str] = field(default_factory=dict)  # bank id -> container id

    @classmethod
    def build(
        cls, template: CVTemplate, guardrails: TailoringGuardrails, *,
        job_description: str, projection: CandidateProjection | None = None,
    ) -> GuardContext:
        return cls(
            template, guardrails, job_description,
            tuple(_profile_terms(projection)) if projection else (),
            bank_container(guardrails, template),
        )

    def evidence_text(self, evidence_id: str) -> str | None:
        unit = self.template.unit(evidence_id)
        if unit is not None:
            return unit.text
        for item in self.guardrails.bank:
            if item.id == evidence_id:
                return item.text
        for fact in self.guardrails.fact:
            if fact.id == evidence_id:
                return fact.text
        return None

    def corpus(self) -> str:
        parts = [unit.text for unit in self.template.units]
        parts += [item.text for item in self.guardrails.bank]
        parts += [item.text for item in self.guardrails.fact]
        parts += list(self.profile_terms)
        return "\n".join(parts)


def _profile_terms(projection: CandidateProjection) -> Iterable[str]:
    for capability in projection.capabilities:
        yield capability.public_display_name
    for group in (projection.tools_platforms, projection.certifications, projection.languages):
        for item in group:
            for key in ("name", "normalized_name", "public_display_name"):
                value = item.get(key)
                if isinstance(value, str):
                    yield value


# ---------------------------------------------------------------------------
# New text collected from a plan


@dataclass(frozen=True)
class NewText:
    unit_id: str
    text: str
    evidence: tuple[str, ...]  # texts of cited evidence plus the unit's own base text
    kind: str  # "bullet", "summary", "headline", "bank"
    section: str
    original: str
    longest_evidence: int
    approved: bool = False  # owner-approved verbatim text (bank, alternatives)


def _new_texts(plan: TailoringPlan, ctx: GuardContext) -> list[NewText]:
    texts: list[NewText] = []
    for edit in plan.edits:
        unit = ctx.template.unit(edit.unit_id)
        if edit.action != "rewrite" or unit is None or not edit.new_text:
            continue
        cited = [ctx.evidence_text(item) for item in edit.evidence_ids]
        evidence = tuple(text for text in cited if text) + (unit.text,)
        texts.append(NewText(
            unit.id, edit.new_text, evidence, unit.kind, unit.section, unit.text,
            max(len(text) for text in evidence),
        ))
    sections = {container.id: container.section for container in ctx.template.containers}
    bank_text = {item.id: item.text for item in ctx.guardrails.bank}
    for insertion in plan.insertions:
        original = bank_text.get(insertion.bank_id)
        if original is None:
            continue
        section = sections.get(ctx.bank.get(insertion.bank_id, ""), "")
        if insertion.new_text:
            cited = [ctx.evidence_text(item) for item in insertion.evidence_ids]
            evidence = tuple(text for text in cited if text) + (original,)
            texts.append(NewText(
                insertion.bank_id, insertion.new_text, evidence, "bank", section, original,
                max(len(text) for text in evidence),
            ))
        else:
            texts.append(NewText(insertion.bank_id, original, (original,), "bank", section, original, len(original), True))
    return texts


# ---------------------------------------------------------------------------
# G1 plan integrity


def check_integrity(plan: TailoringPlan, ctx: GuardContext) -> list[Violation]:
    violations: list[Violation] = []
    template, guardrails = ctx.template, ctx.guardrails

    def add(unit_id: str | None, message: str) -> None:
        violations.append(Violation(rule="G1", unit_id=unit_id, message=message))

    known_evidence = {unit.id for unit in template.units} | {item.id for item in guardrails.bank} | {item.id for item in guardrails.fact}
    alt_headlines = {item.id for item in guardrails.alt_headline}
    alt_summaries = {item.id for item in guardrails.alt_summary}
    editable_lines = set(guardrails.editable_headline_lines)
    kept = kept_bullets(guardrails, template)

    if plan.alt_headline_id is not None and plan.alt_headline_id not in alt_headlines:
        add(None, "alt_headline_id is not an approved alternative headline")
    if plan.alt_summary_id is not None and plan.alt_summary_id not in alt_summaries:
        add(None, "alt_summary_id is not an approved alternative summary")

    removed: set[str] = set()
    seen: set[str] = set()
    for edit in plan.edits:
        unit = template.unit(edit.unit_id)
        if unit is None:
            add(edit.unit_id, "edit names a unit that does not exist")
            continue
        if edit.unit_id in seen:
            add(edit.unit_id, "unit is edited more than once")
        seen.add(edit.unit_id)
        if unit.kind == "headline":
            line = int(unit.id.split(".")[1])
            if line not in editable_lines:
                add(unit.id, "headline line is locked")
            if plan.alt_headline_id is not None:
                add(unit.id, "headline line is edited while an alternative headline is chosen")
            if edit.action == "remove":
                add(unit.id, "headline lines cannot be removed")
        elif unit.kind == "summary":
            if plan.alt_summary_id is not None:
                add(unit.id, "summary is both replaced by an alternative and edited")
            elif guardrails.alt_summary:
                # Approved summaries replace free rewriting: free summaries were
                # where unsupported claims crept in.
                add(unit.id, "the summary is not rewritten when approved summaries exist; set alt_summary_id or keep the base summary")
            if edit.action == "remove":
                add(unit.id, "the summary cannot be removed")
        elif unit.kind == "skill_row":
            add(unit.id, "skill rows change only through skill_rows and trim_order")
        elif unit.locked or unit.kind != "bullet":
            add(unit.id, "locked unit cannot be edited")
        if edit.action == "rewrite":
            if not edit.new_text or not edit.new_text.strip():
                add(unit.id, "rewrite has no new_text")
            if not edit.evidence_ids:
                add(unit.id, "rewrite cites no evidence_ids")
        elif edit.new_text:
            add(unit.id, "remove must not carry new_text")
        else:
            if unit.id in kept:
                add(unit.id, "bullet is marked keep and cannot be removed")
            removed.add(unit.id)
        for evidence_id in edit.evidence_ids:
            if evidence_id not in known_evidence:
                add(unit.id, f"cites unknown evidence id {evidence_id[:40]}")

    inserted: dict[str, list[str]] = {}
    for insertion in plan.insertions:
        bank_container_id = ctx.bank.get(insertion.bank_id)
        if insertion.bank_id not in {item.id for item in guardrails.bank}:
            add(insertion.bank_id[:40], "insertion names an unknown bank item")
            continue
        if any(insertion.bank_id in ids for ids in inserted.values()):
            add(insertion.bank_id, "bank item is inserted more than once")
            continue
        if insertion.container_id != bank_container_id:
            add(insertion.bank_id, "bank item inserted into the wrong container")
            continue
        if insertion.bank_id not in insertion.evidence_ids:
            add(insertion.bank_id, "insertion must cite its bank id")
        if insertion.new_text is not None and not insertion.new_text.strip():
            add(insertion.bank_id, "insertion new_text is empty")
        for evidence_id in insertion.evidence_ids:
            if evidence_id not in known_evidence:
                add(insertion.bank_id, f"cites unknown evidence id {evidence_id[:40]}")
        inserted.setdefault(insertion.container_id, []).append(insertion.bank_id)

    containers = {container.id: container for container in template.containers}
    ordered: set[str] = set()
    for order in plan.orders:
        if order.container_id in ordered:
            add(order.container_id[:60], "container is ordered more than once")
            continue
        ordered.add(order.container_id)
        if order.container_id == "skills":
            expected = [row.id for row in template.skills.rows] if template.skills else []
        elif order.container_id in containers:
            expected = [b.id for b in containers[order.container_id].bullets if b.id not in removed]
            expected += inserted.get(order.container_id, [])
        else:
            add(order.container_id[:60], "order names an unknown container")
            continue
        if len(order.unit_ids) != len(set(order.unit_ids)) or sorted(order.unit_ids) != sorted(expected):
            add(order.container_id, "order is not a complete permutation of the container's remaining units")

    for container in template.containers:
        remaining = [b.id for b in container.bullets if b.id not in removed] + inserted.get(container.id, [])
        if not remaining:
            add(container.id, "plan leaves a role or project with no bullets")

    rows = {row.id: row for row in template.skills.rows} if template.skills else {}
    changed_rows: set[str] = set()
    for change in plan.skill_rows:
        row = rows.get(change.row_id)
        if row is None:
            add(change.row_id[:40], "skill row does not exist")
            continue
        if change.row_id in changed_rows:
            add(change.row_id, "skill row changed more than once")
        changed_rows.add(change.row_id)
        if sorted(change.entries) != sorted(row.entries) or len(set(change.entries)) != len(change.entries):
            add(change.row_id, "skill row entries must be exactly the row's existing entries, reordered")

    # drop_invalid_trim_order() cleans trim_order before the guards run, so
    # these checks are a backstop for plans that skip that step.
    trimmable = {b.id for c in template.containers for b in c.bullets}
    trimmable |= {item for ids in inserted.values() for item in ids}
    trimmable |= set(template.skill_entry_ids())
    if len(plan.trim_order) != len(set(plan.trim_order)):
        add(None, "trim_order repeats an id")
    for unit_id in plan.trim_order:
        if unit_id not in trimmable:
            add(unit_id[:60], "trim_order may name only bullets, inserted bank bullets or skill entries")

    coverage_ids = known_evidence | set(template.skill_entry_ids())
    for entry in plan.coverage:
        for unit_id in entry.unit_ids:
            if unit_id not in coverage_ids:
                add(unit_id[:60], "coverage points to an unknown id")
    return violations


def repair_orders(plan: TailoringPlan, ctx: GuardContext) -> tuple[TailoringPlan, list[str]]:
    """Make each order a complete permutation of its container's remaining units.

    An order only arranges units that exist, so repairing it changes no text:
    keep the model's sequence for units that belong, drop ids that do not
    (removed, unknown or repeated) and append forgotten units in base order.
    Orders for unknown or repeated containers are left for G1 to reject.
    Returns the plan and the ids of the containers that were repaired.
    """
    template = ctx.template
    removed = {edit.unit_id for edit in plan.edits if edit.action == "remove"}
    inserted: dict[str, list[str]] = {}
    for insertion in plan.insertions:
        if insertion.bank_id not in inserted.get(insertion.container_id, []):
            inserted.setdefault(insertion.container_id, []).append(insertion.bank_id)
    containers = {container.id: container for container in template.containers}
    orders: list[ContainerOrder] = []
    repaired: list[str] = []
    seen: set[str] = set()
    for order in plan.orders:
        if order.container_id == "skills" and template.skills:
            expected = [row.id for row in template.skills.rows]
        elif order.container_id in containers and order.container_id not in seen:
            expected = [b.id for b in containers[order.container_id].bullets if b.id not in removed]
            expected += inserted.get(order.container_id, [])
        else:
            orders.append(order)
            seen.add(order.container_id)
            continue
        seen.add(order.container_id)
        allowed = set(expected)
        kept = [unit_id for unit_id in dict.fromkeys(order.unit_ids) if unit_id in allowed]
        fixed = kept + [unit_id for unit_id in expected if unit_id not in kept]
        if fixed != order.unit_ids:
            repaired.append(order.container_id[:60])
            order = order.model_copy(update={"unit_ids": fixed})
        orders.append(order)
    if not repaired:
        return plan, []
    return plan.model_copy(update={"orders": orders}), repaired


def drop_invalid_trim_order(plan: TailoringPlan, ctx: GuardContext) -> tuple[TailoringPlan, list[str]]:
    """Remove trim_order ids it may not name, and repeats, instead of rejecting the plan.

    trim_order only ranks removal candidates, so ignoring a bad entry changes
    no CV text. Models often name a whole skill row there; rejecting the plan
    for that cost a second model call.
    """
    allowed = {bullet.id for container in ctx.template.containers for bullet in container.bullets}
    allowed |= {insertion.bank_id for insertion in plan.insertions}
    allowed |= set(ctx.template.skill_entry_ids())
    kept: list[str] = []
    dropped: list[str] = []
    for unit_id in plan.trim_order:
        if unit_id in allowed and unit_id not in kept:
            kept.append(unit_id)
        else:
            dropped.append(unit_id[:60])
    if not dropped:
        return plan, []
    return plan.model_copy(update={"trim_order": kept}), dropped


# ---------------------------------------------------------------------------
# G3 numbers


_NUMBER_WORDS = {
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7",
    "eight": "8", "nine": "9", "ten": "10", "eleven": "11", "twelve": "12", "thirteen": "13",
    "fourteen": "14", "fifteen": "15", "sixteen": "16", "seventeen": "17", "eighteen": "18",
    "nineteen": "19", "twenty": "20", "thirty": "30", "forty": "40", "fifty": "50", "sixty": "60",
    "seventy": "70", "eighty": "80", "ninety": "90", "hundred": "100", "thousand": "1000",
    "dozen": "12", "half": "0.5",
}
_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)"
_NUMBER_TOKEN = re.compile(
    rf"(?<![\w.]){_NUMBER}(?:\s*[–—-]\s*{_NUMBER})?(?:\+|%)?(?![\w])"
)
_NUMBER_WORD = re.compile(r"\b(" + "|".join(_NUMBER_WORDS) + r")\b", re.IGNORECASE)


def number_tokens(text: str) -> set[str]:
    tokens = set()
    for match in _NUMBER_TOKEN.finditer(text):
        value = re.sub(r"\s*[–—-]\s*", "-", match.group(0)).replace(",", "")
        tokens.add(value)
    for match in _NUMBER_WORD.finditer(text):
        tokens.add(_NUMBER_WORDS[match.group(1).casefold()])
    return tokens


def check_numbers(texts: list[NewText]) -> list[Violation]:
    violations = []
    for item in texts:
        if item.approved:
            continue
        evidence = set().union(*(number_tokens(text) for text in item.evidence))
        if number_tokens(item.text) - evidence:
            violations.append(Violation(rule="G3", unit_id=item.unit_id, message="new text contains a number that its cited evidence does not state"))
    return violations


# ---------------------------------------------------------------------------
# G4 terms


TERM_STOPLIST = frozenset({
    "a", "an", "and", "or", "of", "the", "for", "with", "in", "to", "on", "at", "by", "as",
    "from", "into", "via", "per", "vs", "e.g", "i.e", "etc", "i", "&",
})
_STRIP = "()[]{},;:\"'“”‘’!?*|"


def term_tokens(text: str, proper_nouns: frozenset[str] = frozenset()) -> list[str]:
    """Term-like tokens. A capitalized word that starts a sentence counts only
    when it is a known proper noun (capitalized mid-sentence in the job or the
    evidence), so tools cannot slip in as the first word of a bullet."""

    terms: list[str] = []
    sentence_start = True
    for raw in text.split():
        if raw == "|":
            sentence_start = True
            continue
        token = raw.strip(_STRIP).rstrip(".")
        token = re.sub(r"['’]s$", "", token)
        ends_sentence = raw.rstrip("\"')”’").endswith((".", "!", "?", ":"))
        if token and (_is_term(token, sentence_start) or (sentence_start and token in proper_nouns)):
            terms.append(token)
        sentence_start = ends_sentence
    return terms


def _is_term(token: str, sentence_start: bool) -> bool:
    if token.casefold() in TERM_STOPLIST or not re.search(r"[A-Za-z]", token):
        return False
    if len(re.findall(r"[A-Z]", token)) >= 2 and re.fullmatch(r"[A-Z0-9&]+s?", token):
        return True
    if re.search(r"[a-z][A-Z]", token):
        return True
    if re.search(r"\d", token):
        return True
    if re.search(r"\w[./]\w", token):
        return True
    if "-" in token and re.search(r"(?<!^)[A-Z]|\d", token):
        return True
    return token[0].isupper() and not sentence_start


def contains_term(text: str, term: str) -> bool:
    parts = [part for part in term.split("/") if part]
    if len(parts) > 1 and all(re.search(r"[A-Za-z]", part) for part in parts):
        # "SAST/SCA" names SAST and SCA; it is supported when every part is.
        if all(contains_term(text, part) for part in parts):
            return True
    candidates = [term]
    if term.endswith("s") and len(term) > 2:
        candidates.append(term[:-1])
    for candidate in candidates:
        if re.search(rf"(?<![A-Za-z0-9]){re.escape(candidate)}(?![A-Za-z0-9])", text, re.IGNORECASE):
            return True
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(term)}s(?![A-Za-z0-9])", text, re.IGNORECASE) is not None


def proper_nouns(*texts: str) -> frozenset[str]:
    """Capitalized words that appear mid-sentence in any of the texts."""

    found: set[str] = set()
    for text in texts:
        sentence_start = True
        for raw in text.split():
            token = re.sub(r"['’]s$", "", raw.strip(_STRIP).rstrip("."))
            if token and token[0].isupper() and not sentence_start and token.casefold() not in TERM_STOPLIST:
                found.add(token)
            sentence_start = raw == "|" or raw.rstrip("\"')”’").endswith((".", "!", "?", ":"))
    return frozenset(found)


def check_terms(texts: list[NewText], ctx: GuardContext) -> list[Violation]:
    violations: list[Violation] = []
    corpus = ctx.corpus()
    known = proper_nouns(ctx.job_description, corpus)
    for item in texts:
        if item.approved:
            continue
        evidence = "\n".join(item.evidence)
        for term in dict.fromkeys(term_tokens(item.text, known)):
            if contains_term(evidence, term):
                continue
            if contains_term(corpus, term):
                message = f"uses {term[:40]}, which its cited evidence does not state"
            elif contains_term(ctx.job_description, term):
                message = "uses a job-description term that the candidate's evidence does not contain"
            else:
                message = "uses a term that appears nowhere in the candidate's evidence"
            violations.append(Violation(rule="G4", unit_id=item.unit_id, message=message))
    return violations


# ---------------------------------------------------------------------------
# G5 claim strength


CLAIM_VERBS: dict[str, frozenset[str]] = {
    "lead": frozenset({"lead", "led", "leads", "leading"}),
    "own": frozenset({"own", "owned", "owns", "owning"}),
    "manage": frozenset({"manage", "managed", "manages", "managing"}),
    "head": frozenset({"head", "headed", "heads", "heading"}),
    "direct": frozenset({"direct", "directed", "directs", "directing"}),
    "spearhead": frozenset({"spearhead", "spearheaded", "spearheading"}),
    "drive": frozenset({"drove", "drive", "drives", "driving", "driven"}),
    "establish": frozenset({"establish", "established", "establishes", "establishing"}),
    "architect": frozenset({"architect", "architected", "architecting"}),
    "found": frozenset({"founded", "founding"}),
}


def _claim_groups(text: str) -> set[str]:
    words = {word.casefold() for word in re.findall(r"[A-Za-z]+", text)}
    return {group for group, forms in CLAIM_VERBS.items() if words & forms}


def check_claim_strength(texts: list[NewText]) -> list[Violation]:
    violations = []
    for item in texts:
        if item.approved:
            continue
        evidence_groups = set().union(*(_claim_groups(text) for text in item.evidence))
        for group in sorted(_claim_groups(item.text) - evidence_groups):
            violations.append(Violation(rule="G5", unit_id=item.unit_id, message=f"uses an ownership or leadership verb ({group}) that its cited evidence does not use"))
    return violations


# ---------------------------------------------------------------------------
# G6 do-not-claim


def _excepted(section: str, sections: list[str]) -> bool:
    return section.casefold() in {item.casefold() for item in sections}


def check_do_not_claim(texts: list[NewText], ctx: GuardContext) -> list[Violation]:
    violations = []
    for item in texts:
        for claim in ctx.guardrails.do_not_claim:
            if _excepted(item.section, claim.except_sections):
                continue
            if any(re.search(pattern, item.text) for pattern in claim.patterns):
                violations.append(Violation(rule="G6", unit_id=item.unit_id, message=f"states a do-not-claim item ({claim.id})"))
    return violations


# ---------------------------------------------------------------------------
# G7 spelling


_BRITISH = {
    "organis-": r"organis(?:e|ed|es|ing|ation|ations|ational)",
    "prioritis-": r"prioritis(?:e|ed|es|ing|ation)",
    "analyse": r"analys(?:e|ed|ing)",
    "programme": r"programmes?",
    "modell-": r"modell(?:ing|ed|er|ers)",
    "behaviour": r"behaviours?",
    "defence": r"defences?",
    "centre": r"centres?",
    "colour": r"colours?",
    "favour": r"favour(?:s|ed|ing|ite|ites|able)?",
    "catalogue": r"catalogues?",
}
_AMERICAN = {
    "organiz-": r"organiz(?:e|ed|es|ing|ation|ations|ational)",
    "prioritiz-": r"prioritiz(?:e|ed|es|ing|ation)",
    "analyze": r"analyz(?:e|ed|es|ing)",
    "modeling": r"model(?:ing|ed|er|ers)",
    "behavior": r"behaviors?",
    "defense": r"defenses?",
    "center": r"centers?",
    "color": r"colors?",
    "favor": r"favor(?:s|ed|ing|ite|ites|able)?",
    "catalog": r"catalogs?",
}


def check_spelling(texts: list[NewText], ctx: GuardContext) -> list[Violation]:
    variant = ctx.guardrails.spelling
    if variant is None:
        return []
    forbidden = _BRITISH if variant == "en-US" else _AMERICAN
    violations = []
    for item in texts:
        if item.approved:
            continue
        evidence = "\n".join(item.evidence)
        for label, pattern in forbidden.items():
            for match in re.finditer(rf"\b{pattern}\b", item.text, re.IGNORECASE):
                if re.search(rf"\b{re.escape(match.group(0))}\b", evidence, re.IGNORECASE):
                    continue  # a proper name in the evidence, not a spelling choice
                violations.append(Violation(rule="G7", unit_id=item.unit_id, message=f"uses the wrong spelling variant ({label}) for {variant}"))
                break
    return violations


# ---------------------------------------------------------------------------
# G8 length


def check_length(texts: list[NewText]) -> list[Violation]:
    violations = []
    for item in texts:
        if item.approved:
            continue
        if item.kind in {"bullet", "bank"}:
            limit = max(int(item.longest_evidence * 1.15), len(item.original) + 20)
            if len(item.text) > limit:
                violations.append(Violation(rule="G8", unit_id=item.unit_id, message=f"rewritten bullet is {len(item.text)} characters; the limit is {limit}"))
        elif item.kind == "summary":
            limit = int(len(item.original) * 1.10)
            if len(item.text) > limit:
                words, word_limit = len(item.text.split()), len(item.original.split())
                violations.append(Violation(
                    rule="G8", unit_id=item.unit_id,
                    message=f"summary is {len(item.text)} characters ({words} words); the limit is {limit} characters, so use at most {word_limit} words",
                ))
        elif item.kind == "headline":
            if len(item.text) > HEADLINE_MAX:
                violations.append(Violation(rule="G8", unit_id=item.unit_id, message=f"headline line is longer than {HEADLINE_MAX} characters"))
            if item.original.isupper() and item.text != item.text.upper():
                violations.append(Violation(rule="G8", unit_id=item.unit_id, message="headline line must stay uppercase"))
    return violations


# ---------------------------------------------------------------------------
# G9 leakage and G10 text safety


_TAG = re.compile(r"</?\s*(?:job|guardrails|cv_units|facts|bullet_bank|candidate_profile|guard_violations)\b", re.IGNORECASE)
_URL = re.compile(r"(?:https?://|www\.)[^\s)]+", re.IGNORECASE)
_UNIT_ID = re.compile(r"\b(?:role|project|skills|headline|locked)\.[a-z0-9][\w.-]*", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_MARKUP = re.compile(r"\\[A-Za-z]+|\*\*|__|`|</?[A-Za-z][^>]*>|^\s*#|\[[^\]]*\]\(")


def _normal(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().casefold()


def check_leakage(texts: list[NewText], ctx: GuardContext) -> list[Violation]:
    violations = []
    g = ctx.guardrails
    ids = [item.id for item in g.fact] + [item.id for item in g.bank] + [item.id for item in g.alt_headline]
    ids += [item.id for item in g.alt_summary] + [item.id for item in g.do_not_claim]
    for item in texts:
        def add(message: str, unit_id: str = item.unit_id) -> None:
            violations.append(Violation(rule="G9", unit_id=unit_id, message=message))

        if item.approved:
            continue
        if EVIDENCE_MARKER.search(item.text):
            add("exposes internal evidence-level wording")
        for claim in ctx.guardrails.do_not_claim:
            if _normal(claim.claim) in _normal(item.text):
                add(f"repeats the text of do-not-claim item {claim.id}")
        for identifier in ids:
            if re.search(rf"(?<![\w-]){re.escape(identifier)}(?![\w-])", item.text):
                add("contains an internal guardrails id")
                break
        if _UNIT_ID.search(item.text):
            add("contains an internal unit id")
        if _TAG.search(item.text):
            add("contains an input tag name")
        for url in _URL.findall(item.text):
            if url.rstrip(".,;") not in ctx.template.source:
                add("contains a URL that is not in the base CV")
                break
    return violations


def check_text_safety(plan: TailoringPlan, texts: list[NewText]) -> list[Violation]:
    violations: list[Violation] = []

    def add(unit_id: str | None, message: str) -> None:
        violations.append(Violation(rule="G10", unit_id=unit_id, message=message))

    for item in texts:
        if item.approved:
            continue
        if _CONTROL.search(item.text):
            add(item.unit_id, "new text contains control characters or line breaks")
        if len(item.text) > MAX_NEW_TEXT:
            add(item.unit_id, f"new text is longer than {MAX_NEW_TEXT} characters")
        if _MARKUP.search(item.text):
            add(item.unit_id, "new text contains LaTeX, Markdown or HTML markup")
    if len(plan.target_role_reading) > MAX_READING or _CONTROL.sub("", plan.target_role_reading.replace("\n", " ")) != plan.target_role_reading.replace("\n", " "):
        add(None, "target_role_reading is too long or contains control characters")
    for name, items in (("edits", plan.edits), ("insertions", plan.insertions), ("orders", plan.orders),
                        ("skill_rows", plan.skill_rows), ("trim_order", plan.trim_order), ("coverage", plan.coverage)):
        if len(items) > MAX_LIST:
            add(None, f"{name} has more than {MAX_LIST} entries")
    short_fields: list[tuple[str | None, str]] = []
    for edit in plan.edits:
        short_fields += [(edit.unit_id, edit.requirement), (edit.unit_id, edit.reason)]
    for insertion in plan.insertions:
        short_fields += [(insertion.bank_id, insertion.requirement), (insertion.bank_id, insertion.reason)]
    for change in plan.skill_rows:
        short_fields.append((change.row_id, change.reason))
    for entry in plan.coverage:
        short_fields += [(None, entry.requirement), (None, entry.note)]
    for unit_id, value in short_fields:
        if len(value) > MAX_REASON or _CONTROL.search(value):
            add(unit_id[:60] if unit_id else None, "a reason, requirement or note is too long or contains control characters")
    return violations


# ---------------------------------------------------------------------------
# Entry points


def check_plan(plan: TailoringPlan, ctx: GuardContext) -> list[Violation]:
    """All plan-level guards. An empty list means the plan may be rendered."""

    violations = check_integrity(plan, ctx)
    texts = _new_texts(plan, ctx)
    violations += check_text_safety(plan, texts)
    violations += check_numbers(texts)
    violations += check_terms(texts, ctx)
    violations += check_claim_strength(texts)
    violations += check_do_not_claim(texts, ctx)
    violations += check_spelling(texts, ctx)
    violations += check_length(texts)
    violations += check_leakage(texts, ctx)
    return violations


def check_rendered(rendered: str, plan: TailoringPlan, ctx: GuardContext) -> list[Violation]:
    """G2 locked content and the G6 whole-document regression."""

    violations: list[Violation] = []
    base = ctx.template
    try:
        result = parse_cv_template(rendered)
    except CVTemplateError:
        return [Violation(rule="G2", unit_id=None, message="rendered document can no longer be read as the same CV layout")]
    if result.contract != base.contract:
        violations.append(Violation(rule="G2", unit_id=None, message="CV layout changed"))
    if result.preamble != base.preamble:
        violations.append(Violation(rule="G2", unit_id=None, message="preamble changed"))
    alternative = plan.alt_headline_id is not None
    editable = set(ctx.guardrails.editable_headline_lines)
    if locked_skeleton(result, headline_region_editable=alternative, editable_headlines=editable) != locked_skeleton(
        base, headline_region_editable=alternative, editable_headlines=editable
    ):
        violations.append(Violation(rule="G2", unit_id=None, message="locked content changed"))
    if base.skills and result.skills:
        base_rows = sorted(((row.category_raw, row.lead or "", row.tail), set(row.entries_raw)) for row in base.skills.rows)
        rows = sorted(((row.category_raw, row.lead or "", row.tail), set(row.entries_raw)) for row in result.skills.rows)
        if [category for category, _ in base_rows] != [category for category, _ in rows] or any(
            not entries <= base_entries for (_, base_entries), (_, entries) in zip(base_rows, rows, strict=True)
        ):
            violations.append(Violation(rule="G2", unit_id="skills", message="skill categories changed or entries were added"))
    elif bool(base.skills) != bool(result.skills):
        violations.append(Violation(rule="G2", unit_id="skills", message="skills section changed shape"))
    document = re.sub(r"\s+", " ", latex_plain_text(rendered[result.preamble_end:]))
    for text in ctx.guardrails.locked_text:
        if re.sub(r"\s+", " ", text).strip() not in document:
            violations.append(Violation(rule="G2", unit_id=None, message="a locked_text entry is no longer present verbatim"))
    for title, text in section_plain_texts(result):
        for claim in ctx.guardrails.do_not_claim:
            if _excepted(title, claim.except_sections):
                continue
            if any(re.search(pattern, text) for pattern in claim.patterns):
                violations.append(Violation(rule="G6", unit_id=None, message=f"final document states do-not-claim item {claim.id} in {title}"))
    return violations


@dataclass(frozen=True)
class PlanStats:
    changed_units: int
    editable_units: int
    reworded_or_removed_units: int = 0

    @property
    def ratio(self) -> float:
        """Every change, reordering and approved alternatives included."""
        return self.changed_units / self.editable_units if self.editable_units else 0.0

    @property
    def reworded_or_removed_ratio(self) -> float:
        """Only units whose text the model rewrote or that it removed."""
        return self.reworded_or_removed_units / self.editable_units if self.editable_units else 0.0


def plan_stats(plan: TailoringPlan, ctx: GuardContext) -> PlanStats:
    template = ctx.template
    editable = 1 if template.summary_span else 0
    editable += len(ctx.guardrails.editable_headline_lines)
    editable += sum(len(container.bullets) for container in template.containers)
    editable += len(template.skills.rows) if template.skills else 0
    changed: set[str] = {edit.unit_id for edit in plan.edits}
    changed |= {insertion.bank_id for insertion in plan.insertions}
    changed |= {change.row_id for change in plan.skill_rows if change.entries != list(_row_entries(ctx, change.row_id))}
    if plan.alt_headline_id:
        changed |= {f"headline.{line.index}" for line in template.headlines}
    if plan.alt_summary_id:
        changed.add("summary")
    removed = {edit.unit_id for edit in plan.edits if edit.action == "remove"}
    for order in plan.orders:
        if order.container_id == "skills":
            base_order = [row.id for row in template.skills.rows] if template.skills else []
        else:
            container = template.container(order.container_id)
            base_order = [bullet.id for bullet in container.bullets if bullet.id not in removed] if container else []
        final = [unit_id for unit_id in order.unit_ids if unit_id in base_order]
        changed |= {unit_id for unit_id, original in zip(final, base_order, strict=False) if unit_id != original}
    edited = {edit.unit_id for edit in plan.edits}
    return PlanStats(len(changed), editable + len(plan.insertions), len(edited))


def _row_entries(ctx: GuardContext, row_id: str) -> tuple[str, ...]:
    if not ctx.template.skills:
        return ()
    return next((row.entries for row in ctx.template.skills.rows if row.id == row_id), ())


def plan_warnings(
    plan: TailoringPlan, ctx: GuardContext, *, trims: tuple[str, ...] = (), limit_trims: tuple[str, ...] = (),
) -> list[str]:
    warnings = []
    stats = plan_stats(plan, ctx)
    # Reordering is the point of tailoring, so it does not count toward this warning.
    if stats.reworded_or_removed_ratio > 0.40:
        warnings.append(
            f"The plan rewords or removes {stats.reworded_or_removed_ratio:.0%} of editable units (more than 40%)."
        )
    gaps = [entry for entry in plan.coverage if entry.priority in {"hard", "core"} and entry.status == "gap"]
    if gaps:
        warnings.append(f"{len(gaps)} hard or core requirement{'s' if len(gaps) != 1 else ''} not supported by the evidence (gap).")
    if limit_trims:
        warnings.append(
            f"{len(limit_trims)} bullet{'s' if len(limit_trims) != 1 else ''} removed to meet the bullet limits."
        )
    protected = {unit_id for entry in plan.coverage if entry.priority in {"hard", "core"} for unit_id in entry.unit_ids}
    if protected & set(limit_trims):
        warnings.append("A bullet cited for a hard or core requirement was removed to meet a bullet limit.")
    if trims:
        warnings.append(f"{len(trims)} unit{'s' if len(trims) != 1 else ''} trimmed to fit the page limit.")
    return warnings
