"""Explicit, evidence-constrained tailored CV generation and persistence."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from uuid import uuid4

from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI
from pydantic import BaseModel, ConfigDict, Field

from . import tailoring_plan
from .candidate_profile import CandidateProfile
from .candidate_profile_persistence import PersistenceError, SupabaseRestClient, sha256_bytes
from .cv_skills_latex import SKILL_ITEM_RE, skills_section_spans
from .cv_template import (
    TEMPLATE_CONTRACT_VERSION,
    CVTemplate,
    CVTemplateError,
    parse_cv_template,
    strip_latex_comments,
)
from .holistic_matcher import CandidateProjection, VerifiedJob, project_candidate
from .latex_sandbox import sandbox_command
from .tailored_cv_expiration import artifacts_available
from .tailoring_guardrails import (
    GuardrailsError,
    TailoringGuardrails,
    check_guardrails_against_template,
    parse_guardrails,
)
from .tailoring_plan import build_model_input, plan_schema_sha256
from .tailoring_render import RENDERER_VERSION

# The plan prompt, plan schema, renderer, template contract and confirmed
# guardrails are all part of the tailoring cache identity (see
# tailoring_fingerprint), so v4 artifacts are never reused as v5 results.
TAILORED_CV_VERSION = "tailored_cv_v5"
TAILORED_CV_MODEL = "gpt-6-luna"
TAILORED_CV_REASONING_MODE = "standard"
TAILORED_CV_REASONING_EFFORT = "medium"
TAILORED_CV_FINGERPRINT_VERSION = "tailored_cv_fingerprint_v3"
CV_BUCKET = "cv-artifacts"
MAX_TAILORED_LATEX_CHARS = 100_000


class TailoredCVError(RuntimeError):
    """A safe user-facing tailored CV failure."""


class TailoringJobProjection(BaseModel):
    """Role semantics only; exclude company and discovery/display metadata."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    title: str = Field(min_length=1)
    description: str = Field(min_length=1)


class TailoringInput(BaseModel):
    """Canonical typed snapshot shared by the model input and the cache key."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Comment-stripped: private notes and the guardrails block never appear here.
    base_cv_text: str = Field(min_length=1)
    guardrails: TailoringGuardrails
    candidate_projection: CandidateProjection
    job_projection: TailoringJobProjection


def project_candidate_for_tailoring(profile: CandidateProfile) -> CandidateProjection:
    """Tailoring needs public labels as well as the constrained candidate evidence."""

    return project_candidate(profile)


def build_tailoring_input(
    *,
    base_cv_text: str,
    candidate_profile: CandidateProfile,
    job: VerifiedJob,
    guardrails: TailoringGuardrails | None = None,
) -> TailoringInput:
    """Construct the exact semantic values used by tailored_cv_v5."""

    return TailoringInput(
        base_cv_text=strip_latex_comments(base_cv_text),
        guardrails=guardrails or TailoringGuardrails.defaults(),
        candidate_projection=project_candidate_for_tailoring(candidate_profile),
        job_projection=TailoringJobProjection(title=job.title, description=job.description),
    )


# --- Legacy (tailored_cv_v4) LaTeX repair -------------------------------------
# v5 never compiles model-written LaTeX. These helpers remain only for the
# existing sanitizer regressions; they are not on the v5 generation path.

_INVALID_LATEX_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_LITERAL_LINEBREAK_SPACING = re.compile(
    r"\\n(?=\s*\[\s*[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:pt|mm|cm|em|ex)\s*\])"
)
_EVIDENCE_MARKER = re.compile(
    r"\b(?:skills[- ]level(?:\s+knowledge)?|evidence\s+level|fundamentals[- ]level|"
    r"historical[- ]only|non[- ]professional\s+evidence|professional\s+evidence)\b",
    re.IGNORECASE,
)
_SKILL_ROW = re.compile(r"(\\skillrow\s*\{[^{}]*\}\s*\{)([^{}]*)(\})", re.IGNORECASE)
_SKILL_ANNOTATION = re.compile(
    r"\s*\(\s*(?:skills[- ]level(?:\s+knowledge)?|evidence\s+level|"
    r"fundamentals[- ]level|historical[- ]only|non[- ]professional\s+evidence|"
    r"professional\s+evidence)\s*\)\s*",
    re.IGNORECASE,
)
_OPAQUE_ARGUMENT_COMMANDS = {
    "begin", "end", "hrefurl", "url", "path", "nolinkurl", "label", "ref",
    "pageref", "eqref", "input", "include", "includegraphics",
}
_OPAQUE_MATH_ENVIRONMENTS = {
    "align", "align*", "aligned", "array", "cases", "matrix", "pmatrix",
    "bmatrix", "smallmatrix", "tabular", "tabular*",
}
_MACRO_DEFINITION_COMMANDS = {
    "newcommand", "renewcommand", "providecommand", "DeclareRobustCommand",
}


def _group_end(source: str, start: int, opening: str = "{", closing: str = "}") -> int | None:
    if start >= len(source) or source[start] != opening:
        return None
    depth = 0
    index = start
    while index < len(source):
        char = source[index]
        if char == "\\":
            index += 2
            continue
        if char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return None


def _bracket_end(source: str, start: int) -> int | None:
    return _group_end(source, start, "[", "]")


def _macro_definition_end(source: str, start: int) -> int | None:
    index = start
    while index < len(source) and source[index].isspace():
        index += 1
    if index < len(source) and source[index] == "*":
        index += 1
    while index < len(source) and source[index].isspace():
        index += 1
    if index < len(source) and source[index] == "{":
        index = _group_end(source, index) or index
    elif index < len(source) and source[index] == "\\":
        index += 1
        while index < len(source) and (source[index].isalpha() or source[index] == "@"):
            index += 1
    else:
        return None
    for _ in range(2):
        while index < len(source) and source[index].isspace():
            index += 1
        if index >= len(source) or source[index] != "[":
            break
        index = _bracket_end(source, index) or index
    while index < len(source) and source[index].isspace():
        index += 1
    return _group_end(source, index) if index < len(source) and source[index] == "{" else None


def _escape_latex_text(source: str) -> str:
    """Escape reserved characters in document text without rewriting syntax."""

    document_start = source.find(r"\begin{document}")
    if document_start < 0:
        return source
    body_start = document_start + len(r"\begin{document}")
    prefix, body = source[:body_start], source[body_start:]
    escaped = _escape_latex_region(body)
    return prefix + escaped


def _dollar_math_end(source: str, start: int, delimiter: str) -> int | None:
    """Do not pair escaped/comment dollars or span text-environment boundaries."""
    index = start + len(delimiter)
    while index < len(source):
        if source.startswith("\n\n", index):
            return None
        if source[index] == "\\":
            boundary = re.match(r"\\(?:begin|end)\{(center|document|itemize|enumerate|cvitems)\}|\\(?:par|cvsection)\b", source[index:])
            if boundary:
                return None
            index += 2
            continue
        if source[index] == "%":
            newline = source.find("\n", index)
            if newline < 0:
                return None
            index = newline
            continue
        if source.startswith(delimiter, index):
            return index + len(delimiter)
        index += 1
    return None


def _escape_latex_region(source: str) -> str:
    output: list[str] = []
    index = 0
    while index < len(source):
        char = source[index]

        if char == "\\":
            if index + 1 >= len(source):
                output.append(char)
                break
            next_char = source[index + 1]
            if next_char.isalpha() or next_char == "@":
                end = index + 2
                while end < len(source) and (source[end].isalpha() or source[end] == "@"):
                    end += 1
                command = source[index + 1:end]
                output.append(source[index:end])
                index = end

                if command in _MACRO_DEFINITION_COMMANDS:
                    definition_end = _macro_definition_end(source, index)
                    if definition_end is not None:
                        output.append(source[index:definition_end])
                        index = definition_end
                    continue

                if command == "verb":
                    if index < len(source) and source[index] == "*":
                        index += 1
                        output.append("*")
                    if index < len(source):
                        delimiter = source[index]
                        close_at = source.find(delimiter, index + 1)
                        newline_at = source.find("\n", index + 1)
                        if close_at >= 0 and (newline_at < 0 or close_at < newline_at):
                            output.append(source[index:close_at + 1])
                            index = close_at + 1
                            continue

                if command == "begin":
                    group_end = _group_end(source, index)
                    if group_end is not None:
                        environment = source[index + 1:group_end - 1]
                        output.append(source[index:group_end])
                        index = group_end
                        if environment in _OPAQUE_MATH_ENVIRONMENTS:
                            closing = r"\end{" + environment + "}"
                            close_at = source.find(closing, index)
                            if close_at >= 0:
                                output.append(source[index:close_at + len(closing)])
                                index = close_at + len(closing)
                        continue

                if command in {"href", "hyperref"}:
                    first_end = _group_end(source, index)
                    if first_end is not None:
                        output.append(source[index:first_end])
                        index = first_end
                        second_end = _group_end(source, index)
                        if second_end is not None:
                            output.append("{")
                            output.append(_escape_latex_region(source[index + 1:second_end - 1]))
                            output.append("}")
                            index = second_end
                        continue
                elif command in _OPAQUE_ARGUMENT_COMMANDS:
                    group_end = _group_end(source, index)
                    if group_end is not None:
                        output.append(source[index:group_end])
                        index = group_end
                        continue
                continue

            # Escaped characters and control symbols (including \\&, \\%,
            # \\#, and \\_) are already valid LaTeX and must remain unchanged.
            # A generated line break may lose one slash: \[4pt] opens
            # display math instead of adding vertical spacing. Repair only a
            # complete bracketed TeX dimension, leaving genuine math untouched.
            if next_char == "[":
                spacing = re.match(
                    r"\\\[\s*[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:pt|mm|cm|em|ex|in|bp|pc|dd|cc|sp)\s*\]",
                    source[index:],
                )
                if spacing:
                    output.append("\\" + spacing.group())
                    index += len(spacing.group())
                    continue
            if next_char in "([":
                closer = "\\" + (")" if next_char == "(" else "]")
                close_at = source.find(closer, index + 2)
                if close_at >= 0:
                    output.append(source[index:close_at + 2])
                    index = close_at + 2
                    continue
            output.append(source[index:index + 2])
            index += 2
            continue

        if char == "{":
            group_end = _group_end(source, index)
            if group_end is not None:
                output.append("{")
                output.append(_escape_latex_region(source[index + 1:group_end - 1]))
                output.append("}")
                index = group_end
                continue

        if char == "%":
            line_start = source.rfind("\n", 0, index) + 1
            if not source[line_start:index].strip():
                end = source.find("\n", index)
                if end < 0:
                    output.append(source[index:])
                    break
                output.append(source[index:end])
                index = end
                continue
            output.append(r"\%")
            index += 1
            continue

        if char == "$":
            delimiter = "$$" if source.startswith("$$", index) else "$"
            math_end = _dollar_math_end(source, index, delimiter)
            if math_end is not None:
                output.append(source[index:math_end])
                index = math_end
                continue
            output.append(r"\$" * len(delimiter))
            index += len(delimiter)
            continue

        if char in "&#_":
            output.append("\\" + char)
        else:
            output.append(char)
        index += 1
    return "".join(output)


def sanitize_latex_source(source: str) -> str:
    """Protect user-visible text and remove internal skill annotations."""

    value = _escape_latex_text(_INVALID_LATEX_CONTROL_CHARS.sub(" ", source))

    def clean_skill_row(match: re.Match[str]) -> str:
        return f"{match.group(1)}{_SKILL_ANNOTATION.sub('', match.group(2))}{match.group(3)}"

    value = _SKILL_ROW.sub(clean_skill_row, value)
    return _clean_skill_items(value)


def _clean_skill_items(value: str) -> str:
    """Strip skill annotations from ``\\item \\textbf{Category:} ...`` rows in Skills sections."""

    edits: list[tuple[int, int, str]] = []
    for start, end in skills_section_spans(value):
        for match in SKILL_ITEM_RE.finditer(value, start, end):
            entries = match.group(3)
            cleaned = _SKILL_ANNOTATION.sub("", entries.rstrip())
            # Keep the original line break/indentation before the next \\item.
            cleaned += entries[len(entries.rstrip()):]
            if cleaned != entries:
                edits.append((match.start(3), match.end(3), cleaned))
    for start, end, replacement in reversed(edits):
        value = value[:start] + replacement + value[end:]
    return value


def tailoring_fingerprint(
    *,
    tailoring_input: TailoringInput,
    source_cv_version_id: int,
    version: str = TAILORED_CV_VERSION,
    model: str = TAILORED_CV_MODEL,
    reasoning_mode: str = TAILORED_CV_REASONING_MODE,
    reasoning_effort: str = TAILORED_CV_REASONING_EFFORT,
    generation: str | None = None,
) -> str:
    guardrails = tailoring_input.guardrails
    payload: dict[str, Any] = {
        "fingerprint_version": TAILORED_CV_FINGERPRINT_VERSION,
        "tailoring_input": tailoring_input.model_dump(mode="json"),
        # Preserve exact base-CV lineage even when two version rows contain
        # identical LaTeX bytes; the actual source text is also hashed below.
        "source_cv_version_id": source_cv_version_id,
        "tailoring_version": version,
        "model": model,
        "generation_config": {
            "reasoning_mode": reasoning_mode,
            "reasoning_effort": reasoning_effort,
        },
        "guardrails_sha256": None if guardrails.is_default else guardrails.sha256(),
        "template_contract": TEMPLATE_CONTRACT_VERSION,
        "renderer_version": RENDERER_VERSION,
        "system_prompt_sha256": sha256_bytes(tailoring_plan.TAILORING_PLAN_PROMPT.encode("utf-8")),
        "output_schema_sha256": plan_schema_sha256(),
    }
    if generation:
        payload["generation"] = generation
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_tailored_latex(source: str, base_source: str) -> str:
    value = _LITERAL_LINEBREAK_SPACING.sub(lambda _match: "\\\\", sanitize_latex_source(source)).strip()
    if not value:
        raise TailoredCVError("The generated CV was empty.")
    if "```" in value:
        raise TailoredCVError("The generated CV contained Markdown fences instead of LaTeX.")
    required = (r"\\documentclass", r"\\begin\{document\}", r"\\end\{document\}")
    if any(re.search(pattern, value) is None for pattern in required):
        raise TailoredCVError("The generated CV is missing required LaTeX document structure.")
    if "\\NameStyle{" not in value or "\\href{mailto:" not in value:
        raise TailoredCVError("The generated CV is missing critical identity or contact information.")
    remaining_marker = _EVIDENCE_MARKER.search(value)
    if remaining_marker:
        raise TailoredCVError(
            "The generated CV exposed internal CandidateProfile evidence metadata."
        )
    for pattern in (r"\\NameStyle\{([^{}]+)\}", r"mailto:([^}]+)"):
        base_match = re.search(pattern, base_source)
        if base_match and base_match.group(1) not in value:
            raise TailoredCVError("The generated CV changed critical base-CV identity information.")
    return value + "\n"


_COMPILATION_DIAGNOSTICS = Path(__file__).resolve().parents[1] / ".diagnostics" / "cv-compilation"


def compile_latex(source: str, *, diagnostics: dict[str, Any] | None = None) -> bytes:
    details = diagnostics if diagnostics is not None else {}
    try:
        return _compile_latex_isolated(source, diagnostics=details)
    except TailoredCVError as exc:
        # Only explicit source/compiler data is stored, never request/client/env objects.
        try:
            _COMPILATION_DIAGNOSTICS.mkdir(parents=True, exist_ok=True, mode=0o700)
            directory = _COMPILATION_DIAGNOSTICS / uuid4().hex
            directory.mkdir(mode=0o700)
            for name, content in (
                ("source.tex", source),
                ("error.json", json.dumps({"error": str(exc), "compiler": details.get("compiler"), "returncode": details.get("returncode"), "log": details.get("log", "")}, indent=2)),
            ):
                with (directory / name).open("x", encoding="utf-8") as handle:
                    os.chmod(directory / name, 0o600)
                    handle.write(content)
        except OSError:
            raise TailoredCVError(f"{exc} (Local compilation diagnostics could not be saved.)") from exc
        relative = directory.relative_to(_COMPILATION_DIAGNOSTICS.parent.parent)
        raise TailoredCVError(f"{exc}\nOffline debugging files: {relative}") from exc


def _compile_latex_isolated(source: str, *, diagnostics: dict[str, Any] | None = None) -> bytes:
    compiler = shutil.which("lualatex") or shutil.which("pdflatex")
    if not compiler:
        raise TailoredCVError("No LaTeX compiler is installed.")
    if diagnostics is not None:
        diagnostics.update({"compiler": Path(compiler).name, "returncode": None, "log": ""})
    with tempfile.TemporaryDirectory(prefix="tailored-cv-") as directory:
        workdir = Path(directory)
        tex_path = workdir / "tailored_cv.tex"
        tex_path.write_text(source, encoding="utf-8")
        try:
            command, environment = sandbox_command(compiler, workdir)
        except RuntimeError as exc:
            raise TailoredCVError(str(exc)) from exc
        logs: list[str] = []
        for _ in range(2):
            try:
                # A file avoids unbounded capture_output memory for hostile TeX.
                with tempfile.TemporaryFile() as output:
                    completed = subprocess.run(
                        command, cwd=workdir, env=environment,
                        stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                        timeout=90,
                    )
                    output.seek(0, os.SEEK_END)
                    output.seek(max(0, output.tell() - 12000))
                    log = output.read().decode("utf-8", errors="replace")
            except subprocess.TimeoutExpired as exc:
                if diagnostics is not None:
                    diagnostics["log"] = "\n".join(logs)[-12000:]
                raise TailoredCVError("LaTeX compilation timed out.") from exc
            logs.append(log)
            if diagnostics is not None:
                diagnostics["returncode"] = completed.returncode
                diagnostics["log"] = "\n".join(logs)[-12000:]
                diagnostics["overfull_box_count"] = len(re.findall(r"Overfull \\[hv]box", diagnostics["log"], re.I))
                diagnostics["underfull_box_count"] = len(re.findall(r"Underfull \\[hv]box", diagnostics["log"], re.I))
            if completed.returncode != 0:
                detail = log[-1200:]
                raise TailoredCVError(f"LaTeX compilation failed: {detail}")
        pdf_path = workdir / "tailored_cv.pdf"
        if not pdf_path.exists() or pdf_path.stat().st_size == 0:
            raise TailoredCVError("LaTeX did not produce a PDF.")
        return pdf_path.read_bytes()


def tailoring_request_error(exc: Exception) -> str:
    """Translate known failures without displaying provider bodies or request data."""
    if isinstance(exc, APITimeoutError):
        return "The AI request timed out. Please try again shortly."
    if isinstance(exc, APIConnectionError):
        return "Could not connect to the AI service. Check the internet connection and try again."
    if isinstance(exc, APIStatusError):
        status = exc.status_code
        if status == 503:
            return "The AI service is temporarily unavailable or overloaded (HTTP 503). Please try again shortly."
        if status == 429:
            if exc.code == "insufficient_quota":
                return "The AI account has insufficient API quota (HTTP 429). Check API billing and usage limits."
            return "The AI service rate limit was reached (HTTP 429). Please wait and try again."
        if status == 401:
            return "AI authentication failed (HTTP 401). Check the application's API key."
        if status == 403:
            return "AI access was denied (HTTP 403). Check the API project's permissions and model access."
        if status == 404:
            return "The configured AI model or endpoint was not found (HTTP 404). Check the AI configuration."
        if status >= 500:
            return "The AI service encountered a server error. Please try again shortly."
        if status in {400, 422}:
            return "The AI service rejected the tailoring request. Check the model settings and request format."
    return "The tailoring AI request failed. Please retry; if it persists, contact the application maintainer."


def _base_guardrails_state(client: SupabaseRestClient, *, user_id: str, cv_version_id: int) -> dict[str, Any]:
    from urllib.parse import urlencode

    params = {
        "select": "id,user_id,tailoring_guardrails_sha256,tailoring_guardrails_confirmed_at",
        "id": f"eq.{cv_version_id}",
        "user_id": f"eq.{user_id}",
        "is_base": "eq.true",
    }
    rows = client.get_json(f"/rest/v1/cv_versions?{urlencode(params)}")
    if not isinstance(rows, list) or len(rows) != 1 or str(rows[0].get("user_id")) != user_id:
        raise PersistenceError("Supabase returned invalid base CV guardrails data.")
    return rows[0]


def load_tailoring_template(
    client: SupabaseRestClient, *, user_id: str, cv_version_id: int, base_source: str,
) -> tuple[CVTemplate, TailoringGuardrails]:
    """Parse the base CV and return its confirmed guardrails, or fail safely."""

    try:
        template = parse_cv_template(strip_latex_comments(base_source))
    except CVTemplateError as exc:
        raise TailoredCVError(
            "The active base CV does not follow the PairRole CV template, so it cannot be tailored: "
            + "; ".join(exc.problems)
        ) from exc
    try:
        parsed = parse_guardrails(base_source)
    except GuardrailsError as exc:
        raise TailoredCVError(str(exc)) from exc
    if parsed is None:
        return template, TailoringGuardrails.defaults()
    state = _base_guardrails_state(client, user_id=user_id, cv_version_id=cv_version_id)
    if state.get("tailoring_guardrails_sha256") != parsed.sha256() or not state.get("tailoring_guardrails_confirmed_at"):
        raise TailoredCVError("Confirm the tailoring guardrails in Profile before generating a tailored CV.")
    problems = check_guardrails_against_template(parsed, template)
    if problems:
        raise TailoredCVError("The tailoring guardrails do not match the base CV: " + "; ".join(problems))
    return template, parsed


def _tailored_rows(
    client: SupabaseRestClient,
    *,
    user_id: str,
    job_id: int,
    source_cv_version_id: int,
    fingerprint: str | None = None,
) -> list[dict[str, Any]]:
    params = {
        "select": "id,user_id,job_id,source_cv_version_id,tailoring_fingerprint,tex_file_path,pdf_file_path,file_path,storage_bucket,created_at,expires_at,artifacts_deleted_at",
        "user_id": f"eq.{user_id}",
        "job_id": f"eq.{job_id}",
        "source_cv_version_id": f"eq.{source_cv_version_id}",
        "is_base": "eq.false",
        "order": "created_at.desc,id.desc",
    }
    if fingerprint:
        params["tailoring_fingerprint"] = f"eq.{fingerprint}"
    from urllib.parse import urlencode
    rows = client.get_json(f"/rest/v1/cv_versions?{urlencode(params)}")
    if not isinstance(rows, list):
        raise PersistenceError("Supabase returned invalid tailored CV data.")
    return rows


def generate_or_reuse_tailored_cv(
    client: SupabaseRestClient,
    *,
    user_id: str,
    cv_version_id: int,
    candidate_profile_id: int,
    job_id: int,
    title: str,
    company: str,
    description: str,
    source_url: str | None,
    location: str | None,
    remote_scope: str | None,
    force_regenerate: bool = False,
    ai_client: Any | None = None,
    model: str = TAILORED_CV_MODEL,
    reasoning_mode: str = TAILORED_CV_REASONING_MODE,
    reasoning_effort: str = TAILORED_CV_REASONING_EFFORT,
) -> dict[str, Any]:
    base = client.resolve_active_base_cv(user_id) if user_id else client.resolve_active_base_cv()
    if base.id != cv_version_id or base.user_id != user_id:
        raise TailoredCVError("The active base CV does not match the current user context.")
    profiles = client.list_profiles(user_id, cv_version_id)
    profile_rows = [row for row in profiles if int(row["id"]) == candidate_profile_id and row.get("is_active") is True]
    if len(profile_rows) != 1:
        raise TailoredCVError("The active CandidateProfile could not be resolved.")
    profile = CandidateProfile.model_validate(profile_rows[0]["profile_json"])
    base_bytes = client.download_storage_object(base.storage_bucket, base.file_path)
    try:
        base_source = base_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TailoredCVError("The active base CV is not valid UTF-8 LaTeX.") from exc
    template, guardrails = load_tailoring_template(client, user_id=user_id, cv_version_id=base.id, base_source=base_source)
    job = VerifiedJob(
        title=title,
        company=company,
        description=description,
        source_url=source_url or f"manual://job/{job_id}",
        location=location,
        remote_scope=remote_scope,
    )
    generation = uuid4().hex if force_regenerate else None
    tailoring_input = build_tailoring_input(
        base_cv_text=base_source,
        candidate_profile=profile,
        job=job,
        guardrails=guardrails,
    )
    fingerprint = tailoring_fingerprint(
        tailoring_input=tailoring_input,
        source_cv_version_id=base.id,
        model=model,
        reasoning_mode=reasoning_mode,
        reasoning_effort=reasoning_effort,
        generation=generation,
    )
    if not force_regenerate:
        cached = _tailored_rows(
            client,
            user_id=user_id,
            job_id=job_id,
            source_cv_version_id=base.id,
            fingerprint=fingerprint,
        )
        if cached and artifacts_available(cached[0]):
            return {"row": cached[0], "cache_hit": True, "created": False}
        # Keep expired generations for history, but use a new fingerprint so
        # the unique cache key cannot resurrect a deleted artifact row.
        if cached:
            generation = uuid4().hex
            fingerprint = tailoring_fingerprint(
                tailoring_input=tailoring_input,
                source_cv_version_id=base.id,
                model=model,
                reasoning_mode=reasoning_mode,
                reasoning_effort=reasoning_effort,
                generation=generation,
            )

    from .tailoring_guards import GuardContext
    from .tailoring_pipeline import base_page_count, run_tailoring

    compiler = compile_latex
    page_limit = guardrails.page_limit or base_page_count(template, compiler)
    model_input = build_model_input(
        template=template,
        guardrails=guardrails,
        page_limit=page_limit,
        candidate_projection=tailoring_input.candidate_projection,
        job_title=tailoring_input.job_projection.title,
        job_description=tailoring_input.job_projection.description,
    )
    result = run_tailoring(
        template=template,
        guardrails=guardrails,
        model_input=model_input,
        ctx=GuardContext.build(
            template, guardrails,
            job_description=tailoring_input.job_projection.description,
            projection=tailoring_input.candidate_projection,
        ),
        ai_client=ai_client or OpenAI(api_key=os.environ.get("OPENAI_API_KEY")),
        model=model,
        reasoning_mode=reasoning_mode,
        reasoning_effort=reasoning_effort,
        compiler=compiler,
        page_limit=page_limit,
    )
    source, pdf_bytes = result.source, result.pdf
    bucket = base.storage_bucket
    # Concurrent attempts share a cache identity, but must never share objects.
    attempt = uuid4().hex
    tex_path = f"{user_id}/tailored/{job_id}/{fingerprint}-{attempt}.tex"
    pdf_path = f"{user_id}/tailored/{job_id}/{fingerprint}-{attempt}.pdf"
    insert_attempted = False
    try:
        client.upload_storage_object(bucket, tex_path, source.encode("utf-8"), content_type="application/x-tex")
        client.upload_storage_object(bucket, pdf_path, pdf_bytes, content_type="application/pdf")
        insert_attempted = True
        rows = client.json_request(
            "POST",
            "/rest/v1/cv_versions",
            {
                "user_id": user_id,
                "job_id": job_id,
                "label": f"Tailored CV - {company} - {title}",
                "file_path": pdf_path,
                "storage_bucket": bucket,
                "is_base": False,
                "is_active": False,
                "notes": f"Generated by {TAILORED_CV_VERSION}; source CV {cv_version_id}",
                "source_cv_version_id": cv_version_id,
                "tailoring_fingerprint": fingerprint,
                "tex_file_path": tex_path,
                "pdf_file_path": pdf_path,
                "tailoring_plan": result.plan.model_dump(mode="json"),
                "tailoring_report": result.report,
                "tailoring_coverage": [entry.model_dump(mode="json") for entry in result.plan.coverage],
            },
            prefer="return=representation",
        )
        if not isinstance(rows, list) or len(rows) != 1:
            raise PersistenceError("Expected one tailored CV version row.")
        return {"row": rows[0], "cache_hit": False, "created": True}
    except Exception:
        if insert_attempted:
            # A transport error does not prove that the transaction rolled back.
            # Keep objects unless we can positively identify the committed winner.
            try:
                committed = _tailored_rows(
                    client, user_id=user_id, job_id=job_id,
                    source_cv_version_id=base.id, fingerprint=fingerprint,
                )
            except Exception:  # noqa: BLE001 - any read failure leaves the outcome unknown
                raise PersistenceError("CV save outcome is unknown. Uploaded artifacts were retained for recovery.") from None
            if len(committed) != 1 or not artifacts_available(committed[0]):
                raise PersistenceError("CV save outcome is unknown. Uploaded artifacts were retained for recovery.") from None
            winner = committed[0]
            winner_paths = {winner.get("tex_file_path"), winner.get("pdf_file_path"), winner.get("file_path")}
            for path in (tex_path, pdf_path):
                if path not in winner_paths:
                    try:
                        client.delete_storage_object(bucket, path)
                    except Exception:  # noqa: BLE001 - best-effort cleanup of the losing attempt
                        pass
            own_attempt = winner.get("tex_file_path") == tex_path and winner.get("pdf_file_path") == pdf_path
            return {"row": winner, "cache_hit": not own_attempt, "created": own_attempt}
        for path in (tex_path, pdf_path):
            try:
                client.delete_storage_object(bucket, path)
            except Exception:  # noqa: BLE001 - best-effort cleanup; the original error is re-raised
                pass
        raise
