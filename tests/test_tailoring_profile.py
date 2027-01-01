"""Tailoring rules live on Profile, not in the CV file (synthetic data only)."""

from pathlib import Path

import pytest

from matching.candidate_profile import representative_profile
from matching.candidate_profile_persistence import PersistenceError
from matching.cv_template import TEMPLATE_CONTRACT_VERSION
from matching.tailoring_guardrails import GuardrailsError, extract_guardrails_block, parse_guardrails
from matching.tailoring_rules import MAX_RULES_CHARS, load_tailoring_rules, save_tailoring_rules
from tests.test_profile_page import VALID_TEX, FakeProfileClient
from ui.profile_data import save_and_parse_base_cv, tailoring_setup

TEMPLATE_CV = (Path(__file__).parent / "fixtures" / "cv_template_v1.tex").read_text(encoding="utf-8")
RULES_TOML = extract_guardrails_block(TEMPLATE_CV) or ""


def parse(source, cv_id):
    # The parser receives the raw upload; it strips comments itself.
    return representative_profile().model_copy(update={"source_cv_version_id": cv_id})


def upload(client, data: bytes):
    save_and_parse_base_cv(client, user_id="user-a", filename="new.tex", data=data, parser=parse, model="test")
    return client.cvs[-1]


def test_setup_reports_only_the_template_contract():
    assert tailoring_setup(TEMPLATE_CV) == {"contract": TEMPLATE_CONTRACT_VERSION, "contract_problems": []}
    plain = tailoring_setup(VALID_TEX.decode())
    assert plain["contract"] is None and plain["contract_problems"]


@pytest.mark.parametrize("data", [
    TEMPLATE_CV,
    TEMPLATE_CV.replace("% page_limit = 1", "% page_limit = ["),  # a broken block no longer matters
    TEMPLATE_CV.replace('% role = "Lab Scanner"', '% role = "Nowhere"'),
])
def test_upload_ignores_rules_in_the_cv_file(data):
    client = FakeProfileClient()
    row = upload(client, data.encode())
    assert row["cv_template_contract"] == TEMPLATE_CONTRACT_VERSION
    assert not row.get("tailoring_guardrails") and not row.get("tailoring_guardrails_sha256")
    assert client.rules_rows == []


def test_rules_are_saved_as_typed_and_read_back():
    client = FakeProfileClient()
    saved = save_tailoring_rules(client, user_id="user-a", toml=RULES_TOML)
    assert saved is not None and saved.guardrails == parse_guardrails(TEMPLATE_CV)
    [row] = client.rules_rows
    assert row["user_id"] == "user-a" and row["rules_toml"] == RULES_TOML
    assert row["rules_sha256"] == saved.guardrails.sha256()
    loaded = load_tailoring_rules(client, user_id="user-a")
    assert loaded is not None and loaded.toml == RULES_TOML and loaded.guardrails == saved.guardrails
    assert load_tailoring_rules(client, user_id="user-b") is None


def test_saving_again_replaces_and_blank_text_removes_the_rules():
    client = FakeProfileClient()
    save_tailoring_rules(client, user_id="user-a", toml=RULES_TOML)
    save_tailoring_rules(client, user_id="user-a", toml="version = 1\nspelling = \"en-GB\"\npage_limit = 2\n")
    [row] = client.rules_rows
    assert row["rules"]["spelling"] == "en-GB"
    assert save_tailoring_rules(client, user_id="user-a", toml="  \n") is None
    assert client.rules_rows == []


@pytest.mark.parametrize(("toml", "problem"), [
    ("version = 1\npage_limit = [", "TOML syntax error"),
    ("version = 1\nspelling = \"en-US\"\npage_limit = 9\n", "page_limit"),
    ("version = 1\nspelling = \"en-US\"\npage_limit = 1\nsurprise = true\n", "unknown key surprise"),
])
def test_invalid_rules_are_not_saved(toml, problem):
    client = FakeProfileClient()
    with pytest.raises(GuardrailsError) as raised:
        save_tailoring_rules(client, user_id="user-a", toml=toml)
    assert any(problem in item for item in raised.value.problems)
    assert client.rules_rows == []


def test_overlong_rules_are_refused():
    with pytest.raises(ValueError, match="longer than"):
        save_tailoring_rules(FakeProfileClient(), user_id="user-a", toml="#" * (MAX_RULES_CHARS + 1))


def test_tampered_rules_are_not_used():
    client = FakeProfileClient()
    save_tailoring_rules(client, user_id="user-a", toml=RULES_TOML)
    client.rules_rows[0]["rules"]["page_limit"] = 4
    with pytest.raises(PersistenceError, match="checksum"):
        load_tailoring_rules(client, user_id="user-a")
