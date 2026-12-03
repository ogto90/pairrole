"""Template contract v1: comment stripping, parsing, and unit extraction (synthetic data only)."""

from pathlib import Path

import pytest

from matching.cv_template import (
    CVTemplateError,
    latex_plain_text,
    locked_skeleton,
    parse_cv_template,
    split_depth0,
    strip_latex_comments,
)
from matching.tailored_cv_diff import extract_cv_units

FIXTURE = Path(__file__).parent / "fixtures" / "cv_template_v1.tex"
RAW = FIXTURE.read_text(encoding="utf-8")
STRIPPED = strip_latex_comments(RAW)


def test_comment_stripping_removes_guardrails_and_private_notes():
    assert "pairrole-tailoring-guardrails" not in STRIPPED
    assert "private note" not in STRIPPED
    assert "trailing private note" not in STRIPPED
    assert not any(line.lstrip().startswith("%") for line in STRIPPED.splitlines())
    # A trailing comment keeps its % so TeX still swallows the line ending.
    assert "Example City} %\n" in STRIPPED
    assert r"\&" in STRIPPED


def test_comment_stripping_keeps_escaped_percent_and_is_idempotent():
    source = "50\\% of \\\\% gone\n  % full line\ntext\n"
    stripped = strip_latex_comments(source)
    assert stripped == "50\\% of \\\\%\ntext\n"
    assert strip_latex_comments(stripped) == stripped


def test_fixture_units_ids_locks_and_containers():
    template = parse_cv_template(STRIPPED)
    units = {unit.id: unit for unit in template.units}
    assert list(units) == [
        "locked.name", "headline.1", "headline.2", "locked.contact", "summary",
        "role.example-corp", "role.example-corp.context",
        "role.example-corp.b01", "role.example-corp.b02", "role.example-corp.b03", "role.example-corp.b04",
        "role.sample-systems-gmbh", "role.sample-systems-gmbh.b01", "role.sample-systems-gmbh.b02",
        "project.lab-scanner", "project.lab-scanner.tech", "project.lab-scanner.b01",
        "skills.r01", "skills.r02", "skills.r03",
        "locked.certifications", "locked.education", "locked.languages",
    ]
    assert units["headline.1"].text == "SECURITY ENGINEER | APPLICATION SECURITY"
    assert units["role.example-corp.b03"].text == (
        "Support incident response for production security alerts & triage of 1,450 findings."
    )
    assert "Jan 2021–Present" in units["role.example-corp"].text
    assert "promoted from Analyst" in units["role.example-corp"].text
    assert units["role.example-corp.b01"].container == "role.example-corp"
    assert units["skills.r01"].entries == ("Secure SDLC", "SAST", "SCA", "threat modeling", "DAST")
    locked = {unit.id for unit in template.units if unit.locked}
    assert {"locked.name", "locked.contact", "role.example-corp", "role.example-corp.context",
            "project.lab-scanner", "project.lab-scanner.tech", "locked.education"} <= locked
    assert {"summary", "role.example-corp.b01", "skills.r02"}.isdisjoint(locked)
    assert [container.id for container in template.containers] == [
        "role.example-corp", "role.sample-systems-gmbh", "project.lab-scanner",
    ]


def test_unit_ids_are_deterministic():
    first = [(unit.id, unit.start, unit.end) for unit in parse_cv_template(STRIPPED).units]
    assert first == [(unit.id, unit.start, unit.end) for unit in parse_cv_template(STRIPPED).units]


def test_duplicate_employers_get_suffixed_container_ids():
    source = STRIPPED.replace("{Sample Systems GmbH}", "{Example Corp}")
    ids = [container.id for container in parse_cv_template(source).containers]
    assert ids[:2] == ["role.example-corp", "role.example-corp-2"]


def test_plain_text_mappings():
    assert latex_plain_text(r"Jan 2021--Present") == "Jan 2021–Present"
    assert latex_plain_text(r"A \& B") == "A & B"
    assert latex_plain_text(r"SECURE SDLC\sep VULN") == "SECURE SDLC | VULN"
    assert latex_plain_text(r"\textbf{Bold} and \href{https://x.test}{link}") == "Bold and link"
    assert latex_plain_text(r"a\textasciitilde{}b \textbackslash{} 5\% \$ \_ \# \{x\}") == "a~b \\ 5% $ _ # {x}"
    assert latex_plain_text(r"text\vspace{4pt} more\\[2pt]end") == "text more end"


def test_skill_entries_split_only_at_depth_zero():
    assert split_depth0("A, B (x, y), {C, D}, E") == ["A", " B (x, y)", " {C, D}", " E"]


def test_template_rejects_comments_and_unsupported_constructs():
    with pytest.raises(CVTemplateError, match="strip LaTeX comments"):
        parse_cv_template(RAW)
    broken = STRIPPED.replace(
        "\\begin{cvitems}\n  \\item Ran DAST", "\\textbf{Loose text}\n\\begin{cvitems}\n  \\item Ran DAST"
    )
    with pytest.raises(CVTemplateError) as excinfo:
        parse_cv_template(broken)
    assert any("not followed by a \\begin{cvitems}" in problem for problem in excinfo.value.problems)
    nested = STRIPPED.replace("\\item Wrote internal", "\\item \\begin{tabular}{l}x\\end{tabular} Wrote internal")
    with pytest.raises(CVTemplateError, match="nested environment"):
        parse_cv_template(nested)
    no_summary = STRIPPED.replace("\\cvsection{SUMMARY}", "\\cvsection{PROFILE}")
    with pytest.raises(CVTemplateError, match="SUMMARY"):
        parse_cv_template(no_summary)
    fancy_summary = STRIPPED.replace("Security engineer with 8+", "\\mbox{Security} engineer with 8+")
    with pytest.raises(CVTemplateError, match=r"unsupported commands: \\mbox"):
        parse_cv_template(fancy_summary)


def test_legacy_layout_is_reported_as_unsupported_not_silently_tailored():
    legacy = (Path(__file__).parent / "fixtures" / "base_cv.tex").read_text(encoding="utf-8")
    with pytest.raises(CVTemplateError):
        parse_cv_template(strip_latex_comments(legacy))


def test_skeleton_ignores_editable_regions_only():
    template = parse_cv_template(STRIPPED)
    skeleton = locked_skeleton(template, headline_region_editable=False, editable_headlines={2})
    assert "SECURE SDLC" not in skeleton
    assert "SECURITY ENGINEER\\sep APPLICATION SECURITY" in skeleton
    assert "Introduced SAST" not in skeleton
    assert "\\roleblock{Security Engineer}" in skeleton
    assert "BSc Computer Science" in skeleton


def test_diff_extractor_understands_template_v1_constructs():
    units = extract_cv_units(STRIPPED)
    kinds = {(unit.kind, unit.text) for unit in units}
    assert ("headline", "SECURITY ENGINEER | APPLICATION SECURITY") in kinds
    assert ("context", "Software vendor, about 100 employees.") in kinds
    assert ("tech", "Python, SARIF, Docker") in kinds
    assert any(kind == "role" and "promoted from Analyst" in text for kind, text in kinds)
    assert any(kind == "project" and text.startswith("Lab Scanner") for kind, text in kinds)
    assert ("skill", "Tooling: GitHub Actions, OWASP ZAP, Docker") in kinds
