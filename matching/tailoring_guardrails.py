"""Owner-written tailoring rules, parsed deterministically.

The owner writes the rules as TOML on Profile; they are stored per user, not in
the CV file, and apply to whichever base CV is active. Rules that do not fit
the active CV (a bank role it does not have, a kept bullet it does not show)
are skipped with a note instead of blocking tailoring; see
``applicable_guardrails``.

Older base CVs carried the same TOML in a LaTeX comment block::

    % >>> pairrole-tailoring-guardrails v1
    % version = 1
    % ...TOML...
    % <<< pairrole-tailoring-guardrails

Tailoring ignores that block now. ``extract_guardrails_block`` remains so
Profile can import it once, and so CVs tailored before the move can still be
explained.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .cv_template import CVTemplate, CVUnit, section_plain_texts

GUARDRAILS_BEGIN = "% >>> pairrole-tailoring-guardrails v1"
GUARDRAILS_END = "% <<< pairrole-tailoring-guardrails"
_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_RESERVED_IDS = {"summary", "skills", "headline"}


class GuardrailsError(ValueError):
    """The guardrails block is malformed; ``problems`` lists every issue."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("The tailoring guardrails are invalid: " + "; ".join(self.problems))


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class DoNotClaim(_Strict):
    id: str
    claim: str = Field(min_length=1, max_length=300)
    patterns: list[str] = Field(min_length=1, max_length=20)
    except_sections: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _patterns_compile(self) -> DoNotClaim:
        for pattern in self.patterns:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"do_not_claim {self.id}: pattern does not compile ({exc})") from None
        return self


class Fact(_Strict):
    id: str
    role: str | None = None
    text: str = Field(min_length=1, max_length=600)


class BankItem(_Strict):
    id: str
    role: str = Field(min_length=1)
    text: str = Field(min_length=1, max_length=600)


class BulletLimit(_Strict):
    role: str = Field(min_length=1)
    max_bullets: int = Field(ge=1, le=20)


class AltHeadline(_Strict):
    id: str
    use_when: str = Field(min_length=1, max_length=300)
    lines: list[str] = Field(min_length=1, max_length=4)


class AltSummary(_Strict):
    id: str
    use_when: str = Field(min_length=1, max_length=300)
    text: str = Field(min_length=1, max_length=1500)


class TailoringGuardrails(_Strict):
    version: Literal[1]
    # None only in the defaults used when a CV has no block.
    spelling: Literal["en-US", "en-GB"] | None
    page_limit: int | None = Field(ge=1, le=4)
    editable_headline_lines: list[int] = Field(default_factory=list)
    locked_text: list[str] = Field(default_factory=list)
    do_not_claim: list[DoNotClaim] = Field(default_factory=list)
    fact: list[Fact] = Field(default_factory=list)
    bank: list[BankItem] = Field(default_factory=list)
    # Bullet limits: max_role_bullets applies to every role; bullet_limit
    # entries override it for one role or project. keep_bullets are text
    # snippets naming bullets that are never removed.
    max_role_bullets: int | None = Field(default=None, ge=1, le=20)
    bullet_limit: list[BulletLimit] = Field(default_factory=list)
    keep_bullets: list[str] = Field(default_factory=list)
    alt_headline: list[AltHeadline] = Field(default_factory=list)
    alt_summary: list[AltSummary] = Field(default_factory=list)

    @field_validator("editable_headline_lines")
    @classmethod
    def _positive_lines(cls, value: list[int]) -> list[int]:
        if any(line < 1 for line in value) or len(set(value)) != len(value):
            raise ValueError("editable_headline_lines must be distinct line numbers starting at 1")
        return value

    @field_validator("locked_text")
    @classmethod
    def _non_empty_locked(cls, value: list[str]) -> list[str]:
        if any(not item.strip() for item in value):
            raise ValueError("locked_text entries must not be empty")
        return value

    @field_validator("keep_bullets")
    @classmethod
    def _non_empty_keep(cls, value: list[str]) -> list[str]:
        if any(not item.strip() for item in value):
            raise ValueError("keep_bullets entries must not be empty")
        return value

    @field_validator("bullet_limit")
    @classmethod
    def _one_limit_per_role(cls, value: list[BulletLimit]) -> list[BulletLimit]:
        roles = [item.role for item in value]
        duplicates = sorted({role for role in roles if roles.count(role) > 1})
        if duplicates:
            raise ValueError("more than one bullet_limit for: " + ", ".join(duplicates))
        return value

    @model_validator(mode="after")
    def _unique_ids(self) -> TailoringGuardrails:
        ids = [item.id for group in (self.do_not_claim, self.fact, self.bank, self.alt_headline, self.alt_summary) for item in group]
        bad = sorted({item for item in ids if not _ID.match(item) or item in _RESERVED_IDS})
        if bad:
            raise ValueError("ids must be lowercase letters, digits, - or _ and not reserved: " + ", ".join(bad))
        duplicates = sorted({item for item in ids if ids.count(item) > 1})
        if duplicates:
            raise ValueError("duplicate ids: " + ", ".join(duplicates))
        return self

    @classmethod
    def defaults(cls) -> TailoringGuardrails:
        return cls(version=1, spelling=None, page_limit=None)

    @property
    def is_default(self) -> bool:
        return self == TailoringGuardrails.defaults()

    def canonical_json(self) -> str:
        return json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def sha256(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()

    def model_view(self, *, page_limit: int, bullet_limits: dict[str, int] | None = None) -> dict[str, Any]:
        """What the model sees: rules without the regexes, which are for code only."""

        view: dict[str, Any] = {
            "spelling": self.spelling,
            "page_limit": page_limit,
            "editable_headline_lines": self.editable_headline_lines,
            "locked_text": self.locked_text,
            "do_not_claim": [{"id": item.id, "claim": item.claim} for item in self.do_not_claim],
            "alt_headline": [item.model_dump(mode="json") for item in self.alt_headline],
            "alt_summary": [item.model_dump(mode="json") for item in self.alt_summary],
        }
        if bullet_limits:
            view["bullet_limits"] = dict(bullet_limits)
        return view


def extract_guardrails_block(source: str) -> str | None:
    """Return the TOML text of the block, or None when the CV has no block."""

    lines = source.splitlines()
    begins = [index for index, line in enumerate(lines) if line.strip() == GUARDRAILS_BEGIN]
    ends = [index for index, line in enumerate(lines) if line.strip() == GUARDRAILS_END]
    if not begins and not ends:
        if "pairrole-tailoring-guardrails" in source:
            raise GuardrailsError(["a guardrails marker is misspelled or uses an unsupported version"])
        return None
    if len(begins) != 1 or len(ends) != 1 or ends[0] < begins[0]:
        raise GuardrailsError(["the CV must contain exactly one guardrails block with a start and an end marker"])
    body: list[str] = []
    for number, line in enumerate(lines[begins[0] + 1:ends[0]], start=begins[0] + 2):
        stripped = line.strip()
        if not stripped.startswith("%"):
            raise GuardrailsError([f"line {number} inside the guardrails block is not a % comment"])
        text = stripped[1:]
        body.append(text[1:] if text.startswith(" ") else text)
    return "\n".join(body)


def parse_guardrails(source: str) -> TailoringGuardrails | None:
    """Parse the legacy block from the raw (unstripped) CV. None means no block."""

    block = extract_guardrails_block(source)
    if block is None:
        return None
    return _parse_toml(block, syntax_hint=" inside the block (lines count from the start marker)")


def parse_rules_toml(text: str) -> TailoringGuardrails | None:
    """Parse rules written on Profile. Blank text means no rules."""

    if not text.strip():
        return None
    return _parse_toml(text, syntax_hint="")


def _parse_toml(text: str, *, syntax_hint: str) -> TailoringGuardrails:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise GuardrailsError([f"TOML syntax error{syntax_hint}: {exc}"]) from None
    try:
        return TailoringGuardrails.model_validate(data)
    except ValidationError as exc:
        raise GuardrailsError([_validation_problem(error) for error in exc.errors()]) from None


def _validation_problem(error: Any) -> str:
    location = ".".join(str(part) for part in error.get("loc", ()))
    if error.get("type") == "extra_forbidden":
        return f"unknown key {location}"
    message = str(error.get("msg", "invalid value")).removeprefix("Value error, ")
    return f"{location}: {message}" if location else message


def guardrails_from_json(payload: Any) -> TailoringGuardrails:
    return TailoringGuardrails.model_validate(payload)


def check_guardrails_against_template(guardrails: TailoringGuardrails, template: CVTemplate) -> list[str]:
    """Problems that make these guardrails unusable with this base CV."""

    problems: list[str] = []
    names: dict[str, list[str]] = {}
    for container in template.containers:
        names.setdefault(container.name, []).append(container.id)
    for item in guardrails.bank:
        matches = names.get(item.role, [])
        if len(matches) != 1:
            problems.append(
                f"bank item {item.id}: role must match exactly one role employer or project name "
                f"(found {len(matches)})"
            )
    for limit in guardrails.bullet_limit:
        matches = names.get(limit.role, [])
        if len(matches) != 1:
            problems.append(
                f"bullet_limit {limit.role}: role must match exactly one role employer or project name "
                f"(found {len(matches)})"
            )
    kept: dict[str, list[str]] = {}
    for snippet in guardrails.keep_bullets:
        bullets = _bullets_matching(template, snippet)
        if len(bullets) != 1:
            problems.append(f"keep_bullets entry must match exactly one bullet (found {len(bullets)}): {snippet[:60]}")
        else:
            kept.setdefault(bullets[0].container or "", []).append(bullets[0].id)
    limits = bullet_limits(guardrails, template)
    for container_id, ids in kept.items():
        if container_id in limits and len(set(ids)) > limits[container_id]:
            problems.append(
                f"keep_bullets keeps {len(set(ids))} bullets in {container_id}, more than its limit of {limits[container_id]}"
            )
    headline_count = len(template.headlines)
    for line in guardrails.editable_headline_lines:
        if line > headline_count:
            problems.append(f"editable_headline_lines: the CV has no headline line {line}")
    section_titles = {section.title.casefold() for section in template.sections} | {"header"}
    for claim in guardrails.do_not_claim:
        for section in claim.except_sections:
            if section.casefold() not in section_titles:
                problems.append(f"do_not_claim {claim.id}: unknown section {section} in except_sections")
    sections = section_plain_texts(template)
    for claim in guardrails.do_not_claim:
        excepted = {name.casefold() for name in claim.except_sections}
        for title, text in sections:
            if title.casefold() in excepted:
                continue
            if any(re.search(pattern, text) for pattern in claim.patterns):
                problems.append(f"do_not_claim {claim.id} already matches the base CV in section {title}")
    document = " ".join(text for _, text in sections)
    for text in guardrails.locked_text:
        if _spaces(text) not in _spaces(document):
            problems.append(f"locked_text is not in the base CV: {text[:60]}")
    return problems


def applicable_guardrails(
    guardrails: TailoringGuardrails, template: CVTemplate,
) -> tuple[TailoringGuardrails, list[str]]:
    """Drop the rules this CV cannot use and say which ones.

    Rules are kept per user and outlive any one CV, so a rule naming a role,
    bullet, section or sentence the active CV does not have is skipped rather
    than blocking tailoring. Skipping only ever loosens what the rule would
    have allowed the model to add (bank bullets, kept bullets, editable
    headline lines) or tightens a do_not_claim exception. A do_not_claim the CV
    already states is not applied in the sections that state it, because the
    owner wrote that, and still applies everywhere else.
    """

    notes: list[str] = []
    names: dict[str, list[str]] = {}
    for container in template.containers:
        names.setdefault(container.name, []).append(container.id)

    def one_container(role: str) -> bool:
        return len(names.get(role, [])) == 1

    bank = [item for item in guardrails.bank if one_container(item.role)]
    notes += [f"bank bullet {item.id} skipped: this CV has no single role or project named {item.role}" for item in guardrails.bank if item not in bank]
    limits_list = [item for item in guardrails.bullet_limit if one_container(item.role)]
    notes += [f"bullet limit for {item.role} skipped: this CV has no single role or project with that name" for item in guardrails.bullet_limit if item not in limits_list]

    keep: list[str] = []
    for snippet in guardrails.keep_bullets:
        found = len(_bullets_matching(template, snippet))
        if found == 1:
            keep.append(snippet)
        else:
            notes.append(f"kept bullet skipped: it matches {found} bullets in this CV, not one: {snippet[:60]}")
    staged = guardrails.model_copy(update={"bullet_limit": limits_list, "keep_bullets": keep})
    limits = bullet_limits(staged, template)
    per_container: dict[str, int] = {}
    within_limits: list[str] = []
    for snippet in keep:
        container_id = _bullets_matching(template, snippet)[0].container or ""
        per_container[container_id] = per_container.get(container_id, 0) + 1
        if container_id in limits and per_container[container_id] > limits[container_id]:
            notes.append(f"kept bullet skipped: {container_id} already keeps its limit of {limits[container_id]}: {snippet[:60]}")
        else:
            within_limits.append(snippet)

    headline_count = len(template.headlines)
    headline_lines = [line for line in guardrails.editable_headline_lines if line <= headline_count]
    notes += [f"editable headline line {line} skipped: this CV has {headline_count} headline lines" for line in guardrails.editable_headline_lines if line > headline_count]

    alt_headlines = guardrails.alt_headline if template.headlines else []
    notes += [f"alternative headline {item.id} skipped: this CV has no headline lines PairRole can replace" for item in guardrails.alt_headline if item not in alt_headlines]
    alt_summaries = guardrails.alt_summary if template.summary_span else []
    notes += [f"alternative summary {item.id} skipped: this CV has no summary paragraph PairRole can replace" for item in guardrails.alt_summary if item not in alt_summaries]

    section_titles = {section.title.casefold() for section in template.sections} | {"header"}
    sections = section_plain_texts(template)
    claims: list[DoNotClaim] = []
    for claim in guardrails.do_not_claim:
        known = [name for name in claim.except_sections if name.casefold() in section_titles]
        notes += [f"do_not_claim {claim.id}: exception for section {name} skipped; this CV has no such section" for name in claim.except_sections if name not in known]
        excepted = {name.casefold() for name in known}
        stated = [title for title, text in sections if title.casefold() not in excepted and any(re.search(pattern, text) for pattern in claim.patterns)]
        if stated:
            notes.append(f"do_not_claim {claim.id} not applied in section {', '.join(stated)}: this CV already says it there")
            known += stated
        claims.append(claim.model_copy(update={"except_sections": known}))

    document = _spaces(" ".join(text for _, text in sections))
    locked = [text for text in guardrails.locked_text if _spaces(text) in document]
    notes += [f"locked text skipped: this CV does not contain it: {text[:60]}" for text in guardrails.locked_text if text not in locked]

    applied = TailoringGuardrails.model_validate(guardrails.model_copy(update={
        "bank": bank, "bullet_limit": limits_list, "keep_bullets": within_limits,
        "editable_headline_lines": headline_lines, "do_not_claim": claims, "locked_text": locked,
        "alt_headline": alt_headlines, "alt_summary": alt_summaries,
    }).model_dump(mode="python"))
    leftover = check_guardrails_against_template(applied, template)
    if leftover:  # every check above has a matching skip; this is a safety net
        raise GuardrailsError(leftover)
    return applied, notes


def alternative_warnings(guardrails: TailoringGuardrails, template: CVTemplate) -> list[str]:
    """Non-blocking notes shown before confirmation."""

    warnings: list[str] = []
    summary = template.unit("summary")
    for locked in guardrails.locked_text:
        if summary and _normal(locked) in _normal(summary.text):
            for alt in guardrails.alt_summary:
                if _normal(locked) not in _normal(alt.text):
                    warnings.append(f"alt_summary {alt.id} drops locked text and will always be rejected")
    for headline in guardrails.alt_headline:
        if len(headline.lines) != len(template.headlines):
            warnings.append(f"alt_headline {headline.id} has {len(headline.lines)} lines; the CV has {len(template.headlines)}")
    return warnings


def bank_container(guardrails: TailoringGuardrails, template: CVTemplate) -> dict[str, str]:
    """Map bank ids to the container id they belong to (after validation)."""

    by_name = {container.name: container.id for container in template.containers}
    return {item.id: by_name[item.role] for item in guardrails.bank if item.role in by_name}


def bullet_limits(guardrails: TailoringGuardrails, template: CVTemplate) -> dict[str, int]:
    """Map container ids to the most bullets they may show (after validation)."""

    limits: dict[str, int] = {}
    if guardrails.max_role_bullets is not None:
        limits = {container.id: guardrails.max_role_bullets for container in template.containers if container.kind == "role"}
    by_name: dict[str, list[str]] = {}
    for container in template.containers:
        by_name.setdefault(container.name, []).append(container.id)
    for limit in guardrails.bullet_limit:
        matches = by_name.get(limit.role, [])
        if len(matches) == 1:
            limits[matches[0]] = limit.max_bullets
    return limits


def kept_bullets(guardrails: TailoringGuardrails, template: CVTemplate) -> set[str]:
    """Unit ids of bullets the owner marked as never removed (after validation)."""

    kept: set[str] = set()
    for snippet in guardrails.keep_bullets:
        matches = _bullets_matching(template, snippet)
        if len(matches) == 1:
            kept.add(matches[0].id)
    return kept


def _bullets_matching(template: CVTemplate, snippet: str) -> list[CVUnit]:
    needle = _normal(snippet)
    return [unit for unit in template.units if unit.kind == "bullet" and needle in _normal(unit.text)]


def _spaces(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _normal(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().casefold()
