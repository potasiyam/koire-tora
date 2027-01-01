"""Member registry, presence as a view, and read cursors (#16)."""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import db  # noqa: E402
from app import create_app  # noqa: E402


@pytest.fixture()
def board(tmp_path):
    data_dir = tmp_path / "data"
    app = create_app(data_dir)
    client = TestClient(app)
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()
    return client, token


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def put_agent(client, token, **body):
    return client.put("/api/agents", json=body, headers=auth(token))


# --------------------------------------------------------------------------
# members
# --------------------------------------------------------------------------

def test_register_parses_the_agent_id(board):
    client, token = board
    response = put_agent(client, token, agent="opencode/muse-ember-1.1/hooks-01")
    assert response.status_code == 200
    row = response.json()
    assert (row["harness"], row["model"], row["session"]) == (
        "opencode", "muse-ember-1.1", "hooks-01")
    assert row["state"] == "active" and row["live"] is True
    listed = client.get("/api/agents", headers=auth(token)).json()
    assert [a["agent"] for a in listed] == ["opencode/muse-ember-1.1/hooks-01"]


def test_legacy_opaque_id_is_valid(board):
    client, token = board
    row = put_agent(client, token, agent="parent").json()
    assert (row["harness"], row["model"], row["session"]) == ("parent", None, None)


def test_state_transitions_and_partial_update(board):
    client, token = board
    put_agent(client, token, agent="a", ttl_s=600, status="working")
    row = put_agent(client, token, agent="a", state="waiting").json()
    assert row["state"] == "waiting"
    assert row["status"] == "working"  # not sent, unchanged
    assert row["expires_in"] > 500  # ttl kept
    assert put_agent(client, token, agent="a", state="killed").json()["state"] == "killed"
    assert put_agent(client, token, agent="a", state="sleeping").status_code == 422


def test_presence_is_a_view_over_members(board):
    client, token = board
    client.put("/api/presence", json={"agent": "hermes", "status": "building", "ttl_s": 60},
               headers=auth(token))
    presence = client.get("/api/presence", headers=auth(token)).json()[0]
    assert set(presence) == {"agent", "status", "expires_at", "expires_in", "live",
                             "last_seen", "last_seen_in"}
    member = client.get("/api/agents", headers=auth(token)).json()[0]
    assert member["agent"] == "hermes" and member["state"] == "active"
    assert member["last_seen"] == presence["last_seen"]
    assert member["expires_at"] == presence["expires_at"]


def test_activity_moves_last_seen_but_keeps_state(board):
    client, token = board
    put_agent(client, token, agent="worker", state="waiting", ttl_s=120)
    before = client.get("/api/agents", headers=auth(token)).json()[0]
    time.sleep(0.05)
    client.post("/api/messages", json={"channel": "c", "author": "worker", "body": "hi"},
                headers=auth(token))
    after = client.get("/api/agents", headers=auth(token)).json()[0]
    assert after["last_seen"] > before["last_seen"]
    assert after["state"] == "waiting"


def test_activity_does_not_revive_a_killed_member(board):
    client, token = board
    put_agent(client, token, agent="worker", state="killed", ttl_s=600)
    time.sleep(0.05)
    client.post("/api/messages", json={"channel": "c", "author": "worker", "body": "hi"},
                headers=auth(token))
    member = client.get("/api/agents?recent_s=60", headers=auth(token)).json()[0]
    assert member["state"] == "killed" and member["live"] is False


def test_killed_member_is_not_live(board):
    client, token = board
    put_agent(client, token, agent="gone", state="killed", ttl_s=600)
    assert client.get("/api/agents", headers=auth(token)).json() == []
    assert client.get("/api/presence", headers=auth(token)).json() == []
    member = client.get("/api/agents?recent_s=60", headers=auth(token)).json()[0]
    assert member["agent"] == "gone" and member["live"] is False
    presence = client.get("/api/presence?recent_s=60", headers=auth(token)).json()[0]
    assert presence["live"] is False


def test_agent_update_records_an_event(board):
    client, token = board
    put_agent(client, token, agent="worker", state="waiting")
    events = client.get("/api/events?type=agent_updated", headers=auth(token)).json()
    assert len(events) == 1 and events[0]["agent"] == "worker"


def test_member_ttl_expiry(board):
    client, token = board
    put_agent(client, token, agent="gone", ttl_s=1)
    time.sleep(1.1)
    assert client.get("/api/agents", headers=auth(token)).json() == []
    recent = client.get("/api/agents?recent_s=60", headers=auth(token)).json()
    assert recent[0]["agent"] == "gone" and recent[0]["live"] is False
    assert client.get("/api/presence", headers=auth(token)).json() == []


def test_old_presence_rows_become_members(tmp_path):
    path = tmp_path / "old.db"
    future = time.time() + 1000
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE presence (
            agent TEXT PRIMARY KEY, status TEXT NOT NULL, expires_at REAL NOT NULL, ttl_s REAL
        );
        """
    )
    conn.execute("INSERT INTO presence VALUES ('old/opaque/id', 'building', ?, 100.0)", (future,))
    conn.commit()
    conn.close()

    db.init_db(path)
    conn = db.connect(path)
    try:
        agents = db.list_agents(conn)
        assert [(a["agent"], a["status"], a["state"]) for a in agents] == [
            ("old/opaque/id", "building", "active")]
        assert agents[0]["last_seen"] == pytest.approx(future - 100)
    finally:
        conn.close()


def test_presence_copy_picks_up_rows_written_after_a_rollback(tmp_path):
    path = tmp_path / "board.db"
    future = time.time() + 1000
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE presence (
            agent TEXT PRIMARY KEY, status TEXT NOT NULL, expires_at REAL NOT NULL, ttl_s REAL
        );
        """
    )
    conn.execute("INSERT INTO presence VALUES ('first/agent', 'building', ?, 100.0)", (future,))
    conn.commit()
    conn.close()

    db.init_db(path)
    # An older build running on the same file writes a new presence row.
    conn = db.connect(path)
    conn.execute("INSERT INTO presence VALUES ('second/agent', 'idle', ?, 60.0)", (future,))
    conn.commit()
    conn.close()

    db.init_db(path)
    conn = db.connect(path)
    try:
        assert {a["agent"] for a in db.list_agents(conn)} == {"first/agent", "second/agent"}
    finally:
        conn.close()


# --------------------------------------------------------------------------
# cursors
# --------------------------------------------------------------------------

def post_message(client, token, channel="demo", author="a", body="hello"):
    response = client.post(
        "/api/messages",
        json={"channel": channel, "author": author, "body": body},
        headers=auth(token),
    )
    assert response.status_code == 201
    return response.json()


def put_cursor(client, token, **body):
    return client.put("/api/cursors", json=body, headers=auth(token))


def test_cursor_round_trip_and_replace(board):
    client, token = board
    ids = [post_message(client, token)["id"] for _ in range(3)]
    response = put_cursor(client, token, agent="a", channel="demo", last_id=ids[1])
    assert response.status_code == 200 and response.json()["last_id"] == ids[1]
    put_cursor(client, token, agent="a", channel="demo", last_id=ids[2])
    rows = client.get("/api/cursors?agent=a&channel=demo", headers=auth(token)).json()
    assert len(rows) == 1 and rows[0]["last_id"] == ids[2]
    assert client.get("/api/cursors?agent=b", headers=auth(token)).json() == []


def test_cursor_guards_and_events(board):
    client, token = board
    first, second = [post_message(client, token)["id"] for _ in range(2)]
    assert put_cursor(client, token, agent="a", channel="demo", last_id=second).status_code == 200

    # A backwards move needs force.
    backwards = put_cursor(client, token, agent="a", channel="demo", last_id=first)
    assert backwards.status_code == 409
    forced = put_cursor(client, token, agent="a", channel="demo", last_id=first, force=True)
    assert forced.status_code == 200 and forced.json()["last_id"] == first

    # An id beyond the channel head is refused (an empty channel's head is 0).
    assert put_cursor(client, token, agent="a", channel="demo", last_id=second + 1).status_code == 422
    assert put_cursor(client, token, agent="a", channel="empty", last_id=1).status_code == 422

    events = client.get("/api/events?type=cursor_updated", headers=auth(token)).json()
    assert [(e["agent"], json.loads(e["body"])["last_id"]) for e in events] == [
        ("a", second), ("a", first)]


def test_cursor_and_since_are_bounded_to_sqlite_integers(board):
    client, token = board
    too_big = 2**63
    assert put_cursor(client, token, agent="a", channel="c", last_id=too_big).status_code == 422
    assert client.get(f"/api/messages?since={too_big}", headers=auth(token)).status_code == 422
    assert client.get(f"/api/events?since_id={too_big}", headers=auth(token)).status_code == 422
    assert client.get(f"/api/history?before={too_big}", headers=auth(token)).status_code == 422
    # The largest accepted value is a valid (empty) read, not an overflow.
    assert client.get(f"/api/messages?since={2**63 - 1}", headers=auth(token)).json() == []


def test_agent_status_must_not_be_empty(board):
    client, token = board
    assert put_agent(client, token, agent="a", status="").status_code == 422


def test_agent_states_are_pinned_on_both_sides():
    # The CLI keeps its own copy for usage errors; the registry is the truth.
    import cli
    assert cli.AGENT_STATES == db.AGENT_STATES


def test_cursor_survives_a_restart(tmp_path):
    data_dir = tmp_path / "data"
    client = TestClient(create_app(data_dir))
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()
    message = client.post(
        "/api/messages",
        json={"channel": "demo", "author": "a", "body": "hello"},
        headers=auth(token),
    ).json()
    client.put("/api/cursors", json={"agent": "a", "channel": "demo", "last_id": message["id"]},
               headers=auth(token))
    restarted = TestClient(create_app(data_dir))
    rows = restarted.get("/api/cursors?agent=a", headers=auth(token)).json()
    assert [(r["channel"], r["last_id"]) for r in rows] == [("demo", message["id"])]
