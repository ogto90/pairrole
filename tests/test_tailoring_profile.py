"""Base-CV upload stores guardrails; the owner confirms them (synthetic data only)."""

from pathlib import Path

import pytest

from matching.candidate_profile import representative_profile
from matching.candidate_profile_persistence import PersistenceError
from matching.cv_template import TEMPLATE_CONTRACT_VERSION
from matching.tailoring_guardrails import parse_guardrails
from tests.test_profile_page import VALID_TEX, FakeProfileClient
from ui.profile_data import confirm_tailoring_guardrails, save_and_parse_base_cv, tailoring_setup

TEMPLATE_CV = (Path(__file__).parent / "fixtures" / "cv_template_v1.tex").read_text(encoding="utf-8")
SHA = parse_guardrails(TEMPLATE_CV).sha256()


def parse(source, cv_id):
    # The parser receives the raw upload; it strips comments itself.
    return representative_profile().model_copy(update={"source_cv_version_id": cv_id})


def upload(client, data: bytes):
    save_and_parse_base_cv(client, user_id="user-a", filename="new.tex", data=data, parser=parse, model="test")
    return client.cvs[-1]


def test_setup_reports_guardrails_and_contract():
    setup = tailoring_setup(TEMPLATE_CV)
    assert setup["guardrails"].sha256() == SHA
    assert setup["contract"] == TEMPLATE_CONTRACT_VERSION and setup["contract_problems"] == []
    legacy = tailoring_setup(VALID_TEX.decode())
    assert legacy["guardrails"] is None and legacy["contract"] is None
    assert legacy["contract_problems"]


@pytest.mark.parametrize(("change", "message"), [
    (("% page_limit = 1", "% page_limit = ["), "TOML syntax error"),
    (('% role = "Lab Scanner"', '% role = "Nowhere"'), "do not match this CV"),
])
def test_malformed_or_mismatched_guardrails_reject_the_upload(change, message):
    client = FakeProfileClient()
    with pytest.raises(ValueError, match=message):
        upload(client, TEMPLATE_CV.replace(*change).encode())
    assert len(client.cvs) == 1  # nothing was stored


def test_upload_stores_unconfirmed_guardrails():
    row = upload(FakeProfileClient(), TEMPLATE_CV.encode())
    assert row["tailoring_guardrails_sha256"] == SHA
    assert row["tailoring_guardrails"]["page_limit"] == 1
    assert row["tailoring_guardrails_confirmed_at"] is None
    assert row["cv_template_contract"] == TEMPLATE_CONTRACT_VERSION


def test_reupload_keeps_confirmation_only_for_identical_guardrails():
    client = FakeProfileClient()
    client.cvs[0].update({"tailoring_guardrails_sha256": SHA, "tailoring_guardrails_confirmed_at": "2026-12-01T00:00:00Z"})
    same = upload(client, TEMPLATE_CV.replace("Example City", "Sample Town").encode())
    assert same["tailoring_guardrails_confirmed_at"] == "2026-12-01T00:00:00Z"
    changed = upload(client, TEMPLATE_CV.replace("% page_limit = 1", "% page_limit = 2").encode())
    assert changed["tailoring_guardrails_confirmed_at"] is None


def test_cv_without_a_block_stores_no_guardrails():
    row = upload(FakeProfileClient(), VALID_TEX)
    assert row["tailoring_guardrails"] is None and row["tailoring_guardrails_sha256"] is None
    assert row["cv_template_contract"] is None


class ConfirmClient:
    def __init__(self, rows):
        self.rows = rows
        self.requests = []

    def json_request(self, method, path, payload=None, *, prefer=None):
        self.requests.append((method, path, payload))
        return [row for row in self.rows if f"tailoring_guardrails_sha256=eq.{row['tailoring_guardrails_sha256']}" in path]


def test_confirmation_targets_exactly_the_reviewed_hash():
    client = ConfirmClient([{"id": 2, "user_id": "user-a", "tailoring_guardrails_sha256": SHA}])
    confirm_tailoring_guardrails(client, user_id="user-a", cv_version_id=2, sha256=SHA)
    method, path, payload = client.requests[0]
    assert method == "PATCH"
    assert "id=eq.2" in path and "user_id=eq.user-a" in path and "is_base=eq.true" in path
    assert f"tailoring_guardrails_sha256=eq.{SHA}" in path
    assert set(payload) == {"tailoring_guardrails_confirmed_at"}
    with pytest.raises(PersistenceError, match="changed or could not be confirmed"):
        confirm_tailoring_guardrails(client, user_id="user-a", cv_version_id=2, sha256="0" * 64)
    with pytest.raises(PersistenceError, match="Invalid"):
        confirm_tailoring_guardrails(client, user_id="user-a", cv_version_id=2, sha256="not-a-hash")
