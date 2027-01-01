import copy
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

import ui.profile as profile_ui
from matching.candidate_profile import (
    CandidateProfile,
    representative_profile,
)
from matching.candidate_profile_persistence import PARSER_VERSION, PersistenceError
from matching.holistic_matcher import candidate_projection_sha256
from ui.profile_data import (
    base_cv_source_filename,
    save_and_parse_base_cv,
    save_job_preferences,
    validate_latex_upload,
)

VALID_TEX = b"""\\documentclass{article}
\\begin{document}
This is a complete candidate CV document with enough text to be meaningful.
\\end{document}
"""


class FakeProfileClient:
    def __init__(self):
        self.cvs = [{
            "id": 1, "user_id": "user-a", "label": "old.tex", "file_path": "user-a/base/old.tex",
            "storage_bucket": "cv-artifacts", "is_base": True, "is_active": True,
            "created_at": "2026-01-01T00:00:00Z", "notes": None,
        }]
        old_profile = representative_profile().model_copy(update={"source_cv_version_id": 1})
        self.profiles = [{
            "id": 11, "user_id": "user-a", "cv_version_id": 1,
            "profile_json": old_profile.model_dump(mode="json"), "is_active": True,
        }]
        self.storage = {("cv-artifacts", "user-a/base/old.tex"): VALID_TEX}
        self.search_rows = []
        self.rules_rows = []
        self.fail_carry = False
        self.writes = []
        self.next_cv = 2
        self.next_profile = 12

    def list_base_cvs(self, user_id):
        return [copy.deepcopy(row) for row in self.cvs if row["user_id"] == user_id]

    def list_active_profiles_for_user(self, user_id):
        return [copy.deepcopy(row) for row in self.profiles if row["user_id"] == user_id and row["is_active"]]

    def list_profiles(self, user_id, cv_version_id):
        return [copy.deepcopy(row) for row in self.profiles if row["user_id"] == user_id and row["cv_version_id"] == cv_version_id]

    def get_json(self, path):
        if "/search_profiles?" in path:
            return [copy.deepcopy(row) for row in self.search_rows if row["user_id"] in path]
        if "/tailoring_rules?" in path:
            return [copy.deepcopy(row) for row in self.rules_rows if f"user_id=eq.{row['user_id']}" in path]
        raise AssertionError(path)

    def upload_storage_object(self, bucket, path, data, *, content_type):
        self.storage[(bucket, path)] = data

    def download_storage_object(self, bucket, path):
        return self.storage[(bucket, path)]

    def delete_storage_object(self, bucket, path):
        self.storage.pop((bucket, path), None)

    def json_request(self, method, path, payload=None, *, prefer=None):
        self.writes.append((method, path, copy.deepcopy(payload)))
        if path == "/rest/v1/cv_versions" and method == "POST":
            row = {"id": self.next_cv, "created_at": "2026-10-05T00:00:00Z", **payload}
            self.next_cv += 1
            self.cvs.append(row)
            return [copy.deepcopy(row)]
        if path == "/rest/v1/candidate_profiles" and method == "POST":
            row = {"id": self.next_profile, **payload}
            self.next_profile += 1
            self.profiles.append(row)
            return [copy.deepcopy(row)]
        if path == "/rest/v1/tailoring_rules?on_conflict=user_id" and method == "POST":
            self.rules_rows = [row for row in self.rules_rows if row["user_id"] != payload["user_id"]] + [copy.deepcopy(payload)]
            return [copy.deepcopy(payload)]
        if path == "/rest/v1/search_profiles" and method == "POST":
            row = {"id": len(self.search_rows) + 1, **payload}
            self.search_rows.append(row)
            return [copy.deepcopy(row)]
        if path.startswith("/rest/v1/cv_versions?") and method == "PATCH" and "source_cv_version_id=eq." in path:
            if self.fail_carry:
                raise PersistenceError("carry failed")
            filters = {key: value[0].removeprefix("eq.") for key, value in parse_qs(path.split("?", 1)[1]).items()}
            assert set(filters) == {"user_id", "is_base", "source_cv_version_id"} and filters["is_base"] == "false"
            for row in self.cvs:
                if (row["user_id"], row["is_base"], str(row.get("source_cv_version_id"))) == (filters["user_id"], False, filters["source_cv_version_id"]):
                    row.update(payload)
            return None
        if path.startswith("/rest/v1/cv_versions?") and method == "PATCH":
            cv_id = int(path.split("id=eq.", 1)[1].split("&", 1)[0])
            row = next(row for row in self.cvs if row["id"] == cv_id and row["user_id"] == "user-a")
            row.update(payload)
            return [copy.deepcopy(row)]
        if path.startswith("/rest/v1/candidate_profiles?") and method == "PATCH":
            profile_id = int(path.split("id=eq.", 1)[1].split("&", 1)[0])
            row = next(row for row in self.profiles if row["id"] == profile_id and row["user_id"] == "user-a")
            row.update(payload)
            return [copy.deepcopy(row)]
        if path.startswith("/rest/v1/search_profiles?") and method == "PATCH":
            row = self.search_rows[0]
            row.update(payload)
            return [copy.deepcopy(row)]
        raise AssertionError((method, path))

    def request(self, method, path, **kwargs):
        self.writes.append((method, path, kwargs))
        if method == "DELETE" and "/tailoring_rules?" in path:
            self.rules_rows = [row for row in self.rules_rows if f"user_id=eq.{row['user_id']}" not in path]
        if method == "DELETE" and "/cv_versions?" in path:
            cv_id = int(path.split("id=eq.", 1)[1].split("&", 1)[0])
            self.cvs = [row for row in self.cvs if row["id"] != cv_id]
        return 204, b""

    def set_cv_active(self, cv_id, user_id, active):
        row = next(row for row in self.cvs if row["id"] == cv_id and row["user_id"] == user_id)
        if active and any(row["user_id"] == user_id and row["is_base"] and row["is_active"] and row["id"] != cv_id for row in self.cvs):
            raise PersistenceError("active CV conflict")
        row["is_active"] = active

    def set_active(self, profile_id, active, *, user_id=None):
        row = next(row for row in self.profiles if row["id"] == profile_id and (user_id is None or row["user_id"] == user_id))
        if active and any(item["user_id"] == row["user_id"] and item["cv_version_id"] == row["cv_version_id"] and item["is_active"] and item["id"] != profile_id for item in self.profiles):
            raise PersistenceError("active profile conflict")
        row["is_active"] = active

    def insert_profile(self, payload):
        row = {"id": self.next_profile, **payload}
        self.next_profile += 1
        self.profiles.append(row)
        return copy.deepcopy(row)

    def resolve_active_base_cv(self, user_id):
        rows = [row for row in self.cvs if row["user_id"] == user_id and row["is_base"] and row["is_active"]]
        if len(rows) != 1:
            raise PersistenceError("active CV count mismatch")
        return type("CV", (), {"id": rows[0]["id"]})()


def test_base_cv_source_filename_is_safe_and_keeps_tex_extension():
    assert base_cv_source_filename({"label": "resume.tex", "file_path": "u/base/abc-resume.tex"}) == "resume.tex"
    assert base_cv_source_filename({"label": "My CV 2026", "file_path": "u/base/x.tex"}) == "My_CV_2026.tex"
    assert base_cv_source_filename({"label": "../../etc/passwd"}) == "passwd.tex"
    assert base_cv_source_filename({"label": None, "file_path": "base/main_example.tex"}) == "main_example.tex"
    assert base_cv_source_filename({"label": "...", "file_path": ""}) == "base_cv.tex"


def test_valid_tex_requires_real_document_structure():
    assert validate_latex_upload("resume.tex", VALID_TEX).startswith("\\documentclass")
    for filename, data in [("resume.pdf", VALID_TEX), ("resume.tex", b""), ("resume.tex", b"% \\documentclass{article}\n" * 20)]:
        with pytest.raises(ValueError):
            validate_latex_upload(filename, data)
    with pytest.raises(ValueError, match="binary"):
        validate_latex_upload("resume.tex", b"\\documentclass{article}\x00")


def test_parse_failure_keeps_old_pair_active_and_cleans_uploaded_draft():
    client = FakeProfileClient()

    def fail_parse(source, cv_id):
        raise RuntimeError("parse failed")

    with pytest.raises(RuntimeError, match="parse failed"):
        save_and_parse_base_cv(client, user_id="user-a", filename="new.tex", data=VALID_TEX, parser=fail_parse, model="test")
    assert [row["id"] for row in client.cvs if row["is_active"]] == [1]
    assert [row["id"] for row in client.profiles if row["is_active"]] == [11]
    assert len(client.cvs) == 1
    assert len(client.storage) == 1


def test_success_activates_new_cv_profile_and_preserves_old_history():
    client = FakeProfileClient()

    def parse(source, cv_id):
        return representative_profile().model_copy(update={"source_cv_version_id": cv_id})

    result = save_and_parse_base_cv(client, user_id="user-a", filename="new.tex", data=VALID_TEX, parser=parse, model="test")
    active_cvs = [row for row in client.cvs if row["is_active"]]
    active_profiles = [row for row in client.profiles if row["is_active"]]
    assert result["cv_version_id"] == active_cvs[0]["id"] == 2
    assert result["candidate_profile_id"] == active_profiles[0]["id"] == 12
    assert client.cvs[0]["is_active"] is False
    assert client.profiles[0]["is_active"] is False
    assert len(client.cvs) == 2 and len(client.profiles) == 2
    assert client.storage[("cv-artifacts", client.cvs[1]["file_path"])] == VALID_TEX
    assert result["input_sha256"]


def _reusable_client(**row_updates):
    client = FakeProfileClient()
    client.profiles[0].update({
        # Real uploads store the schema version the parser reports ("1.0"),
        # not the code's current schema constant.
        "schema_version": "1.0", "parser_version": PARSER_VERSION, "model": "test",
        **row_updates,
    })
    return client


def _comment_only_edit(data):
    return b"% private note\n" + data.replace(b"\\begin{document}\n", b"\\begin{document}\n% [guardrails]\n%   page_limit = 2\n")


def _parse_and_count(calls):
    def parse(source, cv_id):
        calls.append(cv_id)
        return representative_profile().model_copy(update={"source_cv_version_id": cv_id})
    return parse


def test_comment_only_upload_reuses_the_active_profile_without_parsing():
    client = _reusable_client()
    calls = []
    result = save_and_parse_base_cv(
        client, user_id="user-a", filename="new.tex", data=_comment_only_edit(VALID_TEX),
        parser=_parse_and_count(calls), model="test",
    )
    assert calls == []
    assert result["profile_reused"] is True
    old, new = client.profiles
    assert new["id"] == result["candidate_profile_id"] and new["is_active"] and not old["is_active"]
    assert new["profile_json"]["source_cv_version_id"] == result["cv_version_id"] == 2
    old_profile = CandidateProfile.model_validate(old["profile_json"])
    new_profile = CandidateProfile.model_validate(new["profile_json"])
    assert new_profile.model_copy(update={"source_cv_version_id": 1}) == old_profile
    assert candidate_projection_sha256(new_profile) == candidate_projection_sha256(old_profile)


@pytest.mark.parametrize(
    ("data", "row_updates"),
    [
        (VALID_TEX.replace(b"meaningful.", b"meaningful and new."), {}),
        (VALID_TEX, {"parser_version": "older"}),
        (VALID_TEX, {"model": "other-model"}),
        (VALID_TEX, {"profile_json": {"not": "a profile"}}),
    ],
    ids=["visible-text-changed", "parser-version", "model", "invalid-profile"],
)
def test_upload_parses_again_unless_the_old_profile_is_safe_to_reuse(data, row_updates):
    client = _reusable_client(**row_updates)
    calls = []
    result = save_and_parse_base_cv(client, user_id="user-a", filename="new.tex", data=data, parser=_parse_and_count(calls), model="test")
    assert calls == [2]
    assert result["profile_reused"] is False


def _with_tailored_cvs(client):
    client.cvs += [
        {"id": 90, "user_id": "user-a", "is_base": False, "is_active": False, "job_id": 5, "source_cv_version_id": 1},
        {"id": 91, "user_id": "user-a", "is_base": False, "is_active": False, "job_id": 6, "source_cv_version_id": 77},
        {"id": 92, "user_id": "user-b", "is_base": False, "is_active": False, "job_id": 5, "source_cv_version_id": 1},
    ]
    return client


def _sources(client):
    return {row["id"]: row["source_cv_version_id"] for row in client.cvs if not row["is_base"]}


@pytest.mark.parametrize("row_updates", [{}, {"parser_version": "older"}], ids=["profile-reused", "profile-parsed-again"])
def test_comment_only_upload_keeps_tailored_cvs_with_the_active_cv(row_updates):
    client = _with_tailored_cvs(_reusable_client(**row_updates))
    legacy = {"tailoring_guardrails": {"version": 1}, "tailoring_guardrails_sha256": "a" * 64, "tailoring_guardrails_confirmed_at": "2026-12-01"}
    client.cvs[0].update(legacy)
    result = save_and_parse_base_cv(
        client, user_id="user-a", filename="new.tex", data=_comment_only_edit(VALID_TEX), parser=_parse_and_count([]), model="test",
    )
    assert result["tailored_cvs_carried"] is True
    # Only this user's CVs made from the replaced version move.
    assert _sources(client) == {90: result["cv_version_id"], 91: 77, 92: 1}
    new = next(row for row in client.cvs if row["id"] == result["cv_version_id"])
    assert {key: new[key] for key in legacy} == legacy


def test_visible_change_leaves_tailored_cvs_with_the_old_version():
    client = _with_tailored_cvs(_reusable_client())
    client.cvs[0]["tailoring_guardrails"] = {"version": 1}
    data = VALID_TEX.replace(b"meaningful.", b"meaningful and new.")
    result = save_and_parse_base_cv(client, user_id="user-a", filename="new.tex", data=data, parser=_parse_and_count([]), model="test")
    assert result["tailored_cvs_carried"] is None
    assert _sources(client) == {90: 1, 91: 77, 92: 1}
    assert "tailoring_guardrails" not in next(row for row in client.cvs if row["id"] == result["cv_version_id"])


def test_failed_carry_over_does_not_fail_the_upload():
    client = _with_tailored_cvs(_reusable_client())
    client.fail_carry = True
    result = save_and_parse_base_cv(client, user_id="user-a", filename="new.tex", data=VALID_TEX, parser=_parse_and_count([]), model="test")
    assert result["tailored_cvs_carried"] is False
    assert [row["id"] for row in client.cvs if row["is_active"]] == [result["cv_version_id"]]
    assert _sources(client)[90] == 1


def test_unreadable_old_cv_falls_back_to_parsing():
    client = _reusable_client()
    client.storage.pop(("cv-artifacts", "user-a/base/old.tex"))
    calls = []
    result = save_and_parse_base_cv(client, user_id="user-a", filename="new.tex", data=VALID_TEX, parser=_parse_and_count(calls), model="test")
    assert calls == [2]
    assert result["profile_reused"] is False


def test_search_preference_save_preserves_unedited_values_and_scopes_owner():
    client = FakeProfileClient()
    row = {
        "id": 3, "user_id": "user-a", "name": "Existing", "is_active": True,
        "definition": {"target_titles": ["Engineer"], "work_models": ["remote"], "custom_future_field": {"keep": True}},
    }
    client.search_rows = [copy.deepcopy(row)]
    saved = save_job_preferences(client, user_id="user-a", row=row, definition_updates={"target_titles": ["Product Manager"]})
    assert saved["definition"]["target_titles"] == ["Product Manager"]
    assert saved["definition"]["work_models"] == ["remote"]
    assert saved["definition"]["custom_future_field"] == {"keep": True}
    method, path, _ = client.writes[-1]
    assert method == "PATCH" and "user_id=eq.user-a" in path and "id=eq.3" in path
    before = len(client.writes)
    with pytest.raises(PersistenceError, match="current user's active SearchProfile"):
        save_job_preferences(client, user_id="user-b", row=row, definition_updates={"target_titles": []})
    assert len(client.writes) == before


def test_first_search_profile_is_created_only_after_explicit_save():
    client = FakeProfileClient()
    saved = save_job_preferences(
        client, user_id="user-b", row=None,
        definition_updates={"target_titles": ["Product Manager"], "work_models": ["remote"]},
    )
    assert saved["user_id"] == "user-b"
    assert saved["is_active"] is True
    assert saved["definition"]["target_titles"] == ["Product Manager"]
    assert len(client.search_rows) == 1
    assert client.writes[-1][0:2] == ("POST", "/rest/v1/search_profiles")


def test_profile_page_renders_for_owner_without_openai_or_writes():
    from streamlit.testing.v1 import AppTest

    profile_ui._APPTEST_CLIENT = FakeProfileClient()
    app = AppTest.from_function(profile_ui._render_profile_app_test, default_timeout=10).run()
    assert not app.exception
    assert any("Profile" in str(item.value) for item in app.title)
    assert profile_ui._APPTEST_CLIENT.writes == []


def test_profile_context_is_cached_until_data_revision_changes(monkeypatch):
    from ui import profile_data

    calls = []
    monkeypatch.setattr(profile_data, "_load_profile_context_uncached", lambda client, user_id: calls.append(user_id) or {"user": user_id})
    profile_data._load_profile_context_cached.clear()
    client = SimpleNamespace(base_url="https://supabase.example")

    first = profile_data.load_profile_context(client, "user-cache-test")
    second = profile_data.load_profile_context(client, "user-cache-test")

    assert first == second == {"user": "user-cache-test"}
    assert calls == ["user-cache-test"]


def test_profile_data_queries_do_not_return_another_users_cv():
    client = FakeProfileClient()
    assert client.list_base_cvs("user-b") == []
    assert client.list_profiles("user-b", 1) == []


def test_candidate_preview_does_not_render_internal_evidence_labels():
    profile = representative_profile()
    rendered = repr(profile_ui.candidate_preview_data(profile))
    assert "skills_only" not in rendered
    assert "production_ownership" not in rendered
    assert "Vulnerability Management" in rendered


def _parse_task_app(task, *, page_key=None):
    from streamlit.testing.v1 import AppTest

    profile_ui._APPTEST_CLIENT = FakeProfileClient()
    profile_ui._APPTEST_PAGE_KEY = page_key
    app = AppTest.from_function(profile_ui._render_profile_app_test, default_timeout=10)
    if task is not None:
        app.session_state[profile_ui._CV_PARSE_TASK] = {"user_id": "user-a", "old_cv_id": 1, "started_at": 0.0, **task}
    return app


def test_running_parse_shows_progress_and_locks_the_upload():
    from concurrent.futures import Future

    app = _parse_task_app({"future": Future()}).run()
    assert not app.exception
    assert any("Parsing CV" in item.value for item in app.info)
    assert not [button for button in app.button if button.key == "profile_save_parse"]
    assert profile_ui._CV_PARSE_TASK in app.session_state


def test_finished_parse_reports_success_and_primes_the_page_cache():
    from concurrent.futures import Future

    future = Future()
    future.set_result({"cv_version_id": 2})
    key = ("https://supabase.example", "user-a", "Profile")
    app = _parse_task_app({"future": future}, page_key=key).run()
    assert not app.exception
    assert any("CV and CandidateProfile updated" in item.value for item in app.success)
    assert profile_ui._CV_PARSE_TASK not in app.session_state
    assert app.session_state["profile_cv_upload_nonce"] == 1
    assert app.session_state["page_read_tasks"][key]["future"].done()


def test_failed_parse_keeps_the_upload_and_reports_the_error():
    from concurrent.futures import Future

    future = Future()
    future.set_exception(RuntimeError("parse failed"))
    app = _parse_task_app({"future": future}).run()
    assert not app.exception
    assert any("CV replacement failed" in item.value and "parse failed" in item.value for item in app.error)
    assert profile_ui._CV_PARSE_TASK not in app.session_state
    assert "profile_cv_upload_nonce" not in app.session_state


def test_cv_parser_client_has_a_bounded_timeout(monkeypatch):
    import openai

    from matching import cv_parser

    seen = {}
    monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: seen.update(kwargs) or object())
    cv_parser._build_client()
    assert seen == {"timeout": cv_parser.OPENAI_REQUEST_TIMEOUT_SECONDS, "max_retries": cv_parser.OPENAI_MAX_RETRIES}
    assert cv_parser.OPENAI_REQUEST_TIMEOUT_SECONDS < 600
