"""Plan-based CV tailoring: model call, guards, one retry, render, page fit.

The model returns a ``TailoringPlan``; nothing it writes is compiled until the
plan has passed every guard and been rendered by deterministic code.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from .cv_template import TEMPLATE_CONTRACT_VERSION, CVTemplate
from .tailoring_guardrails import TailoringGuardrails, bullet_limits, kept_bullets
from .tailoring_guards import (
    GuardContext,
    Violation,
    check_plan,
    check_rendered,
    drop_invalid_trim_order,
    plan_stats,
    plan_warnings,
    repair_orders,
)
from .tailoring_plan import TAILORING_PLAN_PROMPT, TailoringPlan, render_user_message
from .tailoring_render import RENDERER_VERSION, render_plan, resolve_plan

MAX_COMPILES = 6
DIAGNOSTICS_DIR = Path(__file__).resolve().parents[1] / ".diagnostics" / "cv-tailoring"
_PAGES = re.compile(r"Output written on .*?\((\d+) pages?", re.DOTALL)

Compiler = Callable[..., bytes]


class PlanRejected(Exception):
    """Internal: a plan failed the guards."""

    def __init__(self, violations: list[Violation]):
        super().__init__(f"{len(violations)} guard violations")
        self.violations = violations


@dataclass(frozen=True)
class TailoringResult:
    source: str
    pdf: bytes
    plan: TailoringPlan
    report: dict[str, Any]


def request_plan(
    client: Any, *, messages: list[dict[str, str]], model: str, reasoning_mode: str, reasoning_effort: str,
) -> TailoringPlan:
    from .tailored_cv import TailoredCVError, tailoring_request_error

    try:
        response = client.responses.parse(
            model=model,
            reasoning={"mode": reasoning_mode, "effort": reasoning_effort},
            input=messages,
            text_format=TailoringPlan,
        )
    except Exception as exc:  # noqa: BLE001 - provider failures become a safe message
        raise TailoredCVError(tailoring_request_error(exc)) from exc
    parsed = getattr(response, "output_parsed", None)
    if parsed is None:
        raise TailoredCVError("The tailoring model returned no plan.")
    try:
        return parsed if isinstance(parsed, TailoringPlan) else TailoringPlan.model_validate(parsed)
    except ValidationError as exc:
        raise TailoredCVError("The tailoring model returned an invalid plan.") from exc


def evaluate_plan(plan: TailoringPlan, ctx: GuardContext) -> str:
    """Return the rendered LaTeX, or raise PlanRejected with every violation."""

    violations = check_plan(plan, ctx)
    if violations:
        raise PlanRejected(violations)
    try:
        rendered = render_plan(plan, ctx.template, ctx.guardrails)
    except (KeyError, ValueError, IndexError):
        raise PlanRejected([Violation(rule="G1", unit_id=None, message="the plan could not be applied to the template")]) from None
    violations = check_rendered(rendered, plan, ctx)
    if violations:
        raise PlanRejected(violations)
    return rendered


def _violations_block(violations: list[Violation]) -> str:
    payload = json.dumps([item.model_dump() for item in violations], ensure_ascii=False, separators=(",", ":"))
    payload = payload.replace("<", "\\u003c").replace(">", "\\u003e")
    return (
        "<guard_violations>\n" + payload + "\n</guard_violations>\n"
        "Your previous plan was rejected by these checks. Return a corrected plan that fixes every violation."
    )


def page_count(diagnostics: dict[str, Any]) -> int:
    from .tailored_cv import TailoredCVError

    matches = _PAGES.findall(str(diagnostics.get("log") or ""))
    if not matches:
        raise TailoredCVError("The LaTeX log did not report a page count.")
    return int(matches[-1])


def base_page_count(template: CVTemplate, compiler: Compiler) -> int:
    diagnostics: dict[str, Any] = {}
    compiler(template.source, diagnostics=diagnostics)
    return page_count(diagnostics)


def _protected(plan: TailoringPlan) -> set[str]:
    """Units the plan cites for hard or core requirements."""

    return {unit_id for entry in plan.coverage if entry.priority in {"hard", "core"} for unit_id in entry.unit_ids}


def enforce_bullet_limits(plan: TailoringPlan, ctx: GuardContext) -> tuple[list[str], list[str]]:
    """Remove bullets over each container's limit; return (removed ids, unmet-limit notes).

    Candidates come from the plan's trim_order first, then from the bottom of
    the container's final order (the model puts the strongest evidence first).
    Kept bullets and bullets whose removal breaks a rendered check (locked text)
    are never removed; bullets cited for hard or core requirements go last.
    """

    limits = bullet_limits(ctx.guardrails, ctx.template)
    kept = kept_bullets(ctx.guardrails, ctx.template)
    protected = _protected(plan)
    trims: list[str] = []
    unmet: list[str] = []
    for container in ctx.template.containers:
        limit = limits.get(container.id)
        if limit is None:
            continue
        while True:
            resolved = resolve_plan(plan, ctx.template, ctx.guardrails, trims=tuple(trims))
            final = [unit_id for unit_id, _ in resolved.bullets[container.id]]
            if len(final) <= limit:
                break
            ranked = [unit_id for unit_id in plan.trim_order if unit_id in final]
            ranked += [unit_id for unit_id in reversed(final) if unit_id not in ranked]
            ranked = [unit_id for unit_id in ranked if unit_id not in kept]
            ranked = [unit_id for unit_id in ranked if unit_id not in protected] + [
                unit_id for unit_id in ranked if unit_id in protected
            ]
            choice = next((
                unit_id for unit_id in ranked
                if not check_rendered(render_plan(plan, ctx.template, ctx.guardrails, trims=(*trims, unit_id)), plan, ctx)
            ), None)
            if choice is None:
                unmet.append(
                    f"{container.name} shows {len(final)} bullets, over its limit of {limit}: "
                    "the rest are kept or contain locked text."
                )
                break
            trims.append(choice)
    return trims, unmet


def _next_trim(plan: TailoringPlan, ctx: GuardContext, trims: list[str]) -> str | None:
    protected = _protected(plan)
    kept = kept_bullets(ctx.guardrails, ctx.template)
    removed = {edit.unit_id for edit in plan.edits if edit.action == "remove"}
    inserted = {insertion.bank_id for insertion in plan.insertions}
    entry_ids = ctx.template.skill_entry_ids()
    candidates: list[str] = []
    for unit_id in plan.trim_order:
        if unit_id in trims or unit_id in removed or unit_id in kept:
            continue
        unit = ctx.template.unit(unit_id)
        if unit is not None and (unit.locked or unit.kind != "bullet"):
            continue
        if unit is None and unit_id not in inserted and unit_id not in entry_ids:
            continue
        attempt = (*trims, unit_id)
        resolved = resolve_plan(plan, ctx.template, ctx.guardrails, trims=attempt)
        if any(not bullets for bullets in resolved.bullets.values()):
            continue
        if resolved.skill_rows is not None and any(not indexes for _, indexes in resolved.skill_rows):
            continue
        if check_rendered(render_plan(plan, ctx.template, ctx.guardrails, trims=attempt), plan, ctx):
            continue
        candidates.append(unit_id)
    unprotected = [unit_id for unit_id in candidates if unit_id not in protected]
    choices = unprotected or candidates
    return choices[0] if choices else None


_MISSING_CHARACTER = re.compile(r"Missing character: There is no (.+?) \(U\+([0-9A-Fa-f]{4,6})\)")


def missing_characters(diagnostics: dict[str, Any]) -> list[str]:
    """Characters the compiler could not print, as "– (U+2013)", from its log."""

    found = dict.fromkeys(f"{char} (U+{code.upper()})" for char, code in _MISSING_CHARACTER.findall(str(diagnostics.get("log") or "")))
    return list(found)[:10]


def fit_to_pages(
    plan: TailoringPlan, ctx: GuardContext, *, page_limit: int, compiler: Compiler, fixed_trims: tuple[str, ...] = (),
) -> tuple[str, bytes, int, list[str], int, list[str]]:
    """Compile, trimming in the plan's trim_order until the page limit is met.

    ``fixed_trims`` (bullet-limit removals) are always applied; the returned
    trims are only the ones made for the page limit.
    """

    from .tailored_cv import TailoredCVError

    trims: list[str] = []
    compiles = 0
    while True:
        rendered = render_plan(plan, ctx.template, ctx.guardrails, trims=(*fixed_trims, *trims))
        violations = check_rendered(rendered, plan, ctx)
        if violations:
            raise TailoredCVError("Trimming the tailored CV would break the candidate's rules.")
        diagnostics: dict[str, Any] = {}
        pdf = compiler(rendered, diagnostics=diagnostics)
        compiles += 1
        pages = page_count(diagnostics)
        if pages <= page_limit:
            return rendered, pdf, pages, trims, compiles, missing_characters(diagnostics)
        candidate = _next_trim(plan, ctx, [*fixed_trims, *trims]) if compiles < MAX_COMPILES else None
        if candidate is None:
            raise TailoredCVError(
                f"The tailored CV is {pages} pages and could not be trimmed to the {page_limit}-page limit."
            )
        trims.append(candidate)


def write_diagnostics(files: dict[str, Any]) -> str | None:
    """Write private diagnostics (0700 directory, 0600 files); return the relative path."""

    try:
        DIAGNOSTICS_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory = DIAGNOSTICS_DIR / uuid4().hex
        directory.mkdir(mode=0o700)
        for name, content in files.items():
            descriptor = os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(content, indent=2, ensure_ascii=False))
    except OSError:
        return None
    try:
        return str(directory.relative_to(DIAGNOSTICS_DIR.parents[1]))
    except ValueError:
        return str(directory)


def run_tailoring(
    *,
    template: CVTemplate,
    guardrails: TailoringGuardrails,
    model_input: dict[str, Any],
    ctx: GuardContext,
    ai_client: Any,
    model: str,
    reasoning_mode: str,
    reasoning_effort: str,
    compiler: Compiler,
    page_limit: int,
) -> TailoringResult:
    from .tailored_cv import TAILORED_CV_VERSION, TailoredCVError

    messages = [
        {"role": "system", "content": TAILORING_PLAN_PROMPT},
        {"role": "user", "content": render_user_message(model_input)},
    ]
    plans: list[TailoringPlan] = []
    rejected: list[list[Violation]] = []
    rendered: str | None = None
    ignored_trim_order: list[str] = []
    repaired_orders: list[str] = []
    for _ in range(2):
        plan = request_plan(ai_client, messages=messages, model=model, reasoning_mode=reasoning_mode, reasoning_effort=reasoning_effort)
        plan, dropped = drop_invalid_trim_order(plan, ctx)
        plan, repaired = repair_orders(plan, ctx)
        ignored_trim_order, repaired_orders = dropped, repaired
        plans.append(plan)
        try:
            rendered = evaluate_plan(plan, ctx)
            break
        except PlanRejected as exc:
            rejected.append(exc.violations)
            messages = [
                *messages,
                {"role": "assistant", "content": plan.model_dump_json()},
                {"role": "user", "content": _violations_block(exc.violations)},
            ]
    if rendered is None:
        location = write_diagnostics({
            **{f"plan-{index + 1}.json": plan.model_dump(mode="json") for index, plan in enumerate(plans)},
            "violations.json": [[item.model_dump() for item in attempt] for attempt in rejected],
        })
        detail = f"\nOffline debugging files: {location}" if location else ""
        raise TailoredCVError(
            "The AI's tailoring plan broke the CV rules twice, so nothing was saved. Please retry." + detail
        )

    plan = plans[-1]
    limit_trims, unmet_limits = enforce_bullet_limits(plan, ctx)
    try:
        source, pdf, pages, trims, compiles, missing = fit_to_pages(
            plan, ctx, page_limit=page_limit, compiler=compiler, fixed_trims=tuple(limit_trims),
        )
    except TailoredCVError as exc:
        location = write_diagnostics({"plan.json": plan.model_dump(mode="json"), "error.json": {"error": str(exc).split("\n")[0]}})
        detail = f"\nOffline debugging files: {location}" if location and "Offline debugging files" not in str(exc) else ""
        raise TailoredCVError(str(exc) + detail) from exc

    stats = plan_stats(plan, ctx)
    report = {
        "tailoring_version": TAILORED_CV_VERSION,
        "renderer_version": RENDERER_VERSION,
        "template_contract": TEMPLATE_CONTRACT_VERSION,
        "guardrails_present": not guardrails.is_default,
        "guardrails_sha256": None if guardrails.is_default else guardrails.sha256(),
        "attempts": len(plans),
        "rejected_violations": [item.model_dump() for item in (rejected[0] if rejected else [])],
        "violations": [],
        "warnings": plan_warnings(plan, ctx, trims=tuple(trims), limit_trims=tuple(limit_trims)) + unmet_limits + (
            [f"The PDF could not print {', '.join(missing)}; check the wording around it."] if missing else []
        ),
        "missing_characters": missing,
        "limit_trims": limit_trims,
        "trims": trims,
        "page_count": pages,
        "page_limit": page_limit,
        "compiles": compiles,
        "changed_units": stats.changed_units,
        "editable_units": stats.editable_units,
        "changed_unit_ratio": round(stats.ratio, 4),
        "reworded_or_removed_units": stats.reworded_or_removed_units,
        "ignored_trim_order": ignored_trim_order[:20],
        "repaired_orders": repaired_orders,
    }
    return TailoringResult(source, pdf, plan, report)
