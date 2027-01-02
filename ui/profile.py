"""Dark, user-scoped Profile page for CV evidence and discovery preferences."""

from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial

import streamlit as st

from matching.candidate_profile import CandidateProfile
from matching.candidate_profile_persistence import PersistenceError, SupabaseRestClient
from matching.cv_parser import parse_candidate_profile
from matching.domains.cybersecurity import CYBERSECURITY_DOMAIN
from matching.search_profile import SearchProfile
from matching.tailored_cv import TailoredCVError, compile_latex
from matching.tailoring_guardrails import GuardrailsError
from matching.tailoring_rules import load_tailoring_rules, save_tailoring_rules
from ui.css import inject_css

from .errors import user_facing_error
from .page_loading import store_page_data
from .profile_data import (
    EMPLOYMENT_TYPES,
    SENIORITY,
    base_cv_source_filename,
    load_profile_context,
    parse_line_values,
    rules_review,
    save_and_parse_base_cv,
    save_job_preferences,
    search_profile_model,
    validate_latex_upload,
)


def _parse_uploaded_cv(latex_text: str, cv_version_id: int) -> CandidateProfile:
    """Parse an uploaded CV with the same domain normalization replay uses."""

    return parse_candidate_profile(latex_text, cv_version_id, domain_rules=CYBERSECURITY_DOMAIN)


_APPTEST_CLIENT = None
_APPTEST_PAGE_KEY = None

# Parsing calls OpenAI and can take minutes, so it runs here instead of on the
# session's script thread, which would freeze the page until it returned.
_CV_PARSE_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="cv-parse")
_CV_PARSE_TASK = "profile_cv_parse_task"


def _render_profile_app_test() -> None:
    """Named entry point used only by Streamlit's offline AppTest harness."""
    import ui.profile as profile_ui

    profile_ui.render_profile(profile_ui._APPTEST_CLIENT, user_id="user-a", page_key=profile_ui._APPTEST_PAGE_KEY)


def _style() -> None:
    inject_css("profile.css")


def candidate_preview_data(profile: CandidateProfile) -> dict[str, object]:
    """Expose only human-facing facts, never evidence levels or provenance metadata."""
    ordered = sorted(profile.capabilities, key=lambda item: (-int(item.evidence_level), item.normalized_name.casefold()))
    names = list(dict.fromkeys(_display_capability(item.normalized_name) for item in ordered if int(item.evidence_level) > 0))[:7]
    return {
        "current_role": profile.current_role,
        "experience": (
            f"{years:g} year{'' if years == 1 else 's'}"
            if (years := profile.total_professional_experience_years) is not None else None
        ),
        "key_areas": names,
        "certifications": [item.name for item in profile.certifications],
    }


def _display_capability(value: str) -> str:
    displayed = value.title()
    for acronym in ("Sast", "Sca", "Dast", "Aws", "Iam", "Api", "Ci/Cd", "Iso"):
        displayed = displayed.replace(acronym, acronym.upper())
    return displayed


def _candidate_preview(profile: CandidateProfile | None) -> None:
    st.subheader("Candidate profile")
    if profile is None:
        st.info("Candidate profile needs generation.")
        return
    preview = candidate_preview_data(profile)
    left, right = st.columns(2)
    with left:
        st.markdown("**Current role**")
        st.write(preview["current_role"])
        if preview["experience"]:
            st.markdown("**Experience**")
            st.write(preview["experience"])
    with right:
        st.markdown("**Key areas**")
        st.write(" · ".join(preview["key_areas"]) if preview["key_areas"] else "No capabilities recorded")
        st.markdown("**Certifications**")
        st.write(", ".join(preview["certifications"]) or "None recorded")


_RULES_PLACEHOLDER = """version = 1
spelling = "en-US"
page_limit = 2
max_role_bullets = 5
locked_text = ["A sentence that must stay exactly as written."]

[[do_not_claim]]
id = "no-team-lead"
claim = "Never call the candidate a team lead."
patterns = ["(?i)team lead"]

[[fact]]
id = "f-example"
text = "A true detail the CV does not show yet."

[[alt_summary]]
id = "s-example"
use_when = "Roles this summary fits best"
text = "An approved summary, used word for word."
"""
_RULES_STATE = "profile_tailoring_rules"


def _save_rules(client: SupabaseRestClient, user_id: str, toml: str) -> bool:
    """Store the rules, or show every problem and keep the old ones."""

    try:
        save_tailoring_rules(client, user_id=user_id, toml=toml)
    except GuardrailsError as exc:
        st.error("The rules were not saved:")
        for problem in exc.problems:
            st.markdown(f"- {problem}")
        return False
    except (ValueError, PersistenceError) as exc:
        st.error(f"The rules were not saved: {exc}")
        return False
    st.session_state.pop(_RULES_STATE, None)
    return True


def _render_tailoring_rules(client: SupabaseRestClient, user_id: str, cv: dict) -> None:
    """The owner's tailoring rules, stored in PairRole and checked against the active CV."""

    st.markdown("**CV tailoring rules**")
    st.caption(
        "Rules apply to whichever base CV is active and are stored in PairRole, not in the CV file. "
        "Rules that do not fit the active CV are skipped and listed here."
    )
    state = st.session_state.get(_RULES_STATE)
    if state is None or state.get("cv_id") != cv["id"]:
        try:
            source = client.download_storage_object(cv["storage_bucket"], cv["file_path"]).decode("utf-8")
            saved = load_tailoring_rules(client, user_id=user_id)
        except (PersistenceError, UnicodeDecodeError) as exc:
            st.error(f"The tailoring rules could not be loaded: {exc}")
            return
        state = {"cv_id": cv["id"], "saved": saved, "review": rules_review(source, saved)}
        st.session_state[_RULES_STATE] = state
    saved, review = state["saved"], state["review"]
    guardrails = review["guardrails"]

    if review["contract_problems"]:
        st.error(
            "PairRole cannot tailor this CV's layout. Matching still works. "
            "To tailor it, fix this and upload it again:"
        )
        for problem in review["contract_problems"]:
            st.text(f"• {problem}")
    if layout := review["layout"]:
        with st.expander("What tailoring can change in this CV"):
            for line in layout["editable"]:
                st.text(f"• {line}")
            if layout["locked"]:
                st.caption("Never changed: " + ", ".join(layout["locked"]))
    legacy = review["legacy_block"]
    if legacy is not None:
        if saved is not None and saved.toml.strip() == legacy.strip():
            st.info("The CV file still contains the rules block you imported. Tailoring ignores it; remove it from the file and upload the CV again.")
        else:
            st.warning(
                "The CV file contains a tailoring rules block in its comments. Tailoring ignores it. "
                "Import it to use these rules"
                + (", replacing the rules saved now" if saved is not None else "")
                + ", then remove it from the file and upload the CV again."
            )
            if st.button("Import rules from the CV file", key=f"import_rules_{cv['id']}") and _save_rules(client, user_id, legacy):
                st.rerun(scope="app")
    if guardrails is None:
        st.info(
            "No tailoring rules saved. Tailoring runs with defaults: no locked text, no do-not-claim rules, "
            "no facts or bullet bank, the current page count as the page limit, and no spelling rule."
        )
    else:
        counts = review["counts"]
        st.caption(
            f"Page limit {guardrails.page_limit or 'from the CV'} · spelling {guardrails.spelling or 'not set'} · "
            + " · ".join(f"{value} {name if value == 1 else name + 's'}" for name, value in counts.items())
        )
        if review["skipped"]:
            st.warning("Skipped for this CV:\n" + "\n".join(f"- {note}" for note in review["skipped"]))
        for warning in review["warnings"]:
            st.warning(warning)
        with st.expander("Review tailoring rules"):
            if guardrails.editable_headline_lines:
                st.markdown("**Editable headline lines:** " + ", ".join(str(line) for line in guardrails.editable_headline_lines))
            limits = [f"{item.role}: {item.max_bullets}" for item in guardrails.bullet_limit]
            if guardrails.max_role_bullets is not None:
                limits.insert(0, f"every role: {guardrails.max_role_bullets}")
            if limits:
                st.markdown("**Most bullets shown:** " + " · ".join(limits))
            sections = (
                ("Locked text (kept exactly)", [f"“{text}”" for text in guardrails.locked_text]),
                ("Never claim", [f"{item.claim} ({item.id})" + (f" — allowed in {', '.join(item.except_sections)}" if item.except_sections else "") for item in guardrails.do_not_claim]),
                ("Facts", [f"{item.text} ({item.id}{', ' + item.role if item.role else ''})" for item in guardrails.fact]),
                ("Bullet bank", [f"{item.text} ({item.id}, {item.role})" for item in guardrails.bank]),
                ("Always kept bullets", [f"“{text}”" for text in guardrails.keep_bullets]),
                ("Alternative headlines", [f"{' / '.join(item.lines)} — use when: {item.use_when} ({item.id})" for item in guardrails.alt_headline]),
                ("Alternative summaries", [f"{item.text} — use when: {item.use_when} ({item.id})" for item in guardrails.alt_summary]),
            )
            for title, items in sections:
                if items:
                    st.markdown(f"**{title}**")
                    for item in items:
                        st.text(f"• {item}")
    with st.expander("Edit tailoring rules", expanded=guardrails is None and legacy is None):
        st.caption("TOML; the format is described in docs/cv-tailoring.md. Leave it empty and save to remove all rules.")
        text = st.text_area(
            "Tailoring rules", value=saved.toml if saved else "", height=420,
            placeholder=_RULES_PLACEHOLDER, key=f"tailoring_rules_text_{saved.updated_at if saved else 'none'}",
            label_visibility="collapsed",
        )
        if st.button("Save rules", type="primary", key="save_tailoring_rules") and _save_rules(client, user_id, text):
            st.session_state["profile_rules_flash"] = "Tailoring rules saved" if text.strip() else "Tailoring rules removed"
            st.rerun(scope="app")
    if flash := st.session_state.pop("profile_rules_flash", None):
        st.success(flash)


def _render_cv_replacement(client: SupabaseRestClient, user_id: str, cv: dict | None, page_key: tuple | None) -> None:
    if flash := st.session_state.pop("profile_cv_flash", None):
        st.success(flash)
    if error := st.session_state.pop("profile_cv_error", None):
        st.error(error)
    task = st.session_state.get(_CV_PARSE_TASK)
    if task is not None and task["user_id"] != user_id:
        task = None
    # A new key after each successful replace clears the uploader, so the
    # same file can't be saved and parsed (and charged) a second time.
    upload_nonce = st.session_state.get("profile_cv_upload_nonce", 0)
    upload = st.file_uploader("LaTeX CV", type=["tex"], key=f"profile_cv_upload_{upload_nonce}", disabled=task is not None)
    if task is not None:
        _poll_cv_parse(client, user_id, page_key)
        return
    valid_source = None
    if upload is not None:
        try:
            valid_source = validate_latex_upload(upload.name, upload.getvalue())
        except ValueError as exc:
            st.error(str(exc))
        else:
            st.success("LaTeX structure validated. Current CV stays active until parsing succeeds.")
    if st.button("Save & Parse", type="primary", disabled=valid_source is None, key="profile_save_parse") and upload is not None:
        st.session_state[_CV_PARSE_TASK] = {
            "user_id": user_id,
            "old_cv_id": cv["id"] if cv else None,
            "started_at": time.monotonic(),
            "future": _CV_PARSE_EXECUTOR.submit(
                save_and_parse_base_cv,
                client, user_id=user_id, filename=upload.name, data=upload.getvalue(),
                parser=_parse_uploaded_cv, model=os.getenv("OPENAI_MODEL", "gpt-6-luna"),
            ),
        }
        st.rerun(scope="fragment")


@st.fragment(run_every="1s")
def _poll_cv_parse(client: SupabaseRestClient, user_id: str, page_key: tuple | None) -> None:
    task = st.session_state.get(_CV_PARSE_TASK)
    if task is None:
        return
    future = task["future"]
    if not future.done():
        elapsed = int(time.monotonic() - task["started_at"])
        minutes, seconds = divmod(elapsed, 60)
        st.info(
            f"Parsing CV and preparing the new profile… {f'{minutes}m {seconds:02d}s' if minutes else f'{seconds}s'}  \n"
            "The current CV stays active until this finishes. You can leave this page; the parse keeps running."
        )
        return
    st.session_state.pop(_CV_PARSE_TASK, None)
    if (exc := future.exception()) is not None:
        st.session_state["profile_cv_error"] = (
            f"CV replacement failed. The previous active CV and profile were preserved. {user_facing_error(exc)}"
        )
    else:
        if task["old_cv_id"] is not None:
            st.session_state.pop(f"profile_base_pdf_{task['old_cv_id']}", None)
        result = future.result()
        flash = (
            "CV updated. Its visible text is unchanged, so the CandidateProfile and Fit ratings were kept"
            if result.get("profile_reused") else "CV and CandidateProfile updated"
        )
        if result.get("tailored_cvs_carried") is False:
            flash += ". Existing tailored CVs could not be moved to the new version, so job cards no longer show them"
        st.session_state["profile_cv_flash"] = flash
        st.session_state["profile_cv_upload_nonce"] = st.session_state.get("profile_cv_upload_nonce", 0) + 1
        if page_key is not None:
            # The save advanced the data revision. Hand the app the fresh
            # context now, or the next app run would show a loading notice.
            from matching.candidate_profile_persistence import supabase_data_revision

            revision = supabase_data_revision()
            try:
                store_page_data(page_key, revision, load_profile_context(client, user_id))
            except (PersistenceError, ValueError):
                pass  # The app's own loader retries and reports it.
    # The summary and CV panels sit outside this fragment.
    st.rerun(scope="app")


def _render_preferences(client: SupabaseRestClient, user_id: str, row: dict | None) -> None:
    st.subheader("Job Preferences")
    st.caption("Preferences guide discovery; they do not alter factual profile evidence or AI Fit.")
    profile = search_profile_model(row) if row else SearchProfile(name="Job preferences")
    accepted_jobs = list(dict.fromkeys(profile.accepted_employment_types + profile.employment_types))
    seniority_options = list(dict.fromkeys((*SENIORITY, *profile.target_seniority, *profile.accepted_seniority, *profile.excluded_seniority)))
    employment_options = list(dict.fromkeys((*EMPLOYMENT_TYPES, *accepted_jobs, *profile.excluded_employment_types)))

    with st.form("profile-preferences-form"):
        left, middle, right = st.columns(3)
        with left:
            st.markdown("**Roles**")
            titles = st.text_area("Target job titles", "\n".join(profile.target_titles), height=90)
            terms = st.text_area("Related terms", "\n".join(profile.target_terms), height=90)
            excluded_titles = st.text_area("Excluded job titles", "\n".join(dict.fromkeys(profile.excluded_titles + profile.excluded_title_patterns)), height=80)
            excluded_terms = st.text_area("Excluded terms", "\n".join(profile.excluded_terms), height=80)
        with middle:
            st.markdown("**Seniority & employment**")
            target_seniority = st.multiselect("Target seniority", seniority_options, default=profile.target_seniority)
            accepted_seniority = st.multiselect("Also consider", seniority_options, default=profile.accepted_seniority)
            excluded_seniority = st.multiselect("Exclude seniority", seniority_options, default=profile.excluded_seniority)
            accepted_employment = st.multiselect("Employment types accepted", employment_options, default=accepted_jobs, format_func=lambda value: value.replace("_", " ").title())
            excluded_employment = st.multiselect("Employment types excluded", employment_options, default=profile.excluded_employment_types, format_func=lambda value: value.replace("_", " ").title())
        with right:
            st.markdown("**Location**")
            allowed_regions = st.text_area("Allowed regions", "\n".join(profile.allowed_regions), height=80, placeholder="Europe\nEU / EEA\nWorldwide")
            allowed_countries = st.text_area("Allowed countries", "\n".join(profile.allowed_countries), height=70, placeholder="Austria\nGermany")
            locations = st.text_area("Specific locations", "\n".join(profile.locations), height=70, placeholder="Vienna\nBerlin")
            excluded_regions = st.text_area("Excluded regions", "\n".join(profile.excluded_regions), height=70)
            excluded_countries = st.text_area("Excluded countries", "\n".join(profile.excluded_countries), height=70)
        submitted = st.form_submit_button("Save job preferences", type="primary")
    # Shown after the post-save rerun; showing it before the rerun would vanish at once.
    if flash := st.session_state.pop("profile_preferences_flash", None):
        st.success(flash)
    if not submitted:
        return

    overlap = set(accepted_employment) & set(excluded_employment)
    if overlap:
        st.error("An employment type cannot be both accepted and excluded.")
        return
    try:
        save_job_preferences(client, user_id=user_id, row=row, definition_updates={
            "target_titles": parse_line_values(titles),
            "target_terms": parse_line_values(terms),
            "excluded_titles": parse_line_values(excluded_titles),
            "excluded_title_patterns": parse_line_values(excluded_titles),
            "excluded_terms": parse_line_values(excluded_terms),
            "target_seniority": target_seniority,
            "accepted_seniority": accepted_seniority,
            "excluded_seniority": excluded_seniority,
            "allowed_regions": parse_line_values(allowed_regions),
            "allowed_countries": parse_line_values(allowed_countries),
            "locations": parse_line_values(locations),
            "excluded_regions": parse_line_values(excluded_regions),
            "excluded_countries": parse_line_values(excluded_countries),
            "employment_types": accepted_employment,
            "accepted_employment_types": accepted_employment,
            "excluded_employment_types": excluded_employment,
        })
    except (PersistenceError, ValueError) as exc:
        st.error(str(exc))
        return
    st.session_state["profile_preferences_flash"] = "Preferences saved"
    st.rerun(scope="fragment")


@st.fragment
def render_profile(client: SupabaseRestClient, *, user_id: str, page_key: tuple | None = None) -> None:
    _style()
    st.title("Profile")
    try:
        context = load_profile_context(client, user_id)
    except (PersistenceError, ValueError) as exc:
        st.error(f"Profile could not be loaded: {exc}")
        return
    cv = context["cv"]
    search = context["search_profile"]
    columns = st.columns(3)
    with columns[0]:
        st.markdown("**Active CV**")
        st.write(cv.get("label") if cv else "No base CV uploaded")
        if cv and cv.get("created_at"):
            st.caption(f"Uploaded {str(cv['created_at'])[:10]}")
    with columns[1]:
        st.markdown("**Candidate profile**")
        st.write("Ready" if context["candidate"] else "Needs generation")
    with columns[2]:
        st.markdown("**Job preferences**")
        st.write("Configured" if search else "Incomplete")

    st.divider()
    base_col, candidate_col = st.columns([1, 1.2], gap="large")
    with base_col:
        st.subheader("Base CV")
        if cv:
            st.markdown(f"**{cv.get('label') or 'Base CV'}**")
            if cv.get("created_at"):
                st.caption(f"Uploaded {str(cv['created_at'])[:10]} · Active")
            pdf_key = f"profile_base_pdf_{cv['id']}"
            if pdf_key in st.session_state:
                st.download_button("Download current CV (PDF)", st.session_state[pdf_key], file_name="base_cv.pdf", mime="application/pdf")
            elif st.button("Prepare current CV PDF"):
                try:
                    with st.spinner("Preparing PDF…"):
                        source = client.download_storage_object(cv["storage_bucket"], cv["file_path"])
                        st.session_state[pdf_key] = compile_latex(source.decode("utf-8"))
                except (PersistenceError, UnicodeDecodeError, TailoredCVError) as exc:
                    st.error(f"The current CV PDF could not be prepared: {exc}")
                else:
                    st.rerun(scope="fragment")
            # A callable defers the Storage read until the click, so rendering
            # the page does not download the source on every rerun.
            st.download_button(
                "Download LaTeX source (.tex)",
                data=partial(client.download_storage_object, cv["storage_bucket"], cv["file_path"]),
                file_name=base_cv_source_filename(cv),
                mime="application/x-tex",
                key=f"profile_base_tex_{cv['id']}",
                on_click="ignore",
            )
            # on_change="rerun" makes .open report the real state, so the source
            # is downloaded only once the expander is opened.
            with st.expander("View source", on_change="rerun") as source_expander:
                if source_expander.open:
                    try:
                        source = client.download_storage_object(cv["storage_bucket"], cv["file_path"])
                        st.code(source.decode("utf-8", errors="replace"), language="latex")
                    except PersistenceError as exc:
                        st.error(f"Current CV source could not be loaded: {exc}")
            _render_tailoring_rules(client, user_id, cv)
        else:
            st.info("No base CV uploaded.")

        st.markdown("**Replace CV**")
        _render_cv_replacement(client, user_id, cv, page_key)
    with candidate_col:
        _candidate_preview(context["candidate"])

    st.divider()
    _render_preferences(client, user_id, search)
