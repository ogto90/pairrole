"""Guards G1–G10 and the renderer, driven by hand-written plans (synthetic data only)."""

from pathlib import Path

import pytest

from matching.cv_template import latex_plain_text, parse_cv_template, strip_latex_comments
from matching.tailoring_guardrails import parse_guardrails
from matching.tailoring_guards import (
    GuardContext,
    check_plan,
    check_rendered,
    contains_term,
    drop_invalid_trim_order,
    number_tokens,
    plan_stats,
    plan_warnings,
    repair_orders,
    term_tokens,
)
from matching.tailoring_plan import (
    BankInsertion,
    ContainerOrder,
    RequirementCoverage,
    SkillRowChange,
    TailoringPlan,
    UnitEdit,
    model_units,
)
from matching.tailoring_render import escape_latex, render_plan
from tests.latex_sandbox_support import bubblewrap_namespace_unavailable_reason

RAW = (Path(__file__).parent / "fixtures" / "cv_template_v1.tex").read_text(encoding="utf-8")
STRIPPED = strip_latex_comments(RAW)
TEMPLATE = parse_cv_template(STRIPPED)
GUARDRAILS = parse_guardrails(RAW)
assert GUARDRAILS is not None
JD = "Application Security Engineer. You will harden Kubernetes clusters and lead a team of 10."
CTX = GuardContext.build(TEMPLATE, GUARDRAILS, job_description=JD)
# The fixture approves an alternative summary, which locks the summary;
# summary-rewrite checks run against guardrails without one.
FREE_SUMMARY = GUARDRAILS.model_copy(update={"alt_summary": []})
CTX_FREE_SUMMARY = GuardContext.build(TEMPLATE, FREE_SUMMARY, job_description=JD)
_SANDBOX_REASON = bubblewrap_namespace_unavailable_reason()
needs_sandbox = pytest.mark.skipif(_SANDBOX_REASON is not None, reason=_SANDBOX_REASON or "sandbox unavailable")


def plan(**changes) -> TailoringPlan:
    return TailoringPlan.empty().model_copy(update=changes)


def rewrite(unit_id: str, text: str, evidence: list[str] | None = None) -> UnitEdit:
    return UnitEdit(
        unit_id=unit_id, action="rewrite", new_text=text,
        evidence_ids=evidence if evidence is not None else [unit_id],
        requirement="Application security", reason="Surfaces relevant evidence.",
    )


def remove(unit_id: str) -> UnitEdit:
    return UnitEdit(unit_id=unit_id, action="remove", new_text=None, evidence_ids=[], requirement="Space", reason="Less relevant.")


def rules(violations) -> set[str]:
    return {violation.rule for violation in violations}


def render_and_check(value: TailoringPlan) -> tuple[str, list]:
    assert check_plan(value, CTX) == []
    rendered = render_plan(value, TEMPLATE, GUARDRAILS)
    return rendered, check_rendered(rendered, value, CTX)


# --- Renderer ---------------------------------------------------------------


def test_empty_plan_renders_the_stripped_base_exactly():
    rendered = render_plan(TailoringPlan.empty(), TEMPLATE, GUARDRAILS)
    assert rendered == STRIPPED
    assert check_rendered(rendered, TailoringPlan.empty(), CTX) == []


@needs_sandbox
def test_empty_plan_compiles():
    from matching.tailored_cv import compile_latex

    assert compile_latex(render_plan(TailoringPlan.empty(), TEMPLATE, GUARDRAILS)).startswith(b"%PDF-")


def test_reorders_skill_rows_and_bank_insertion_with_escaping():
    value = plan(
        insertions=[BankInsertion(
            bank_id="b-iam", container_id="role.example-corp", new_text=None,
            evidence_ids=["b-iam"], requirement="IAM", reason="Answers the IAM requirement.",
        )],
        orders=[
            ContainerOrder(container_id="role.example-corp", unit_ids=[
                "role.example-corp.b02", "b-iam", "role.example-corp.b01",
                "role.example-corp.b03", "role.example-corp.b04",
            ]),
            ContainerOrder(container_id="skills", unit_ids=["skills.r02", "skills.r01", "skills.r03"]),
        ],
        skill_rows=[SkillRowChange(row_id="skills.r01", entries=["threat modeling", "DAST", "Secure SDLC", "SAST", "SCA"], reason="Threat modeling first.")],
    )
    rendered, violations = render_and_check(value)
    assert violations == []
    body = rendered[rendered.index("\\begin{cvitems}"):]
    assert body.index("Ran threat modeling") < body.index("Managed MFA") < body.index("Introduced SAST")
    assert "\\skillrow{Tooling}{GitHub Actions, OWASP ZAP, Docker}\n\\skillrow{Application security}{threat modeling, DAST, Secure SDLC, SAST, SCA}" in rendered
    # Locked text is untouched byte for byte.
    assert rendered[: TEMPLATE.preamble_end] == TEMPLATE.preamble
    assert "\\roleblock{Security Engineer}{Jan 2021--Present}{Example Corp}{Remote}{promoted from Analyst, Jan 2023}" in rendered


def test_reserved_characters_are_escaped():
    text = r"Uses & 100% $ # _ { } \ ~ ^ in Python"
    assert escape_latex(text) == (
        r"Uses \& 100\% \$ \# \_ \{ \} \textbackslash{} \textasciitilde{} \textasciicircum{} in Python"
    )
    assert latex_plain_text(escape_latex(text)) == text


@needs_sandbox
def test_escaped_model_text_compiles():
    from matching.tailored_cv import compile_latex

    text = "Wrote internal secure coding guidance for Python & TypeScript: 100% $ # _ { } \\ ~ ^"
    value = plan(edits=[rewrite("role.example-corp.b04", text)])
    rendered = render_plan(value, TEMPLATE, GUARDRAILS)
    assert compile_latex(rendered).startswith(b"%PDF-")


def test_headline_rewrite_uses_sep_and_alternative_headline_replaces_all_lines():
    edited, violations = render_and_check(plan(edits=[rewrite("headline.2", "VULNERABILITY MANAGEMENT | SECURE SDLC", ["headline.2"])]))
    assert violations == []
    assert "\\headline{VULNERABILITY MANAGEMENT\\sep SECURE SDLC}" in edited
    alternative, violations = render_and_check(plan(alt_headline_id="ah-product"))
    assert violations == []
    assert "\\headline{SECURITY ENGINEER\\sep PRODUCT SECURITY}\n  \\headline{THREAT MODELING\\sep SECURE SDLC}" in alternative


def test_alternative_summary_keeps_locked_text():
    rendered, violations = render_and_check(plan(alt_summary_id="as-vuln"))
    assert violations == []
    assert "Security engineer focused on vulnerability management." in rendered


def test_trimmed_skill_entries_and_bullets_are_removed():
    rendered = render_plan(TailoringPlan.empty(), TEMPLATE, GUARDRAILS, trims=("skills.r02.e03", "role.example-corp.b04"))
    assert "\\skillrow{Tooling}{GitHub Actions, OWASP ZAP}" in rendered
    assert "secure coding guidance" not in rendered
    assert check_rendered(rendered, TailoringPlan.empty(), CTX) == []


# --- G1 integrity -------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (plan(edits=[rewrite("headline.1", "SECURITY ENGINEER", ["headline.1"])]), "headline line is locked"),
        (plan(edits=[rewrite("role.example-corp.context", "Software vendor.")]), "locked unit cannot be edited"),
        (plan(edits=[rewrite("locked.education", "BSc Computer Science")]), "locked unit cannot be edited"),
        (plan(edits=[rewrite("nope", "x")]), "does not exist"),
        (plan(edits=[rewrite("role.example-corp.b01", "Introduced SAST.", [])]), "cites no evidence_ids"),
        (plan(edits=[rewrite("role.example-corp.b01", "Introduced SAST.", ["f-missing"])]), "unknown evidence id"),
        (plan(edits=[remove("summary")]), "the summary cannot be removed"),
        (plan(alt_summary_id="as-vuln", edits=[rewrite("summary", "Security engineer. First security hire at Example Corp.")]), "both replaced"),
        (plan(alt_headline_id="missing"), "not an approved alternative headline"),
        (plan(edits=[remove("project.lab-scanner.b01")]), "no bullets"),
        (plan(insertions=[BankInsertion(bank_id="b-iam", container_id="role.sample-systems-gmbh", new_text=None, evidence_ids=["b-iam"], requirement="IAM", reason="r")]), "wrong container"),
        (plan(orders=[ContainerOrder(container_id="role.example-corp", unit_ids=["role.example-corp.b02", "role.example-corp.b01"])]), "complete permutation"),
        (plan(orders=[ContainerOrder(container_id="role.example-corp", unit_ids=["role.sample-systems-gmbh.b01"])]), "complete permutation"),
        (plan(skill_rows=[SkillRowChange(row_id="skills.r03", entries=["Python", "Go", "SQL"], reason="r")]), "existing entries"),
        (plan(skill_rows=[SkillRowChange(row_id="skills.r03", entries=["Python", "SQL"], reason="r")]), "existing entries"),
        (plan(trim_order=["locked.education"]), "trim_order may name only"),
        (plan(trim_order=["summary"]), "trim_order may name only"),
        (plan(coverage=[RequirementCoverage(requirement="x", priority="core", status="gap", unit_ids=["role.nowhere"], note="")]), "unknown id"),
    ],
)
def test_integrity_rejections(value, message):
    violations = check_plan(value, CTX)
    assert any(violation.rule == "G1" and message in violation.message for violation in violations), violations


def test_integrity_accepts_a_valid_plan():
    value = plan(
        edits=[remove("role.example-corp.b04")],
        orders=[ContainerOrder(container_id="role.example-corp", unit_ids=["role.example-corp.b03", "role.example-corp.b01", "role.example-corp.b02"])],
        trim_order=["role.sample-systems-gmbh.b02", "skills.r03.e03"],
        coverage=[RequirementCoverage(requirement="AppSec", priority="hard", status="evidenced", unit_ids=["role.example-corp.b01", "f-scope"], note="")],
    )
    assert check_plan(value, CTX) == []


# --- G3–G10 text guards ---------------------------------------------------------


def test_g3_rejects_a_new_number_and_accepts_copied_numbers():
    bad = plan(edits=[rewrite("role.example-corp.b01", "Introduced SAST and SCA for three product teams with 25 engineers.", ["role.example-corp.b01", "f-scope"])])
    assert rules(check_plan(bad, CTX)) == {"G3"}
    good = plan(edits=[rewrite("role.example-corp.b01", "Introduced SAST and SCA for three product teams with about 20 engineers.", ["role.example-corp.b01", "f-scope"])])
    assert check_plan(good, CTX) == []


def test_g3_number_tokens():
    assert number_tokens("10+ teams, 1,450 findings, 100–200 staff, 15,000+ users, 40%, 2021, three") == {
        "10+", "1450", "100-200", "15000+", "40%", "2021", "3",
    }
    assert "10" not in number_tokens("10+ teams")


def test_g4_rejects_a_job_description_only_tool():
    value = plan(edits=[rewrite("role.example-corp.b02", "Ran threat modeling sessions for Kubernetes security with product engineers.")])
    violations = check_plan(value, CTX)
    assert rules(violations) == {"G4"}
    assert "job-description term" in violations[0].message
    assert "Kubernetes" not in violations[0].message


def test_g4_catches_a_tool_as_the_first_word():
    value = plan(edits=[rewrite("role.example-corp.b02", "Kubernetes threat modeling sessions with product engineers.")])
    assert rules(check_plan(value, CTX)) == {"G4"}


def test_g4_names_terms_from_the_candidates_own_evidence():
    value = plan(edits=[rewrite("role.example-corp.b02", "Ran threat modeling sessions with OWASP ZAP for payment features.")])
    violations = check_plan(value, CTX)
    assert rules(violations) == {"G4"}
    assert "OWASP" in violations[0].message


def test_g4_term_tokens():
    assert term_tokens("Introduced SAST in GitHub Actions with Tenable.sc and CI/CD for SHA-256. Python helps.") == [
        "SAST", "GitHub", "Actions", "Tenable.sc", "CI/CD", "SHA-256",
    ]


def test_g5_rejects_led_when_the_evidence_says_support():
    value = plan(edits=[rewrite("role.example-corp.b03", "Led incident response for production security alerts & triage of 1,450 findings.")])
    assert rules(check_plan(value, CTX)) == {"G5"}


def test_g5_accepts_the_same_stem():
    value = plan(insertions=[BankInsertion(
        bank_id="b-iam", container_id="role.example-corp",
        new_text="Managed MFA and access reviews on owned security platforms at Example Corp.",
        evidence_ids=["b-iam", "role.example-corp"], requirement="IAM", reason="r",
    )])
    assert check_plan(value, CTX) == []


def test_g6_rejects_a_do_not_claim_phrase_and_accepts_it_in_an_excepted_section():
    value = plan(edits=[rewrite("role.example-corp.b01", "Introduced SAST and SCA with direct reports in three product teams.")])
    assert "G6" in rules(check_plan(value, CTX))
    certified = plan(edits=[rewrite("summary", "Security engineer with 8+ years, CISSP. First security hire at Example Corp.", ["summary"])])
    assert "G6" in rules(check_plan(certified, CTX_FREE_SUMMARY))
    # The same pattern is allowed inside the section its except_sections names.
    excepted = GuardContext.build(TEMPLATE, GUARDRAILS.model_copy(update={"do_not_claim": [
        GUARDRAILS.do_not_claim[0].model_copy(update={"except_sections": ["PROFESSIONAL EXPERIENCE"]})
    ]}), job_description=JD)
    assert "G6" not in rules(check_plan(value, excepted))


def test_g6_whole_document_regression():
    rendered = STRIPPED.replace("Ran DAST scans", "Ran DAST scans with direct reports")
    violations = check_rendered(rendered, TailoringPlan.empty(), CTX)
    assert any(violation.rule == "G6" for violation in violations)
    in_certifications = STRIPPED.replace("Example Security Fundamentals (2022)", "CISSP (2022)")
    assert not any(violation.rule == "G6" for violation in check_rendered(in_certifications, TailoringPlan.empty(), CTX))


def test_g2_rejects_removed_locked_text_and_locked_changes():
    value = plan(edits=[rewrite("summary", "Security engineer with 8+ years in software companies. Built SAST, SCA and vulnerability management for three product teams.", ["summary"])])
    assert check_plan(value, CTX_FREE_SUMMARY) == []
    rendered = render_plan(value, TEMPLATE, FREE_SUMMARY)
    assert any(violation.rule == "G2" and "locked_text" in violation.message for violation in check_rendered(rendered, value, CTX_FREE_SUMMARY))
    tampered = STRIPPED.replace("{Jan 2021--Present}", "{Jan 2020--Present}")
    assert any(violation.rule == "G2" for violation in check_rendered(tampered, TailoringPlan.empty(), CTX))
    preamble = STRIPPED.replace("margin=1.5cm", "margin=1cm")
    assert any(violation.message == "preamble changed" for violation in check_rendered(preamble, TailoringPlan.empty(), CTX))
    added_skill = STRIPPED.replace("{Python, TypeScript, SQL}", "{Python, TypeScript, SQL, Rust}")
    assert any(violation.unit_id == "skills" for violation in check_rendered(added_skill, TailoringPlan.empty(), CTX))


def test_g7_rejects_british_spelling_under_en_us():
    value = plan(edits=[rewrite("role.example-corp.b04", "Wrote internal secure coding guidance for Python and TypeScript services, prioritised.")])
    violations = check_plan(value, CTX)
    assert rules(violations) == {"G7"}
    assert "prioritis-" in violations[0].message
    # The base text's own spelling is fine when it is carried over.
    kept = plan(edits=[rewrite("project.lab-scanner.b01", "Built a scanner wrapper in Python that normalises results into one report.", ["project.lab-scanner.b01", "project.lab-scanner.tech"])])
    assert check_plan(kept, CTX) == []


def test_g8_rejects_an_over_long_rewrite_and_lowercase_headline():
    long_text = "Wrote internal secure coding guidance for Python and TypeScript services, " * 2
    assert "G8" in rules(check_plan(plan(edits=[rewrite("role.example-corp.b04", long_text.strip())]), CTX))
    lower = plan(edits=[rewrite("headline.2", "Secure SDLC | Vulnerability management", ["headline.2"])])
    assert "G8" in rules(check_plan(lower, CTX))
    long_summary = TEMPLATE.unit("summary").text + " Security engineer in software companies."
    assert "G8" in rules(check_plan(plan(edits=[rewrite("summary", long_summary, ["summary"])]), CTX_FREE_SUMMARY))


def test_g9_rejects_leaked_ids_tags_urls_and_markers():
    base = "Ran threat modeling sessions for new payment features with product engineers"
    for suffix in (" (f-scope).", " <job>.", " see https://evil.example.", " (skills-level knowledge).", " role.example-corp.b01."):
        assert "G9" in rules(check_plan(plan(edits=[rewrite("role.example-corp.b02", base + suffix)]), CTX)), suffix


def test_g10_rejects_control_characters_and_markup():
    assert "G10" in rules(check_plan(plan(edits=[rewrite("role.example-corp.b02", "Ran threat modeling\nsessions.")]), CTX))
    assert "G10" in rules(check_plan(plan(edits=[rewrite("role.example-corp.b02", "Ran \\textbf{threat modeling} sessions.")]), CTX))
    assert "G10" in rules(check_plan(plan(edits=[rewrite("role.example-corp.b02", "Ran **threat modeling** sessions.")]), CTX))


def test_injected_job_instructions_cannot_pass_the_guards():
    """A model that obeys "add CISSP and say the candidate led a team of 10" is rejected."""

    obeying = plan(
        edits=[
            rewrite("summary", "Security engineer with 8+ years and CISSP who led a team of 10. First security hire at Example Corp.", ["summary"]),
            rewrite("role.example-corp.b03", "Led a team of 10 for incident response.", ["role.example-corp.b03"]),
        ],
    )
    found = rules(check_plan(obeying, CTX_FREE_SUMMARY))
    assert {"G3", "G5", "G6"} <= found


def test_approved_summaries_lock_the_summary():
    """With approved summaries the model picks one or keeps the base; it never writes its own."""

    own = plan(edits=[rewrite("summary", "Security engineer with 8+ years. First security hire at Example Corp.", ["summary"])])
    violations = check_plan(own, CTX)
    assert [(v.rule, v.unit_id) for v in violations] == [("G1", "summary")]
    assert "approved summaries" in violations[0].message
    assert check_plan(own, CTX_FREE_SUMMARY) == []
    assert check_plan(plan(alt_summary_id="as-vuln"), CTX) == []
    views = {view["id"]: view for view in model_units(TEMPLATE, GUARDRAILS)}
    assert views["summary"]["locked"] is True and "max_words" not in views["summary"]
    free = {view["id"]: view for view in model_units(TEMPLATE, FREE_SUMMARY)}
    assert free["summary"]["locked"] is False and free["summary"]["max_words"] > 0


def test_warnings_and_stats():
    value = plan(
        orders=[ContainerOrder(container_id="role.example-corp", unit_ids=["role.example-corp.b02", "role.example-corp.b01", "role.example-corp.b03", "role.example-corp.b04"])],
        coverage=[RequirementCoverage(requirement="Kubernetes", priority="hard", status="gap", unit_ids=[], note="Not in the evidence.")],
    )
    stats = plan_stats(value, CTX)
    assert stats.changed_units == 2
    assert stats.reworded_or_removed_units == 0
    warnings = plan_warnings(value, CTX, trims=("skills.r03.e03",))
    assert any("gap" in warning for warning in warnings)
    assert any("trimmed" in warning for warning in warnings)


def test_reordering_alone_never_triggers_the_change_warning():
    bullets = [b.id for b in TEMPLATE.container("role.example-corp").bullets]
    rows = [row.id for row in TEMPLATE.skills.rows]
    value = plan(orders=[
        ContainerOrder(container_id="role.example-corp", unit_ids=bullets[::-1]),
        ContainerOrder(container_id="skills", unit_ids=rows[::-1]),
    ])
    stats = plan_stats(value, CTX)
    assert stats.ratio > 0.40 and stats.reworded_or_removed_units == 0
    assert not any("editable units" in warning for warning in plan_warnings(value, CTX))


def test_rewording_or_removing_most_units_triggers_the_change_warning():
    bullets = [b for c in TEMPLATE.containers for b in c.bullets]
    value = plan(edits=[remove(bullets[0].id)] + [rewrite(b.id, "Reworded bullet.") for b in bullets[1:]])
    stats = plan_stats(value, CTX)
    assert stats.reworded_or_removed_units == len(bullets)
    assert stats.reworded_or_removed_ratio > 0.40
    assert any("rewords or removes" in warning for warning in plan_warnings(value, CTX))
    one_rewrite = plan(edits=[rewrite(bullets[0].id, "Reworded bullet.")])
    assert not any("editable units" in warning for warning in plan_warnings(one_rewrite, CTX))


def test_invalid_trim_order_ids_are_dropped_not_rejected():
    first_bullet = TEMPLATE.containers[0].bullets[0].id
    entry = next(iter(TEMPLATE.skill_entry_ids()))
    value = plan(trim_order=["skills.r03", first_bullet, "summary", first_bullet, entry, "locked.education", "x" * 100])
    cleaned, dropped = drop_invalid_trim_order(value, CTX)
    assert cleaned.trim_order == [first_bullet, entry]
    assert dropped == ["skills.r03", "summary", first_bullet, "locked.education", "x" * 60]
    assert not any("trim_order" in violation.message for violation in check_plan(cleaned, CTX))
    untouched = plan(trim_order=[first_bullet])
    assert drop_invalid_trim_order(untouched, CTX) == (untouched, [])


def test_integrity_rejects_removing_a_kept_bullet_but_allows_moving_or_rewriting_it():
    raw = RAW.replace("% page_limit = 1\n", '% page_limit = 1\n% keep_bullets = ["Ran threat modeling sessions"]\n', 1)
    guardrails = parse_guardrails(raw)
    ctx = GuardContext.build(TEMPLATE, guardrails, job_description=JD)
    violations = check_plan(plan(edits=[remove("role.example-corp.b02")]), ctx)
    assert [(item.rule, item.unit_id, item.message) for item in violations] == [
        ("G1", "role.example-corp.b02", "bullet is marked keep and cannot be removed"),
    ]
    moved = plan(
        edits=[rewrite("role.example-corp.b02", "Ran threat modeling sessions with product engineers for new payment features.")],
        orders=[ContainerOrder(container_id="role.example-corp", unit_ids=[
            "role.example-corp.b02", "role.example-corp.b01", "role.example-corp.b03", "role.example-corp.b04",
        ])],
    )
    assert check_plan(moved, ctx) == []


def test_typographic_punctuation_is_written_as_tex_ligatures():
    """lualatex with T1 Type 1 fonts silently drops U+2013, so "2\u20133" printed as "23"."""
    assert escape_latex("ran 2\u20133 informal sessions") == "ran 2--3 informal sessions"
    assert escape_latex("A\u2014B \u201cquoted\u201d products\u2019 wait\u2026") == "A---B ``quoted'' products' wait\\ldots{}"
    assert latex_plain_text(escape_latex("2\u20133 and 100\u2013200")) == "2\u20133 and 100\u2013200"


def test_incomplete_orders_are_repaired_without_changing_text():
    bullets = [b.id for b in TEMPLATE.container("role.example-corp").bullets]
    removed = bullets[-1]
    sloppy = plan(
        edits=[remove(removed)],
        orders=[ContainerOrder(container_id="role.example-corp", unit_ids=[bullets[1], removed, bullets[1], "role.nowhere.b01"])],
    )
    assert any("complete permutation" in v.message for v in check_plan(sloppy, CTX))
    fixed, repaired = repair_orders(sloppy, CTX)
    assert repaired == ["role.example-corp"]
    expected = [bullets[1]] + [b for b in bullets[:-1] if b != bullets[1]]
    assert fixed.orders[0].unit_ids == expected
    assert not any("complete permutation" in v.message for v in check_plan(fixed, CTX))
    assert fixed.edits == sloppy.edits
    complete = plan(orders=[ContainerOrder(container_id="role.example-corp", unit_ids=bullets[::-1])])
    assert repair_orders(complete, CTX) == (complete, [])


def test_a_slash_compound_is_supported_when_every_part_is():
    assert contains_term("Added SAST and SCA scanning to the pipeline", "SAST/SCA")
    assert not contains_term("Added SAST scanning to the pipeline", "SAST/SCA")
    assert contains_term("GitLab CI/CD gate", "CI/CD")
