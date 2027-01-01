"""Store each user's tailoring rules, written on Profile, apart from any CV file."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from .candidate_profile_persistence import PersistenceError, SupabaseRestClient
from .tailoring_guardrails import TailoringGuardrails, guardrails_from_json, parse_rules_toml

MAX_RULES_CHARS = 100_000


@dataclass(frozen=True)
class SavedRules:
    toml: str
    guardrails: TailoringGuardrails
    updated_at: str | None = None


def load_tailoring_rules(client: SupabaseRestClient, *, user_id: str) -> SavedRules | None:
    """The user's saved rules, or None when they have not written any."""

    rows = client.get_json("/rest/v1/tailoring_rules?" + urlencode({
        "select": "user_id,rules_toml,rules,rules_sha256,updated_at", "user_id": f"eq.{user_id}",
    }))
    if not isinstance(rows, list) or len(rows) > 1 or any(str(row.get("user_id")) != user_id for row in rows):
        raise PersistenceError("Supabase returned invalid tailoring rules data.")
    if not rows:
        return None
    row = rows[0]
    try:
        guardrails = guardrails_from_json(row.get("rules"))
    except ValueError as exc:
        raise PersistenceError("The saved tailoring rules could not be read; save them again on Profile.") from exc
    if guardrails.sha256() != row.get("rules_sha256"):
        raise PersistenceError("The saved tailoring rules do not match their checksum; save them again on Profile.")
    return SavedRules(toml=str(row.get("rules_toml") or ""), guardrails=guardrails, updated_at=row.get("updated_at"))


def save_tailoring_rules(client: SupabaseRestClient, *, user_id: str, toml: str) -> SavedRules | None:
    """Validate and store the rules exactly as typed; blank text deletes them.

    Raises GuardrailsError with every problem when the TOML is invalid, so the
    owner can fix it; nothing is stored then.
    """

    if len(toml) > MAX_RULES_CHARS:
        raise ValueError(f"The tailoring rules are longer than {MAX_RULES_CHARS:,} characters.")
    guardrails = parse_rules_toml(toml)
    if guardrails is None:
        client.request("DELETE", "/rest/v1/tailoring_rules?" + urlencode({"user_id": f"eq.{user_id}"}))
        return None
    payload: dict[str, Any] = {
        "user_id": user_id,
        "rules_toml": toml,
        "rules": guardrails.model_dump(mode="json"),
        "rules_sha256": guardrails.sha256(),
        "updated_at": datetime.now(UTC).isoformat(),
    }
    rows = client.json_request(
        "POST", "/rest/v1/tailoring_rules?on_conflict=user_id", payload,
        prefer="resolution=merge-duplicates,return=representation",
    )
    if not isinstance(rows, list) or len(rows) != 1 or str(rows[0].get("user_id")) != user_id:
        raise PersistenceError("The tailoring rules could not be saved for the current user.")
    return SavedRules(toml=toml, guardrails=guardrails, updated_at=rows[0].get("updated_at"))
