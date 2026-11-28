from matching.candidate_profile_persistence import PersistenceError
from ui.errors import user_facing_error


def test_raw_supabase_request_details_are_hidden():
    message = user_facing_error(PersistenceError(
        'Supabase POST /rest/v1/cv_versions failed with HTTP 400: {"code":"23505","details":"secret"}'
    ))
    assert "rest/v1" not in message and "secret" not in message
    assert "database request failed" in message


def test_missing_cv_points_to_profile():
    message = user_facing_error(PersistenceError("Expected exactly one active base CV for user abc; found 0."))
    assert "Profile page" in message and "abc" not in message


def test_other_messages_pass_through():
    assert user_facing_error(ValueError("Add a job title.")) == "Add a job title."
