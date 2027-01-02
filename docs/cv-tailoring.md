# CV tailoring

[Project overview](../README.md) · [Security overview](security-threat-model.md) · [Document operations](cv-artifact-safety.md)

PairRole tailors the owner's base CV for one job at a time (`tailored_cv_v5`). The AI model never writes LaTeX. It returns a typed **tailoring plan**: which bullets to move, which units to rewrite and why, and how well the CV covers the job's requirements. Deterministic code checks the plan against the candidate's evidence and rules, then applies it to the owner's own template. Text outside the editable parts of the CV is copied byte for byte.

Truthfulness comes first. A plan that adds a number, tool, title or ownership claim that its cited evidence does not state is rejected, even if it would match the job better.

## Template contract (`pairrole-cv-template v1`)

A base CV that uses the PairRole macros (`\NameStyle`, `\roleblock`, `\projectblock` or `\skillrow`) must follow this contract exactly. Any other CV is read as a [common layout](#common-latex-layouts-common-latex-v1). There is no fallback that regenerates the whole document.

| Construct | Tailoring |
| --- | --- |
| Preamble (before `\begin{document}`) | Locked |
| `\NameStyle{…}` and the contact line in the `center` header | Locked |
| `\headline{…}` lines, consecutive, items separated by `\sep` | Locked unless listed in `editable_headline_lines`; an approved alternative headline can replace all lines |
| `\cvsection{TITLE}` headings and their order | Locked |
| The paragraph in the `SUMMARY` section | Editable (plain text plus simple inline formatting) |
| `\roleblock{title}{dates}{employer}{location}{note}` with an optional `\context{…}` | Locked; role order is locked |
| `\projectblock{name}{subtitle}{url}{link text}` with an optional `\techline{…}` | Locked |
| One `\begin{cvitems} \item … \end{cvitems}` list after each role or project | Bullets can be reordered, rewritten, removed, or added from the bullet bank; optional bullet limits cap how many each role or project shows |
| `\skillrow{Category}{entry, entry, …}` | Rows and entries can be reordered; entries are removed only to fit the page limit; never added |
| Any other section (certifications, education, languages, …) | Locked |

Units get deterministic ids: `headline.1`, `summary`, `role.<employer-slug>.b01`, `project.<name-slug>.b01`, `skills.r01` (entries `skills.r01.e01` for trimming), and `locked.*` for everything else. A second role at the same employer gets the suffix `-2`.

## Common LaTeX layouts (`common-latex v1`)

CVs without the PairRole macros are read deterministically (`matching/cv_common_latex.py`) into the same units, so the same guards, limits and renderer apply. Supported are `\section`/`\cvsection` CVs such as plain `article`, `moderncv`, `awesome-cv` and the common `\resumeSubheading` templates, with English or German section titles.

| Construct | Tailoring |
| --- | --- |
| `\item` lists and `\resumeItem{…}` runs under a role or project heading | Bullets can be reordered, rewritten, removed, or added from the bullet bank. The employer or project name comes from the heading (`\subsection`, `\cventry`, `\resumeSubheading`, or the text above the list) |
| One plain paragraph in a summary or profile section, or above the first section | Editable summary |
| `Category: entry, entry` lines in a skills section | Rows and entries can be reordered, in the CV's own markup. A list written as a sentence ("a, b, and c") moves only as a whole row |
| Preamble, header, headings, education, certifications, languages, references, and anything not recognized | Locked, copied byte for byte |

- Formatting inside a bullet is kept when the bullet is only moved. A rewritten bullet becomes plain text, except for bold opening words it still starts with.
- There are no headline lines in these CVs, so alternative headlines are skipped, and alternative summaries are skipped when no summary paragraph was found. Profile lists both.
- A CV with no bullet list under a role or project cannot be tailored. It still works for matching, and Profile says why. **What tailoring can change in this CV** on Profile shows what was recognized.

## Tailoring rules

The owner's tailoring rules are written as TOML in **Profile → CV tailoring rules** and stored in PairRole (`tailoring_rules`, one set per user), not in the CV file. They apply to whichever base CV is active, so a CV with no instructions in it can be uploaded and tailored. PairRole parses the rules deterministically, never with a model. The example below is synthetic:

```toml
version = 1
spelling = "en-US"          # or "en-GB"
page_limit = 1              # 1–4
editable_headline_lines = [2]
locked_text = ["First security hire at Example Corp."]
max_role_bullets = 5        # optional: most bullets any role shows
keep_bullets = ["Introduced SAST and SCA"]  # optional: each matches exactly one bullet, never removed

[[bullet_limit]]            # optional: overrides max_role_bullets for one role or project
role = "Example Corp"
max_bullets = 8

[[do_not_claim]]
id = "people-management"
claim = "People management or direct reports."
patterns = ['(?i)\bdirect reports?\b', '(?i)\b(led|managed) (a|the) team\b']
except_sections = []

[[fact]]                    # evidence the model may cite; need not appear in the CV
id = "f-scope"
role = "Example Corp"
text = "The scanning covers three teams with about 20 engineers."

[[bank]]                    # confirmed bullets left out of the base CV
id = "b-iam"
role = "Example Corp"       # must match exactly one role employer or project name
text = "Managed MFA and access reviews on owned security platforms."

[[alt_headline]]
id = "ah-product"
use_when = "Product security roles"
lines = ["SECURITY ENGINEER | PRODUCT SECURITY", "THREAT MODELING | SECURE SDLC"]

[[alt_summary]]
id = "as-vuln"
use_when = "Vulnerability management roles"
text = "… First security hire at Example Corp."
```

- **Validation on save.** Unknown keys, TOML errors, duplicate ids, values out of range and regexes that do not compile stop the save and list every problem; the previous rules stay in place. Leaving the editor empty and saving removes all rules.
- **Rules that do not fit the active CV are skipped, not fatal.** Rules outlive any one CV, so a bank bullet or `bullet_limit` whose `role` matches no single role or project, a `keep_bullets` entry that does not match exactly one bullet (or would keep more than the container's limit), an `editable_headline_lines` number the CV does not have, a `locked_text` entry missing from the CV, and an `except_sections` name the CV does not have are left out for that CV. A `do_not_claim` the CV already states is not applied in the sections that state it and still applies everywhere else. Profile lists every skipped rule under the rules, and each tailored CV records the rules it used and the ones it skipped (Checks tab).
- **Trust.** Only the owner can write the rules, in the app, so saving them is the confirmation. Each tailored CV stores the rules it was generated with; the rules' SHA-256 is part of the tailoring cache identity, so editing them never reuses an older CV.
- **Rules left in a CV file.** Base CVs used to carry the same TOML in a `% >>> pairrole-tailoring-guardrails v1` comment block. Tailoring ignores that block now. When the active CV still has one, Profile offers **Import rules from the CV file**; then remove the block from the file and upload it again. CVs tailored before the move are still explained with the block from their base CV.
- **Comment-only uploads.** The CV parser never sees comments. When a new upload's text, with comments removed, matches the active CV's and the active profile came from the same parser version, model and schema, the profile is copied to the new CV version instead of being parsed again. Parsing is not repeatable, so a fresh parse would change the profile slightly and mark every Fit rating as old. Any visible change, or anything that cannot be checked, parses as usual. Tailored CVs made from the old version are linked to the new one, so they stay on their job cards; after a visible change they stay with the old version and leave the cards.
- **Approved summaries.** When the rules have `[[alt_summary]]` entries, the summary is locked for the model: it sets `alt_summary_id` to the entry whose `use_when` fits the job best. A plan that keeps the base summary gets one retry asking it to choose; if the retry breaks a guard, the first plan is used. It never writes a summary of its own, because a free rewrite is where unsupported claims got in. Approved text is used verbatim and skips the text guards, so write each entry with the locked text and at about the base summary's length.
- **No rules.** Tailoring runs with defaults: no locked text, no do-not-claim rules, no bank or facts, no spelling rule, and the base CV's compiled page count as the page limit.
- **Privacy.** Every full-line comment and the text of every trailing comment is removed before the CV reaches the CV parser or the tailoring model, and before the tailored `.tex` is written. The model receives the rules only in its own `<guardrails>` input, without the regexes.

## Pipeline

1. Parse the comment-stripped base CV into units, load the owner's saved rules, and drop the ones this CV cannot use.
2. Send one request with `<cv_units>`, `<facts>`, `<bullet_bank>`, `<guardrails>`, `<candidate_profile>` and `<job>` (title and description only). The system prompt (`TAILORING_PLAN_PROMPT`) is profession-neutral; candidate-specific rules come only from guardrails.
3. Drop any `trim_order` ids the plan may not name (anything but bullets, inserted bank bullets and skill entries `skills.rNN.eNN`) and repeated ids. `trim_order` only ranks removal candidates, so this changes no text; the dropped ids are reported as `ignored_trim_order`. Then check the plan with guards G1–G10, render it, and check the rendered document.
4. If any guard fails, retry once. The retry sends the rejected plan and the violation list (rule, unit id, short message; never job-description text). A second failure saves nothing and writes private diagnostics.
5. Apply bullet limits. The model sees them in `<guardrails>` (`bullet_limits`, keyed by container id) and kept bullets as units with `"keep": true`, and is asked to remove the least relevant bullets itself, with reasons. A plan that passes every guard but leaves a container over its limit gets one retry with that as feedback, so the model chooses what to drop; if the retry breaks a guard, the first plan is used. Any bullets still over a limit are removed by code: first those named in `trim_order`, then from the bottom of the container's final order; kept bullets and bullets containing locked text are never removed, and bullets cited for hard or core requirements go last. A limit that cannot be met is reported as a warning.
6. Compile in the sandbox and read the page count from the TeX log. While the CV is over the page limit, remove the next unit in the plan's `trim_order`, up to six compiles. Trimming skips locked units, any unit whose removal would empty a role, project or skill row, units that contain locked text, kept bullets, and (while other candidates remain) units cited for hard or core requirements.
7. Save the PDF, the `.tex`, the accepted plan, the guard report and the coverage with a new tailored `cv_versions` row.

| Guard | Rejects |
| --- | --- |
| G1 Plan integrity | Unknown or duplicate ids; edits to locked units; removing a kept bullet; incomplete reorders; bank bullets in the wrong container; an alternative and an edit for the same headline or summary; any summary rewrite when guardrails list approved summaries; rewrites without evidence; empty roles or projects |
| G2 Locked content | Any change to the preamble or locked spans; skill categories changed or entries added; a `locked_text` string that is no longer present verbatim |
| G3 Numbers | A number (digits, ranges, `10+`, `%`, years or number words) that the cited evidence does not state |
| G4 Terms | Acronyms, product names and other term-like tokens that are not in the cited evidence; a term found only in the job description is always rejected |
| G5 Claim strength | Ownership or leadership verbs (`led`, `owned`, `managed`, `architected`, …) whose stem is not in the cited evidence |
| G6 Do-not-claim | Any guardrails pattern in new text, and in the final document outside `except_sections` |
| G7 Spelling | British spellings under `en-US` and American spellings under `en-GB`, unless the cited evidence uses the word |
| G8 Length | Bullets over the larger of 115% of their longest evidence or the original plus 20 characters; summaries over 110%; headline lines over 90 characters or no longer uppercase |
| G9 Leakage | Evidence-level wording, guardrail claim text, internal ids, input tag names, and URLs not in the base CV |
| G10 Text safety | Control characters, line breaks, LaTeX/Markdown/HTML markup and over-long fields |

Warnings do not block a result. They appear when the plan rewords or removes more than 40% of editable units (reordering and approved alternatives do not count; the report keeps the overall `changed_unit_ratio` as well), when a hard or core requirement is a gap, when bullets were removed for a bullet limit (or a limit could not be met), when a bullet cited for a hard or core requirement was removed for a limit, and when trimming was applied.

Approved alternatives and verbatim bank bullets are owner-written, so the evidence guards (G3–G5, G7–G10) do not apply to them. Do-not-claim rules and locked-content checks still do.

## Review

The CV diff view shows the model's reading of the role, every change with its before and after text, requirement and reason (including bullets removed by code for a bullet limit), the requirement coverage (`evidenced`, `surfaced`, `underemphasized` or `gap`), and the checks: guard results, page count, trims and the changed-unit ratio. Tailored CVs from `tailored_cv_v4` stay readable and downloadable with the text comparison only. They are never reused as v5 results.

## Limits

The guards limit what a misleading model or an injected job description can add to a CV. They do not prove that the base CV, facts or bank are true, and they cannot detect every paraphrase that changes a claim's meaning. Review each tailored CV before sending it.
