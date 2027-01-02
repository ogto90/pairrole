"""Common LaTeX CV layouts read into tailoring units (synthetic CVs only)."""

import pytest

from matching.cv_common_latex import COMMON_LATEX_CONTRACT
from matching.cv_template import CVTemplateError, parse_cv_template, strip_latex_comments
from matching.tailoring_guardrails import TailoringGuardrails, applicable_guardrails
from matching.tailoring_guards import GuardContext, check_rendered
from matching.tailoring_plan import ContainerOrder, SkillRowChange, TailoringPlan, UnitEdit
from matching.tailoring_render import render_plan
from ui.profile_data import rules_review, tailoring_setup

ARTICLE = r"""\documentclass{article}
\begin{document}
\begin{center}{\Large Sam Example}\\ sam@example.com\end{center}
\section*{Summary}
Engineer who builds internal tools and keeps them running for small teams.\par
\section*{Experience}
\subsection*{Example Corp — Vienna}
\textbf{Engineer | 2020 -- 2024}\par
\begin{itemize}
  \item \textbf{Deployments:} automated releases for three services.
  \item Wrote runbooks for the on-call rotation.
  \item Reduced build time with caching.
\end{itemize}
\section*{Projects}
\textbf{Lab Scanner — open source}\par
\begin{itemize}
  \item Built a scanner in Python.
\end{itemize}
\section*{Skills}
\begin{itemize}
  \item \textbf{Languages:} Python, Go, SQL.
  \item \textbf{Practices:} testing, reviews, and mentoring.
\end{itemize}
\section*{Education}
\begin{itemize}
  \item BSc, Example University
\end{itemize}
\end{document}
"""

MODERNCV = r"""\documentclass{moderncv}
\moderncvstyle{classic}
\name{Sam}{Example}
\begin{document}
\makecvtitle
\small{Engineer who builds internal tools and keeps them running for small teams in two countries.}
\section{Core Competencies}
\cvitem{Languages}{Python, Go, SQL}
\cvitem{Tools}{Docker, Git}
\section{Experience}
\begin{itemize}
\item{\cventry{2022--2024}{Engineer}{Example Corp}{Vienna}{}{\vspace{1pt}
\begin{itemize}
  \item Automated releases for three services.
  \item Wrote runbooks for the on-call rotation.
\end{itemize}}}
\item{\cventry{2019--2022}{Analyst}{Sample GmbH}{Graz}{}{
\begin{itemize}
  \item Reviewed alerts every day.
\end{itemize}}}
\end{itemize}
\section{Languages}
\cvitem{English}{Fluent}
\end{document}
"""

RESUME_MACROS = r"""\documentclass{article}
\newcommand{\resumeItem}[1]{\item\small{{#1 \vspace{-2pt}}}}
\newcommand{\resumeSubheading}[4]{\item \textbf{#1} #2 \textit{#3} #4}
\newcommand{\resumeItemListStart}{\begin{itemize}}
\newcommand{\resumeItemListEnd}{\end{itemize}}
\begin{document}
\section{Experience}
\begin{itemize}
\resumeSubheading{Engineer}{2020 -- 2024}{Example Corp}{Vienna}
\resumeItemListStart
\resumeItem{Automated releases for \textbf{three} services.}
\resumeItem{Wrote runbooks for the on-call rotation.}
\resumeItemListEnd
\end{itemize}
\section{Technical Skills}
\begin{itemize}
\small{\item{
\textbf{Languages}{: Python, Go, SQL} \\
\textbf{Tools}{: Docker, Git}
}}
\end{itemize}
\end{document}
"""

LAYOUTS = {"article": ARTICLE, "moderncv": MODERNCV, "resume": RESUME_MACROS}


def read(source):
    return parse_cv_template(strip_latex_comments(source))


def context(template, guardrails=None):
    return GuardContext.build(template, guardrails or TailoringGuardrails.defaults(), job_description="")


def render(template, **changes):
    plan = TailoringPlan.empty().model_copy(update=changes)
    guardrails = TailoringGuardrails.defaults()
    rendered = render_plan(plan, template, guardrails)
    assert check_rendered(rendered, plan, context(template)) == []
    return rendered


def edit(unit_id, action, text=None):
    return UnitEdit(unit_id=unit_id, action=action, new_text=text, evidence_ids=[], requirement="", reason="")


def order(container_id, unit_ids):
    return ContainerOrder(container_id=container_id, unit_ids=unit_ids)


def row(row_id, entries):
    return SkillRowChange(row_id=row_id, entries=entries, reason="")


@pytest.mark.parametrize(("name", "containers", "summary", "rows"), [
    ("article", {"role.example-corp": 3, "project.lab-scanner": 1}, True,
     [("Python", "Go", "SQL"), ("testing, reviews, and mentoring",)]),
    ("moderncv", {"role.example-corp": 2, "role.sample-gmbh": 1}, True, [("Python", "Go", "SQL"), ("Docker", "Git")]),
    ("resume", {"role.example-corp": 2}, False, [("Python", "Go", "SQL"), ("Docker", "Git")]),
])
def test_layout_is_read_into_units(name, containers, summary, rows):
    template = read(LAYOUTS[name])
    assert template.contract == COMMON_LATEX_CONTRACT
    assert {item.id: len(item.bullets) for item in template.containers} == containers
    assert bool(template.summary_span) is summary
    assert template.skills and [item.entries for item in template.skills.rows] == rows
    assert template.headlines == ()


@pytest.mark.parametrize("name", LAYOUTS)
def test_empty_plan_returns_the_base_exactly(name):
    template = read(LAYOUTS[name])
    assert render(template) == template.source


@pytest.mark.parametrize("name", LAYOUTS)
def test_rewrite_reorder_remove_and_skill_order_keep_everything_else(name):
    template = read(LAYOUTS[name])
    role = template.containers[0]
    first, second = role.bullets[0].id, role.bullets[1].id
    rest = [bullet.id for bullet in role.bullets[2:]]
    skills = template.skills
    rendered = render(
        template,
        edits=[edit(second, "rewrite", "Wrote runbooks & drills for 100% of on-call.")],
        orders=[order(role.id, [second, first, *rest]), order("skills", ["skills.r02", "skills.r01"])],
        skill_rows=[row("skills.r01", ["SQL", "Python", "Go"])],
    )
    result = read(rendered)
    assert [unit.text for unit in result.units if unit.container == role.id and unit.kind == "bullet"][:2] == [
        "Wrote runbooks & drills for 100% of on-call.", template.unit(first).text,
    ]
    assert r"runbooks \& drills for 100\% of" in rendered
    assert result.skills.rows[1].entries == ("SQL", "Python", "Go")
    assert result.skills.rows[0].entries == skills.rows[1].entries
    removed = render(template, edits=[edit(first, "remove")])
    assert len(read(removed).containers[0].bullets) == len(role.bullets) - 1


def test_bold_opening_words_survive_a_rewrite_that_keeps_them():
    template = read(ARTICLE)
    bullet = template.containers[0].bullets[0].id
    assert r"\item \textbf{Deployments:} automated 3 releases." in render(
        template, edits=[edit(bullet, "rewrite", "Deployments: automated 3 releases.")])
    assert r"\item Automated 3 releases." in render(template, edits=[edit(bullet, "rewrite", "Automated 3 releases.")])


def test_rewrite_starting_with_a_bracket_is_not_an_item_label():
    template = read(ARTICLE)
    rendered = render(template, edits=[edit(template.containers[0].bullets[1].id, "rewrite", "[Internal] runbooks")])
    assert r"\item {[}Internal] runbooks" in rendered


def test_summary_is_replaced_inside_its_own_markup():
    text = "Engineer who keeps release tooling for small teams simple, tested and easy to run."
    assert f"\\small{{{text}}}" in render(read(MODERNCV), edits=[edit("summary", "rewrite", text)])
    assert f"{text}\\par" in render(read(ARTICLE), edits=[edit("summary", "rewrite", text)])


def test_header_summary_is_recognized_by_its_prose_not_its_punctuation():
    text = "Engineer who keeps release tooling simple for small teams and cut build time by 60%."
    assert "60\\%." in render(read(MODERNCV), edits=[edit("summary", "rewrite", text)])
    contact = MODERNCV.replace(
        "Engineer who builds internal tools and keeps them running for small teams in two countries.",
        "Example Street 12, 1010 Vienna, Austria, Phone 0123 456, Austrian Citizen, Driving Licence B, Born 1990",
    )
    assert read(contact).summary_span is None


def test_nested_role_lists_under_plain_bold_headings_are_read():
    source = ARTICLE.replace("\\subsection*{Example Corp — Vienna}\n\\textbf{Engineer | 2020 -- 2024}\\par\n",
                             "\\begin{itemize}\n\\item \\textbf{Example Corp} \\hfill 2020 -- 2024\n").replace(
        "\\end{itemize}\n\\section*{Projects}", "\\end{itemize}\n\\end{itemize}\n\\section*{Projects}")
    assert {item.id: len(item.bullets) for item in read(source).containers} == {"role.example-corp": 3, "project.lab-scanner": 1}


def test_changed_locked_text_is_caught():
    template = read(ARTICLE)
    plan = TailoringPlan.empty()
    for old, new in (("Example University", "Other University"), ("2020 -- 2024", "2018 -- 2024"), ("SQL.", "SQL, Rust.")):
        assert check_rendered(template.source.replace(old, new), plan, context(template))


def test_nested_points_stay_with_their_bullet_section():
    nested = ARTICLE.replace(
        "  \\item Reduced build time with caching.\n",
        "  \\item Reduced build time:\n  \\begin{itemize}\n    \\item caching\n  \\end{itemize}\n",
    )
    template = read(nested)
    assert "role.example-corp" not in {item.id for item in template.containers}
    assert render(template) == template.source


def test_entry_ending_in_a_period_keeps_the_row_whole():
    rows = read(ARTICLE.replace("Python, Go, SQL.", "Python, Go, etc.")).skills.rows
    assert rows[0].entries == ("Python, Go, etc.",)


@pytest.mark.parametrize(("source", "reason"), [
    (r"\documentclass{article}\begin{document}Plain text only\end{document}", "headings were found"),
    (r"\documentclass{article}\begin{document}\section{Experience}Worked at places.\end{document}", "no bullet lists"),
    (r"\documentclass{article}\begin{document}\section{Education}\begin{itemize}\item BSc\end{itemize}\end{document}", "no bullet lists"),
    (ARTICLE.replace("\\section*{Projects}", "\\iffalse hidden \\fi\\section*{Projects}"), "iffalse"),
])
def test_layouts_that_cannot_be_tailored_say_why(source, reason):
    with pytest.raises(CVTemplateError, match=reason):
        read(source)
    setup = tailoring_setup(source)
    assert setup["contract"] is None and reason in " ".join(setup["contract_problems"])


def test_pairrole_macros_still_use_the_strict_contract():
    with pytest.raises(CVTemplateError, match="cvsection"):
        read(ARTICLE.replace("\\section*{Skills}", "\\section*{Skills}\\skillrow{A}{b}"))


def test_alternatives_without_a_place_in_the_cv_are_skipped_with_a_note():
    rules = TailoringGuardrails.model_validate({
        "version": 1, "spelling": "en-US", "page_limit": 1,
        "alt_headline": [{"id": "ah-a", "use_when": "Tools roles", "lines": ["ENGINEER"]}],
        "alt_summary": [{"id": "as-a", "use_when": "Tools roles", "text": "Engineer who builds internal tools."}],
    })
    applied, notes = applicable_guardrails(rules, read(RESUME_MACROS))
    assert applied.alt_headline == [] and applied.alt_summary == [] and len(notes) == 2
    applied, notes = applicable_guardrails(rules, read(ARTICLE))
    assert [item.id for item in applied.alt_summary] == ["as-a"] and len(notes) == 1


def test_claim_the_cv_states_in_one_section_stays_forbidden_in_the_others():
    rules = TailoringGuardrails.model_validate({
        "version": 1, "spelling": "en-US", "page_limit": 1,
        "do_not_claim": [{"id": "scanner", "claim": "Professional scanner work.", "patterns": ["(?i)scanner"], "except_sections": ["SIDE PROJECTS"]}],
    })
    template = read(ARTICLE)
    applied, notes = applicable_guardrails(rules, template)
    assert applied.do_not_claim[0].except_sections == ["Projects"] and len(notes) == 2
    bullet = template.containers[0].bullets[1].id
    plan = TailoringPlan.empty().model_copy(update={"edits": [edit(bullet, "rewrite", "Ran a scanner for the on-call rotation.")]})
    violations = check_rendered(render_plan(plan, template, applied), plan, context(template, applied))
    assert [item.rule for item in violations] == ["G6"]


def test_profile_shows_what_was_recognized():
    assert tailoring_setup(ARTICLE) == {"contract": COMMON_LATEX_CONTRACT, "contract_problems": []}
    layout = rules_review(ARTICLE, None)["layout"]
    assert layout["editable"][:3] == ["Summary", "Example Corp: 3 bullets", "Lab Scanner: 1 bullet"]
    assert layout["locked"] == ["Education"]
