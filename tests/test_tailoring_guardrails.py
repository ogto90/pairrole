"""Owner guardrails block: parsing, validation, and cross-checks (synthetic data only)."""

from pathlib import Path

import pytest

from matching.cv_template import parse_cv_template, strip_latex_comments
from matching.tailoring_guardrails import (
    GuardrailsError,
    TailoringGuardrails,
    alternative_warnings,
    applicable_guardrails,
    bank_container,
    check_guardrails_against_template,
    extract_guardrails_block,
    parse_guardrails,
    parse_rules_toml,
)

RAW = (Path(__file__).parent / "fixtures" / "cv_template_v1.tex").read_text(encoding="utf-8")
TEMPLATE = parse_cv_template(strip_latex_comments(RAW))


def test_valid_block_parses_and_matches_the_template():
    guardrails = parse_guardrails(RAW)
    assert guardrails is not None
    assert guardrails.spelling == "en-US"
    assert guardrails.page_limit == 1
    assert guardrails.editable_headline_lines == [2]
    assert guardrails.locked_text == ["First security hire at Example Corp."]
    assert guardrails.do_not_claim[0].patterns[0] == r"(?i)\bdirect reports?\b"
    assert check_guardrails_against_template(guardrails, TEMPLATE) == []
    assert alternative_warnings(guardrails, TEMPLATE) == []
    assert bank_container(guardrails, TEMPLATE) == {"b-iam": "role.example-corp", "b-ctf": "project.lab-scanner"}


def test_hash_is_stable_and_sensitive():
    first = parse_guardrails(RAW)
    again = parse_guardrails(RAW)
    changed = parse_guardrails(RAW.replace("page_limit = 1", "page_limit = 2"))
    assert first and again and changed
    assert first.sha256() == again.sha256()
    assert first.sha256() != changed.sha256()


def test_no_block_means_defaults():
    plain = "\n".join(line for line in RAW.splitlines() if "pairrole-tailoring-guardrails" not in line and not line.startswith("% "))
    assert parse_guardrails(plain) is None
    defaults = TailoringGuardrails.defaults()
    assert defaults.is_default and defaults.page_limit is None and defaults.spelling is None


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (("page_limit = 1", "page_limit = ["), "TOML syntax error"),
        (("page_limit = 1", "page_limit = 1\n% colour = 2"), "unknown key colour"),
        (('id = "b-ctf"', 'id = "f-scope"'), "duplicate ids: f-scope"),
        ((r"'(?i)\bCISSP\b'", "'(unclosed'"), "do_not_claim cissp: pattern does not compile"),
        (("page_limit = 1", "page_limit = 9"), "page_limit"),
        (('spelling = "en-US"', 'spelling = "en-AU"'), "spelling"),
        (('id = "f-stack"', 'id = "summary"'), "not reserved: summary"),
        (("% <<< pairrole-tailoring-guardrails", "% <<< pairrole-tailoring-guardrail"), "a start and an end marker"),
        (("guardrails v1", "guardrails v2"), "a start and an end marker"),
        (("% editable_headline_lines = [2]", "editable_headline_lines = [2]"), "not a % comment"),
    ],
)
def test_malformed_blocks_fail_clearly(change, expected):
    with pytest.raises(GuardrailsError, match=expected):
        parse_guardrails(RAW.replace(*change))


def test_two_blocks_are_rejected():
    block = RAW[: RAW.index("% <<< pairrole-tailoring-guardrails") + len("% <<< pairrole-tailoring-guardrails")]
    with pytest.raises(GuardrailsError, match="exactly one guardrails block"):
        parse_guardrails(block + "\n" + RAW)


def test_bank_role_must_match_exactly_one_container():
    guardrails = parse_guardrails(RAW.replace('role = "Lab Scanner"', 'role = "Nowhere"'))
    assert guardrails is not None
    problems = check_guardrails_against_template(guardrails, TEMPLATE)
    assert problems == ["bank item b-ctf: role must match exactly one role employer or project name (found 0)"]


def test_cross_checks_against_the_base_cv():
    guardrails = parse_guardrails(
        RAW.replace("editable_headline_lines = [2]", "editable_headline_lines = [3]")
        .replace('locked_text = ["First security hire at Example Corp."]', 'locked_text = ["Not in the CV."]')
        .replace('except_sections = ["CERTIFICATIONS"]', 'except_sections = ["AWARDS"]')
    )
    assert guardrails is not None
    problems = check_guardrails_against_template(guardrails, TEMPLATE)
    assert "editable_headline_lines: the CV has no headline line 3" in problems
    assert any(problem.startswith("locked_text is not in the base CV") for problem in problems)
    assert "do_not_claim cissp: unknown section AWARDS in except_sections" in problems


def test_do_not_claim_that_matches_the_base_is_rejected_unless_excepted():
    hit = parse_guardrails(RAW.replace(r"'(?i)\bCISSP\b'", r"'(?i)\bthreat modeling\b'"))
    assert hit is not None
    assert any("already matches the base CV in section" in problem for problem in check_guardrails_against_template(hit, TEMPLATE))


def test_model_view_never_contains_regexes():
    guardrails = parse_guardrails(RAW)
    assert guardrails is not None
    view = guardrails.model_view(page_limit=1)
    assert view["do_not_claim"] == [
        {"id": "people-management", "claim": "People management or direct reports."},
        {"id": "cissp", "claim": "Holding the CISSP certification."},
    ]
    assert "patterns" not in str(view)


def test_alternative_summary_that_drops_locked_text_is_flagged():
    guardrails = parse_guardrails(RAW.replace(" First security hire at Example Corp.\"", "\""))
    assert guardrails is not None
    assert alternative_warnings(guardrails, TEMPLATE) == ["alt_summary as-vuln drops locked text and will always be rejected"]


def with_limits(raw: str = RAW, *, top: str = "", tables: str = "") -> str:
    """Add top-level keys after page_limit and tables at the end of the block."""

    if top:
        raw = raw.replace("% page_limit = 1\n", "% page_limit = 1\n" + top, 1)
    if tables:
        raw = raw.replace("% <<< pairrole-tailoring-guardrails", tables + "% <<< pairrole-tailoring-guardrails", 1)
    return raw


LIMITS = with_limits(
    top='% max_role_bullets = 3\n% keep_bullets = ["Ran threat modeling sessions"]\n',
    tables='%\n% [[bullet_limit]]\n% role = "Example Corp"\n% max_bullets = 2\n',
)


def test_bullet_limits_and_kept_bullets_resolve_to_units():
    from matching.tailoring_guardrails import bullet_limits, kept_bullets

    guardrails = parse_guardrails(LIMITS)
    assert guardrails is not None
    assert check_guardrails_against_template(guardrails, TEMPLATE) == []
    # max_role_bullets covers roles only; bullet_limit overrides it and can name a project.
    assert bullet_limits(guardrails, TEMPLATE) == {"role.example-corp": 2, "role.sample-systems-gmbh": 3}
    assert kept_bullets(guardrails, TEMPLATE) == {"role.example-corp.b02"}
    project = parse_guardrails(with_limits(tables='%\n% [[bullet_limit]]\n% role = "Lab Scanner"\n% max_bullets = 1\n'))
    assert bullet_limits(project, TEMPLATE) == {"project.lab-scanner": 1}
    assert bullet_limits(parse_guardrails(RAW), TEMPLATE) == {}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (with_limits(tables='%\n% [[bullet_limit]]\n% role = "Nowhere"\n% max_bullets = 2\n'),
         "bullet_limit Nowhere: role must match exactly one role employer or project name (found 0)"),
        (with_limits(top='% keep_bullets = ["Ran"]\n'), "keep_bullets entry must match exactly one bullet (found 2): Ran"),
        (with_limits(top='% keep_bullets = ["Not a bullet"]\n'), "keep_bullets entry must match exactly one bullet (found 0): Not a bullet"),
        (with_limits(top='% max_role_bullets = 1\n% keep_bullets = ["Ran threat modeling", "Introduced SAST"]\n'),
         "keep_bullets keeps 2 bullets in role.example-corp, more than its limit of 1"),
    ],
)
def test_bullet_limit_cross_checks(raw, expected):
    guardrails = parse_guardrails(raw)
    assert guardrails is not None
    assert expected in check_guardrails_against_template(guardrails, TEMPLATE)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (with_limits(top="% max_role_bullets = 0\n"), "max_role_bullets"),
        (with_limits(top='% keep_bullets = [" "]\n'), "keep_bullets entries must not be empty"),
        (with_limits(tables='%\n% [[bullet_limit]]\n% role = "Example Corp"\n% max_bullets = 2\n%\n% [[bullet_limit]]\n% role = "Example Corp"\n% max_bullets = 3\n'),
         "more than one bullet_limit for: Example Corp"),
        (with_limits(tables='%\n% [[bullet_limit]]\n% role = "Example Corp"\n% max = 2\n'), "unknown key bullet_limit.0.max"),
    ],
)
def test_malformed_bullet_limits_fail_clearly(raw, expected):
    with pytest.raises(GuardrailsError, match=expected):
        parse_guardrails(raw)


def test_model_view_lists_bullet_limits_only_when_set():
    guardrails = parse_guardrails(LIMITS)
    assert "bullet_limits" not in guardrails.model_view(page_limit=1)
    assert guardrails.model_view(page_limit=1, bullet_limits={"role.example-corp": 2})["bullet_limits"] == {"role.example-corp": 2}


def _rules(top: str = "", tables: str = "", **replacements: str) -> TailoringGuardrails:
    """The fixture's rules as saved on Profile, optionally edited."""

    toml = (extract_guardrails_block(RAW) or "").replace("version = 1\n", "version = 1\n" + top, 1)
    for old, new in replacements.items():
        toml = toml.replace(old, new)
    parsed = parse_rules_toml(toml + tables)
    assert parsed is not None
    return parsed


def test_rules_that_fit_the_cv_apply_unchanged():
    rules = _rules()
    applied, skipped = applicable_guardrails(rules, TEMPLATE)
    assert applied == rules and skipped == []


def test_rules_that_do_not_fit_the_cv_are_skipped_with_a_note():
    rules = _rules(
        'max_role_bullets = 3\nkeep_bullets = ["Introduced SAST", "Ran threat modeling", "Support incident", '
        '"Wrote internal", "not in this cv", "Ran"]\n',
        '\n[[bullet_limit]]\nrole = "Gone Ltd"\nmax_bullets = 2\n',
        **{
            'role = "Lab Scanner"': 'role = "Nowhere"',
            "editable_headline_lines = [2]": "editable_headline_lines = [2, 3]",
            'locked_text = ["First security hire at Example Corp."]': 'locked_text = ["First security hire at Example Corp.", "Absent sentence."]',
            'except_sections = ["CERTIFICATIONS"]': 'except_sections = ["CERTIFICATIONS", "AWARDS"]',
        },
    )
    applied, skipped = applicable_guardrails(rules, TEMPLATE)
    assert [item.id for item in applied.bank] == ["b-iam"]
    assert applied.bullet_limit == []
    assert applied.keep_bullets == ["Introduced SAST", "Ran threat modeling", "Support incident"]
    assert applied.editable_headline_lines == [2]
    assert applied.locked_text == ["First security hire at Example Corp."]
    assert next(item for item in applied.do_not_claim if item.id == "cissp").except_sections == ["CERTIFICATIONS"]
    assert check_guardrails_against_template(applied, TEMPLATE) == []
    assert skipped == [
        "bank bullet b-ctf skipped: this CV has no single role or project named Nowhere",
        "bullet limit for Gone Ltd skipped: this CV has no single role or project with that name",
        "kept bullet skipped: it matches 0 bullets in this CV, not one: not in this cv",
        "kept bullet skipped: it matches 2 bullets in this CV, not one: Ran",
        "kept bullet skipped: role.example-corp already keeps its limit of 3: Wrote internal",
        "editable headline line 3 skipped: this CV has 2 headline lines",
        "do_not_claim cissp: exception for section AWARDS skipped; this CV has no such section",
        "locked text skipped: this CV does not contain it: Absent sentence.",
    ]


def test_a_do_not_claim_the_cv_already_states_still_applies_elsewhere():
    rules = _rules(**{"(?i)\\bCISSP\\b": "(?i)\\bOWASP ZAP\\b"})
    applied, skipped = applicable_guardrails(rules, TEMPLATE)
    claims = {item.id: item.except_sections for item in applied.do_not_claim}
    assert set(claims) == {"people-management", "cissp"} and {"PROFESSIONAL EXPERIENCE", "SKILLS"} <= set(claims["cissp"])
    assert skipped == ["do_not_claim cissp not applied in section PROFESSIONAL EXPERIENCE, SKILLS: this CV already says it there"]


def test_rules_typed_on_profile_parse_without_comment_markers():
    assert parse_rules_toml("") is None and parse_rules_toml(" \n ") is None
    with pytest.raises(GuardrailsError, match="TOML syntax error: "):
        parse_rules_toml("version = 1\npage_limit = [")
