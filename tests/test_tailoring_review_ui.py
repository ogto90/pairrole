"""Review UI for v5 tailoring: Profile guardrails panel and the diff's plan view (synthetic data only)."""

from pathlib import Path

import ui.profile as profile_ui
from matching.tailored_cv_diff import describe_plan
from matching.tailoring_guardrails import parse_guardrails
from matching.tailoring_plan import (
    BankInsertion,
    ContainerOrder,
    RequirementCoverage,
    SkillRowChange,
    TailoringPlan,
    UnitEdit,
)
from tests.test_profile_page import FakeProfileClient
from ui.cv_diff import check_lines, coverage_rows
from ui.profile_data import tailoring_review

TEMPLATE_CV = (Path(__file__).parent / "fixtures" / "cv_template_v1.tex").read_text(encoding="utf-8")
SHA = parse_guardrails(TEMPLATE_CV).sha256()

PLAN = TailoringPlan.empty().model_copy(update={
    "target_role_reading": "Hands-on application security.",
    "alt_summary_id": "as-vuln",
    "edits": [
        UnitEdit(unit_id="headline.2", action="rewrite", new_text="THREAT MODELING | SECURE SDLC", evidence_ids=["headline.2", "skills.r01"], requirement="Threat modeling", reason="Leads with the core requirement."),
        UnitEdit(unit_id="role.sample-systems-gmbh.b02", action="remove", new_text=None, evidence_ids=[], requirement="Space", reason="Least relevant."),
    ],
    "insertions": [BankInsertion(bank_id="b-iam", container_id="role.example-corp", new_text=None, evidence_ids=["b-iam"], requirement="IAM", reason="Answers the IAM requirement.")],
    "orders": [ContainerOrder(container_id="role.example-corp", unit_ids=["role.example-corp.b02", "b-iam", "role.example-corp.b01", "role.example-corp.b03", "role.example-corp.b04"])],
    "skill_rows": [SkillRowChange(row_id="skills.r01", entries=["threat modeling", "Secure SDLC", "SAST", "SCA", "DAST"], reason="Threat modeling first.")],
    "coverage": [
        RequirementCoverage(requirement="Kubernetes security", priority="nice_to_have", status="gap", unit_ids=[], note=""),
        RequirementCoverage(requirement="Cloud security", priority="core", status="gap", unit_ids=[], note="Not in the evidence."),
        RequirementCoverage(requirement="Threat modeling", priority="hard", status="surfaced", unit_ids=["role.example-corp.b02"], note=""),
    ],
})


def test_describe_plan_lists_every_change_with_before_after_and_reason():
    changes = describe_plan(TEMPLATE_CV, PLAN.model_dump(mode="json"))
    by_kind = {change.kind: change for change in changes}
    assert set(by_kind) == {"alternative", "rewrite", "remove", "insert", "skills", "reorder"}
    rewrite = by_kind["rewrite"]
    assert rewrite.unit == "Headline line 2"
    assert rewrite.before == "SECURE SDLC | VULNERABILITY MANAGEMENT"
    assert rewrite.after == "THREAT MODELING | SECURE SDLC"
    assert rewrite.requirement == "Threat modeling" and rewrite.reason == "Leads with the core requirement."
    assert by_kind["remove"].unit == "Sample Systems GmbH · bullet 2" and by_kind["remove"].after == ""
    assert by_kind["insert"].after.startswith("Managed MFA")
    assert by_kind["alternative"].after.startswith("Security engineer focused on vulnerability management.")
    assert by_kind["skills"].before.startswith("Secure SDLC") and by_kind["skills"].after.startswith("threat modeling")
    assert by_kind["reorder"].after.splitlines()[1].startswith("Managed MFA")


def test_coverage_rows_put_hard_and_core_first_and_show_gaps_plainly():
    rows = coverage_rows([entry.model_dump(mode="json") for entry in PLAN.coverage])
    assert [row["Requirement"] for row in rows] == ["Threat modeling", "Cloud security", "Kubernetes security"]
    assert rows[1]["Status"] == "Gap" and rows[1]["Priority"] == "Core"
    assert rows[0]["Evidence"] == "role.example-corp.b02"


def test_check_lines_summarize_the_guard_report():
    lines = check_lines({
        "attempts": 2, "rejected_violations": [{"rule": "G5"}], "violations": [], "page_count": 1, "page_limit": 1,
        "changed_unit_ratio": 0.25, "changed_units": 4, "editable_units": 16, "trims": ["skills.r03.e03"],
        "guardrails_present": True,
    })
    assert lines[0] == "All guards passed (G1–G10)."
    assert "first plan was rejected (1 violation)" in lines[1]
    assert "Pages: 1 of 1 allowed." in lines
    assert "Changed units: 25% (4 of 16)." in lines
    assert "Trimmed to fit: skills.r03.e03." in lines
    assert lines[-1] == "Guardrails: owner-confirmed."


def test_tailoring_review_states():
    unconfirmed = tailoring_review(TEMPLATE_CV, {"tailoring_guardrails_sha256": SHA})
    assert unconfirmed["confirmed"] is False and unconfirmed["problems"] == []
    assert unconfirmed["counts"] == {"locked text": 1, "do-not-claim rule": 2, "fact": 2, "bank bullet": 2, "alternative": 2}
    confirmed = tailoring_review(TEMPLATE_CV, {"tailoring_guardrails_sha256": SHA, "tailoring_guardrails_confirmed_at": "2026-12-03"})
    assert confirmed["confirmed"] is True
    stale = tailoring_review(TEMPLATE_CV, {"tailoring_guardrails_sha256": "0" * 64, "tailoring_guardrails_confirmed_at": "2026-12-03"})
    assert stale["confirmed"] is False and "do not match this CV file" in stale["problems"][0]
    legacy = tailoring_review("\\documentclass{article}\\begin{document}x\\end{document}", {})
    assert legacy["contract_problems"]


def _fresh_context():
    from ui import profile_data

    profile_data._load_profile_context_cached.clear()


def _template_client(confirmed_at=None):
    client = FakeProfileClient()
    client.cvs[0].update({
        "file_path": "user-a/base/template.tex",
        "tailoring_guardrails_sha256": SHA,
        "tailoring_guardrails_confirmed_at": confirmed_at,
        "cv_template_contract": "pairrole-cv-template v1",
    })
    client.storage[("cv-artifacts", "user-a/base/template.tex")] = TEMPLATE_CV.encode()
    return client


def test_profile_panel_requires_confirmation_and_confirms_the_reviewed_hash():
    from streamlit.testing.v1 import AppTest

    _fresh_context()
    profile_ui._APPTEST_CLIENT = _template_client()
    app = AppTest.from_function(profile_ui._render_profile_app_test, default_timeout=10).run()
    assert not app.exception
    assert any("Tailoring is disabled until you confirm" in str(item.value) for item in app.warning)
    confirm = next(button for button in app.button if button.label == "Confirm guardrails")
    assert profile_ui._APPTEST_CLIENT.writes == []
    confirm.click().run()
    method, path, payload = profile_ui._APPTEST_CLIENT.writes[-1]
    assert method == "PATCH" and f"tailoring_guardrails_sha256=eq.{SHA}" in path
    assert set(payload) == {"tailoring_guardrails_confirmed_at"}
    # Confirmation is shown once, in the tailoring panel, not as an upload message.
    assert not any("Tailoring guardrails confirmed" in str(item.value) for item in app.success)


def test_profile_panel_counts_use_singular_and_plural():
    from streamlit.testing.v1 import AppTest

    _fresh_context()
    profile_ui._APPTEST_CLIENT = _template_client()
    app = AppTest.from_function(profile_ui._render_profile_app_test, default_timeout=10).run()
    caption = " ".join(str(item.value) for item in app.caption)
    assert "1 locked text ·" in caption and "2 do-not-claim rules" in caption and "2 facts" in caption


def test_profile_panel_shows_contract_errors_for_unsupported_cvs():
    from streamlit.testing.v1 import AppTest

    _fresh_context()
    profile_ui._APPTEST_CLIENT = FakeProfileClient()
    app = AppTest.from_function(profile_ui._render_profile_app_test, default_timeout=10).run()
    assert not app.exception
    assert any("does not follow the PairRole CV template" in str(item.value) for item in app.error)
    assert not any(button.label == "Confirm guardrails" for button in app.button)


_DIFF_CLIENT = None


def _render_diff_app_test():
    import tests.test_tailoring_review_ui as module
    import ui.cv_diff as cv_diff

    cv_diff.render_cv_diff(module._DIFF_CLIENT)


def test_diff_view_shows_role_reading_changes_coverage_and_checks(monkeypatch):
    from streamlit.testing.v1 import AppTest

    import tests.test_tailoring_review_ui as module
    from matching.cv_template import parse_cv_template, strip_latex_comments
    from matching.tailoring_render import render_plan
    from tests.test_tailored_cv_diff import FakeDiffClient

    guardrails = parse_guardrails(TEMPLATE_CV)
    template = parse_cv_template(strip_latex_comments(TEMPLATE_CV))
    plan = PLAN.model_copy(update={"edits": PLAN.edits[:1], "alt_summary_id": None})
    tailored_source = render_plan(plan, template, guardrails)

    class V5DiffClient(FakeDiffClient):
        def get_json(self, path):
            rows = super().get_json(path)
            if "/cv_versions?" in path and "id=eq.10" in path:
                rows[0].update({
                    "tailoring_plan": plan.model_dump(mode="json"),
                    "tailoring_coverage": [entry.model_dump(mode="json") for entry in plan.coverage],
                    "tailoring_report": {
                        "attempts": 1, "violations": [], "page_count": 1, "page_limit": 1,
                        "changed_unit_ratio": 0.2, "changed_units": 4, "editable_units": 20, "trims": [],
                        "guardrails_present": True, "warnings": ["1 hard or core requirement not supported by the evidence (gap)."],
                    },
                })
            return rows

        def download_storage_object(self, bucket, path):
            self.downloads.append((bucket, path))
            if path.endswith(".pdf"):
                return b"%PDF"
            return (tailored_source if "/tailored/" in path else TEMPLATE_CV).encode()

    monkeypatch.setattr("ui.cv_diff.compile_latex", lambda source, **kwargs: b"%PDF-fake")
    module._DIFF_CLIENT = V5DiffClient()
    app = AppTest.from_function(_render_diff_app_test, default_timeout=10)
    app.query_params["cv_version_id"] = "10"
    app.run()
    assert not app.exception
    markdown = " ".join(str(item.value) for item in app.markdown)
    assert "Role reading" in markdown and "Hands-on application security." in " ".join(str(item.value) for item in app.text) + markdown
    assert "Headline line 2" in markdown and "Leads with the core requirement." in markdown
    assert "ADDED FROM BANK" in markdown and "REORDERED" in markdown
    assert "All guards passed" in markdown and "Pages: 1 of 1 allowed." in markdown
    assert any("gap" in str(item.value) for item in app.warning)
    assert len(app.dataframe) == 1
    # Comments in the stored base never surface in the comparison.
    assert "pairrole-tailoring-guardrails" not in markdown and "private note" not in markdown


def test_bullet_limit_removals_appear_as_changes_and_checks():
    source = TEMPLATE_CV.replace(
        "% <<< pairrole-tailoring-guardrails",
        '%\n% [[bullet_limit]]\n% role = "Example Corp"\n% max_bullets = 3\n% <<< pairrole-tailoring-guardrails',
    )
    report = {"limit_trims": ["role.example-corp.b04", "b-iam"], "trims": []}
    changes = describe_plan(source, PLAN.model_dump(mode="json"), report)
    removals = [change for change in changes if change.kind == "remove" and change.requirement.startswith("Bullet limit")]
    assert [(change.unit, change.requirement) for change in removals] == [
        ("Example Corp · bullet 4", "Bullet limit (3)"),
        ("Example Corp · from bullet bank", "Bullet limit (3)"),
    ]
    assert removals[0].before.startswith("Wrote internal secure coding guidance") and removals[0].after == ""
    assert removals[1].before.startswith("Managed MFA")
    assert "Removed for bullet limits: role.example-corp.b04, b-iam." in check_lines(report)
    assert not any(change.requirement.startswith("Bullet limit") for change in describe_plan(source, PLAN.model_dump(mode="json")))
