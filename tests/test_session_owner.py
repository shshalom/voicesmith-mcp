"""A server records its client, and claims the session ID its client's hook left before it registered."""

import json
import time

import pytest

import session_registry


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(session_registry, "_sessions_path", lambda: tmp_path / "sessions.json")
    monkeypatch.setattr(session_registry, "_run_dir", lambda: tmp_path)
    return tmp_path


def write_notes(home, notes):
    (home / "pending-sessions.json").write_text(json.dumps(notes))


def test_a_registered_server_records_its_client(home):
    session = session_registry.register_session("Nova", "af_nova", host="4242@Tue 09:00")
    stored = json.loads((home / "sessions.json").read_text())["sessions"]
    assert session["host"] == "4242@Tue 09:00"
    assert stored[0]["host"] == "4242@Tue 09:00"


def test_a_server_claims_the_note_its_own_client_left(home):
    write_notes(home, [
        {"session_id": "other-sid", "ancestors": [900, 1], "at": time.time()},
        {"session_id": "my-sid", "ancestors": [700, 4242, 1], "at": time.time()},
    ])
    assert session_registry.claim_pending_session_id("4242@Tue 09:00") == "my-sid"
    left = json.loads((home / "pending-sessions.json").read_text())
    assert [n["session_id"] for n in left] == ["other-sid"]


def test_a_server_ignores_notes_from_other_clients(home):
    write_notes(home, [{"session_id": "other-sid", "ancestors": [900, 1], "at": time.time()}])
    assert session_registry.claim_pending_session_id("4242@Tue 09:00") is None


def test_a_note_older_than_ten_minutes_is_not_claimed(home):
    write_notes(home, [{"session_id": "old-sid", "ancestors": [4242], "at": time.time() - 601}])
    assert session_registry.claim_pending_session_id("4242@Tue 09:00") is None


def test_the_newest_note_from_the_client_wins(home):
    write_notes(home, [
        {"session_id": "before-clear", "ancestors": [4242], "at": time.time() - 30},
        {"session_id": "after-clear", "ancestors": [4242], "at": time.time()},
    ])
    assert session_registry.claim_pending_session_id("4242@Tue 09:00") == "after-clear"


def test_no_host_or_no_notes_claims_nothing(home):
    assert session_registry.claim_pending_session_id(None) is None
    assert session_registry.claim_pending_session_id("4242@Tue 09:00") is None


def test_malformed_notes_are_skipped_without_raising(home):
    (home / "pending-sessions.json").write_text(json.dumps([
        {"session_id": "bad-at", "ancestors": [4242], "at": "yesterday"},
        {"session_id": "bad-ancestors", "ancestors": 4242, "at": time.time()},
        "not a note",
        {"session_id": "good", "ancestors": [4242], "at": time.time() - 5},
    ]))
    assert session_registry.claim_pending_session_id("4242@Tue 09:00") == "good"


def test_an_unparseable_host_claims_nothing(home):
    write_notes(home, [{"session_id": "x", "ancestors": [4242], "at": time.time()}])
    assert session_registry.claim_pending_session_id("not-a-pid") is None
