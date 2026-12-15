"""Event store and event recording: schema, record_event, list_events, and
the events emitted by message / claim / presence state changes.
"""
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
def conn(tmp_path):
    path = db.init_db(tmp_path / "board.db")
    connection = db.connect(path)
    yield connection
    connection.close()


@pytest.fixture()
def board(tmp_path):
    data_dir = tmp_path / "data"
    client = TestClient(create_app(data_dir))
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()
    return client, token, data_dir


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def read_events(data_dir: Path, **kwargs):
    connection = db.connect(data_dir / "board.db")
    try:
        return db.list_events(connection, **kwargs)
    finally:
        connection.close()


# --------------------------------------------------------------------------
# 1. schema and data layer
# --------------------------------------------------------------------------

def test_events_schema_autoincrement_check_and_indexes(conn):
    tables = {
        r["name"]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert "events" in tables
    assert [r["name"] for r in conn.execute("PRAGMA table_info(events)")] == [
        "id", "ts", "agent", "type", "channel", "to_agent", "parent_id", "status", "body",
    ]
    ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'events'").fetchone()[0]
    assert "AUTOINCREMENT" in ddl.upper()
    indexes = {r["name"] for r in conn.execute("PRAGMA index_list(events)")}
    assert {"idx_events_type_id", "idx_events_to_agent_id"} <= indexes

    db.record_event(conn, type="ping", agent="alice", status="ACK")
    with pytest.raises(sqlite3.IntegrityError):
        db.record_event(conn, type="ping", agent="alice", status="IN_PROGRESS")


def test_messages_migration_check_and_unique_client_ref(conn):
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
    assert {"status", "client_ref"} <= columns

    with_status = (
        "INSERT INTO messages(channel, author, body, created_at, status)"
        " VALUES ('c', 'a', 'b', 't', ?)"
    )
    conn.execute(with_status, ("ACK",))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(with_status, ("IN_PROGRESS",))

    with_ref = (
        "INSERT INTO messages(channel, author, body, created_at, client_ref)"
        " VALUES ('c', ?, 'b', 't', 'run-1')"
    )
    conn.execute(with_ref, ("alice",))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(with_ref, ("alice",))
    conn.execute(with_ref, ("bob",))  # the reference is scoped per agent


def test_init_db_migration_is_idempotent(tmp_path):
    path = db.init_db(tmp_path / "board.db")
    db.init_db(path)
    connection = db.connect(path)
    try:
        columns = [r["name"] for r in connection.execute("PRAGMA table_info(messages)")]
        assert columns.count("status") == 1
        assert columns.count("client_ref") == 1
    finally:
        connection.close()


def test_record_event_joins_open_transaction_and_rolls_back(conn):
    conn.execute("BEGIN IMMEDIATE")
    db.record_event(conn, type="claim_acquired", agent="alice")
    assert conn.in_transaction
    conn.execute("ROLLBACK")
    assert db.list_events(conn) == []

    conn.execute("BEGIN IMMEDIATE")
    event_id = db.record_event(conn, type="claim_acquired", agent="alice")
    conn.execute("COMMIT")
    assert [e["id"] for e in db.list_events(conn)] == [event_id]


def test_list_events_filters_order_and_limit(conn):
    ids = []
    conn.execute("BEGIN IMMEDIATE")
    for i in range(5):
        ids.append(
            db.record_event(
                conn,
                type="claim_acquired" if i % 2 else "message_posted",
                agent="alice" if i < 3 else "bob",
                channel="ops" if i == 0 else None,
                to_agent="bob" if i == 4 else None,
            )
        )
    conn.execute("COMMIT")

    assert [e["id"] for e in db.list_events(conn)] == ids
    assert [e["id"] for e in db.list_events(conn, since_id=ids[1])] == ids[2:]
    assert [e["id"] for e in db.list_events(conn, limit=2)] == ids[:2]
    assert [e["id"] for e in db.list_events(conn, type="claim_acquired")] == [ids[1], ids[3]]
    assert [e["id"] for e in db.list_events(conn, to_agent="bob")] == [ids[4]]
    assert db.list_events(conn, since_id=ids[-1]) == []


# --------------------------------------------------------------------------
# 2. record state changes
# --------------------------------------------------------------------------

def test_message_post_records_exactly_one_event(board):
    client, token, data_dir = board
    r = client.post(
        "/api/messages",
        json={"channel": "general", "author": "alice", "body": "hello"},
        headers=auth(token),
    )
    assert r.status_code == 201
    message = r.json()

    events = read_events(data_dir)
    assert len(events) == 1
    event = events[0]
    assert event["type"] == "message_posted"
    assert event["agent"] == "alice"
    assert event["channel"] == "general"
    assert json.loads(event["body"])["message_id"] == message["id"]
    assert event["status"] is None


def test_message_post_rolls_back_when_event_write_fails(board, monkeypatch):
    client, token, data_dir = board

    def boom(*args, **kwargs):
        raise RuntimeError("event write failed")

    monkeypatch.setattr(db, "record_event", boom)
    with pytest.raises(RuntimeError):
        client.post(
            "/api/messages",
            json={"channel": "general", "author": "alice", "body": "hello"},
            headers=auth(token),
        )

    connection = db.connect(data_dir / "board.db")
    try:
        assert connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    finally:
        connection.close()


def test_claim_acquired_renewed_released_events(conn):
    db.acquire_claim(conn, "gpu", "alice", ttl_s=60)
    assert [(e["type"], e["agent"]) for e in db.list_events(conn)] == [
        ("claim_acquired", "alice")
    ]

    db.acquire_claim(conn, "gpu", "alice", ttl_s=120)
    assert [e["type"] for e in db.list_events(conn)] == ["claim_acquired", "claim_renewed"]

    db.release_claim(conn, "gpu", owner="alice")
    assert [e["type"] for e in db.list_events(conn)] == [
        "claim_acquired", "claim_renewed", "claim_released",
    ]


def test_release_failures_leave_no_event(conn):
    db.acquire_claim(conn, "deploy", "alice", ttl_s=60)

    with pytest.raises(db.ClaimConflict):
        db.release_claim(conn, "deploy", owner="bob")
    assert [e["type"] for e in db.list_events(conn)] == ["claim_acquired"]

    with pytest.raises(db.ClaimNotFound):
        db.release_claim(conn, "missing", owner="alice")
    assert [e["type"] for e in db.list_events(conn)] == ["claim_acquired"]


def test_expired_claim_takeover_records_expired_then_acquired(conn):
    now = time.time()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        "INSERT INTO claims(name, owner, note, acquired_at, expires_at)"
        " VALUES ('job', 'alice', NULL, ?, ?)",
        (now - 100, now - 10),
    )
    conn.execute("COMMIT")

    result = db.acquire_claim(conn, "job", "bob", ttl_s=60)
    assert result["owner"] == "bob"

    events = db.list_events(conn)
    assert [e["type"] for e in events] == ["claim_expired", "claim_acquired"]
    assert events[0]["agent"] == "alice" and events[0]["to_agent"] == "bob"
    assert json.loads(events[0]["body"])["holder"] == "alice"
    assert events[1]["agent"] == "bob"


def test_claim_conflict_event_names_claim_and_agents(board):
    client, token, data_dir = board
    r = client.post(
        "/api/claims",
        json={"name": "gpu", "owner": "alice", "ttl_s": 60},
        headers=auth(token),
    )
    assert r.status_code == 201

    r = client.post(
        "/api/claims",
        json={"name": "gpu", "owner": "bob", "ttl_s": 60},
        headers=auth(token),
    )
    assert r.status_code == 409

    events = read_events(data_dir)
    assert [e["type"] for e in events] == ["claim_acquired", "claim_conflict"]
    conflict = events[1]
    assert conflict["agent"] == "bob"
    assert conflict["to_agent"] == "alice"
    assert json.loads(conflict["body"])["claim"] == "gpu"
    # the 409 changed no claim state
    claims = client.get("/api/claims", headers=auth(token)).json()
    assert [c["owner"] for c in claims] == ["alice"]


def test_presence_set_records_event(board):
    client, token, data_dir = board
    r = client.put(
        "/api/presence",
        json={"agent": "hermes", "status": "building", "ttl_s": 60},
        headers=auth(token),
    )
    assert r.status_code == 200

    events = read_events(data_dir)
    assert [e["type"] for e in events] == ["presence_set"]
    assert events[0]["agent"] == "hermes"
    assert json.loads(events[0]["body"]) == {"status": "building", "ttl_s": 60}


def test_same_owner_reacquire_after_expiry_is_a_renewal_not_a_self_expiry(conn):
    now = time.time()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        "INSERT INTO claims(name, owner, note, acquired_at, expires_at)"
        " VALUES ('job', 'alice', NULL, ?, ?)",
        (now - 100, now - 10),
    )
    conn.execute("COMMIT")

    result = db.acquire_claim(conn, "job", "alice", ttl_s=60)
    assert result["owner"] == "alice" and result["live"] is True

    # No claim_expired addressed from alice to alice: the holder re-acquiring
    # its own lapsed claim is a renewal.
    events = db.list_events(conn)
    assert [e["type"] for e in events] == ["claim_renewed"]
    assert events[0]["agent"] == "alice" and events[0]["to_agent"] is None


def test_claim_and_presence_writes_roll_back_when_event_write_fails(conn, monkeypatch):
    acquired = db.acquire_claim(conn, "gpu", "alice", ttl_s=60, note="hold")
    db.set_presence(conn, "hermes", "idle", ttl_s=60)

    def boom(*args, **kwargs):
        raise RuntimeError("event write failed")

    monkeypatch.setattr(db, "record_event", boom)

    with pytest.raises(RuntimeError):
        db.acquire_claim(conn, "gpu", "alice", ttl_s=600)  # renew path
    with pytest.raises(RuntimeError):
        db.release_claim(conn, "gpu", owner="alice")
    with pytest.raises(RuntimeError):
        db.set_presence(conn, "hermes", "busy", ttl_s=600)

    claim = conn.execute("SELECT * FROM claims WHERE name = 'gpu'").fetchone()
    assert claim["owner"] == "alice"
    assert claim["expires_at"] == acquired["expires_at"]  # renewal rolled back
    assert conn.execute("SELECT status FROM presence WHERE agent = 'hermes'").fetchone()[0] == "idle"
    assert [e["type"] for e in db.list_events(conn)] == ["claim_acquired", "presence_set"]
