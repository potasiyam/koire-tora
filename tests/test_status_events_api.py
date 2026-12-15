"""Tasks 3.1/3.2/4.1/5.1/5.2: status on the post path, GET /api/events,
idempotent client_ref replay, and the 64 KB body cap."""
from __future__ import annotations

import json
import sqlite3
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import db  # noqa: E402
from app import TAG_MAX_ITEMS, TAG_MAX_LEN, create_app  # noqa: E402


@pytest.fixture()
def board(tmp_path):
    data_dir = tmp_path / "data"
    client = TestClient(create_app(data_dir))
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()
    return client, token, data_dir


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def post(client, token, **payload):
    payload.setdefault("channel", "general")
    payload.setdefault("author", "alice")
    payload.setdefault("body", "hello")
    return client.post("/api/messages", json=payload, headers=auth(token))


def read_events(data_dir: Path, **kwargs):
    connection = db.connect(data_dir / "board.db")
    try:
        return db.list_events(connection, **kwargs)
    finally:
        connection.close()


def counts(data_dir: Path) -> tuple[int, int]:
    connection = db.connect(data_dir / "board.db")
    try:
        messages = connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        events = connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        return messages, events
    finally:
        connection.close()


# --------------------------------------------------------------------------
# 3.1 / 3.2 status vocabulary on the post path
# --------------------------------------------------------------------------

def test_valid_status_stored_and_mirrored_on_event(board):
    client, token, data_dir = board
    r = post(client, token, status="ACK")
    assert r.status_code == 201
    message = r.json()
    assert message["status"] == "ACK"

    events = read_events(data_dir)
    assert len(events) == 1
    assert events[0]["type"] == "message_posted"
    assert events[0]["status"] == "ACK"

    # readable back through the events API with the same status
    r = client.get("/api/events", headers=auth(token))
    assert r.status_code == 200
    assert [e["status"] for e in r.json()] == ["ACK"]


def test_invalid_status_rejected_and_nothing_stored(board):
    client, token, data_dir = board
    r = post(client, token, status="IN_PROGRESS")
    assert r.status_code in (400, 422)
    assert counts(data_dir) == (0, 0)


def test_no_status_is_allowed(board):
    client, token, data_dir = board
    r = post(client, token)
    assert r.status_code == 201
    assert r.json()["status"] is None
    assert read_events(data_dir)[0]["status"] is None


# --------------------------------------------------------------------------
# 4.1 GET /api/events
# --------------------------------------------------------------------------

def test_events_route_incremental_read_limit_and_filters(board):
    client, token, data_dir = board
    post(client, token, body="m0")
    post(client, token, body="m1")
    # claim conflict: alice holds, bob gets 409 -> event with to_agent=alice
    client.post("/api/claims", json={"name": "gpu", "owner": "alice", "ttl_s": 60}, headers=auth(token))
    client.post("/api/claims", json={"name": "gpu", "owner": "bob", "ttl_s": 60}, headers=auth(token))

    all_events = client.get("/api/events", headers=auth(token)).json()
    ids = [e["id"] for e in all_events]
    assert ids == sorted(ids) and len(ids) == 4  # 2 posts + acquired + conflict

    # incremental: exclusive cursor, ascending
    r = client.get(f"/api/events?since_id={ids[1]}", headers=auth(token))
    assert [e["id"] for e in r.json()] == ids[2:]

    # limit bounds the response, oldest first
    assert [e["id"] for e in client.get("/api/events?limit=2", headers=auth(token)).json()] == ids[:2]
    assert client.get("/api/events?limit=0", headers=auth(token)).status_code == 422
    assert client.get("/api/events?limit=501", headers=auth(token)).status_code == 422

    # filters
    posted = client.get("/api/events?type=message_posted", headers=auth(token)).json()
    assert [e["type"] for e in posted] == ["message_posted", "message_posted"]
    to_alice = client.get("/api/events?to=alice", headers=auth(token)).json()
    assert [e["type"] for e in to_alice] == ["claim_conflict"]
    assert client.get("/api/events?type=nope", headers=auth(token)).json() == []


def test_events_route_default_limit_is_50(board):
    client, token, data_dir = board
    connection = db.connect(data_dir / "board.db")
    try:
        connection.execute("BEGIN IMMEDIATE")
        for _ in range(60):
            db.record_event(connection, type="ping", agent="alice")
        connection.execute("COMMIT")
    finally:
        connection.close()
    assert len(client.get("/api/events", headers=auth(token)).json()) == 50


def test_events_route_requires_token(board):
    client, token, data_dir = board
    assert client.get("/api/events").status_code == 401
    assert client.get("/api/events", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_cursor_survives_deleted_highest_id(board):
    client, token, data_dir = board
    connection = db.connect(data_dir / "board.db")
    try:
        connection.execute("BEGIN IMMEDIATE")
        ids = [db.record_event(connection, type="ping", agent="alice") for _ in range(3)]
        connection.execute("COMMIT")
        highest = max(ids)
        connection.execute("DELETE FROM events WHERE id >= ?", (highest,))

        connection.execute("BEGIN IMMEDIATE")
        new_id = db.record_event(connection, type="ping", agent="alice")
        connection.execute("COMMIT")
        assert new_id > highest  # AUTOINCREMENT never reuses a deleted id
    finally:
        connection.close()

    # a reader holding the deleted max as its cursor still sees the new event
    r = client.get(f"/api/events?since_id={highest}", headers=auth(token))
    assert [e["id"] for e in r.json()] == [new_id]


# --------------------------------------------------------------------------
# 5.1 idempotency
# --------------------------------------------------------------------------

def test_client_ref_replay_returns_original_and_writes_no_event(board):
    client, token, data_dir = board
    first = post(client, token, body="step two", client_ref="run-7-step-2")
    assert first.status_code == 201
    second = post(client, token, body="step two", client_ref="run-7-step-2")
    assert second.status_code == 200
    assert second.json()["id"] == first.json()["id"]
    assert counts(data_dir) == (1, 1)
    assert len(read_events(data_dir, type="message_posted")) == 1

    # a different agent may reuse the same reference
    other = post(client, token, author="bob", body="step two", client_ref="run-7-step-2")
    assert other.status_code == 201
    assert other.json()["id"] != first.json()["id"]
    assert counts(data_dir) == (2, 2)


def test_same_body_without_client_ref_is_distinct(board):
    client, token, data_dir = board
    first = post(client, token, body="same body")
    second = post(client, token, body="same body")
    assert first.status_code == second.status_code == 201
    assert first.json()["id"] != second.json()["id"]
    assert counts(data_dir) == (2, 2)


# --------------------------------------------------------------------------
# 5.2 body cap
# --------------------------------------------------------------------------

def test_oversized_body_rejected_before_write(board):
    client, token, data_dir = board
    r = post(client, token, body="x" * (db.MAX_BODY_BYTES + 1))
    assert 400 <= r.status_code < 500
    assert counts(data_dir) == (0, 0)


def test_body_at_cap_accepted(board):
    client, token, data_dir = board
    r = post(client, token, body="x" * db.MAX_BODY_BYTES)
    assert r.status_code == 201
    assert counts(data_dir) == (1, 1)


def test_db_backstop_rejects_oversized_rows(tmp_path):
    path = db.init_db(tmp_path / "board.db")
    connection = db.connect(path)
    try:
        oversized = "x" * (db.MAX_BODY_BYTES + 1)
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO messages(channel, author, body, created_at)"
                " VALUES ('c', 'a', ?, 't')",
                (oversized,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            db.record_event(connection, type="ping", agent="alice", body=oversized)
        assert connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    finally:
        connection.close()


# --------------------------------------------------------------------------
# review fixes
# --------------------------------------------------------------------------

def test_events_are_append_only_over_the_api(board):
    client, token, data_dir = board
    assert post(client, token, body="immutable").status_code == 201
    event = read_events(data_dir)[0]

    for method in ("delete", "put", "patch"):
        r = getattr(client, method)(f"/api/events/{event['id']}", headers=auth(token))
        assert r.status_code in (404, 405), (method, r.status_code)

    assert read_events(data_dir)[0] == event


def test_concurrent_client_ref_replay_stores_one_message_and_one_event(board):
    client, token, data_dir = board
    barrier = threading.Barrier(2)
    responses = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait(timeout=5)
        r = post(client, token, body="race", client_ref="race-1")
        with lock:
            responses.append(r)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert sorted(r.status_code for r in responses) == [200, 201]
    assert len({r.json()["id"] for r in responses}) == 1
    assert counts(data_dir) == (1, 1)
    assert len(read_events(data_dir, type="message_posted")) == 1


def test_body_cap_boundary_is_bytes_not_characters(board):
    client, token, data_dir = board
    # 'é' is 2 bytes in UTF-8: 32768 chars is exactly the 64 KiB cap, while
    # 32769 chars is still under the cap in characters but over it in bytes.
    assert post(client, token, body="é" * (db.MAX_BODY_BYTES // 2)).status_code == 201
    r = post(client, token, body="é" * (db.MAX_BODY_BYTES // 2 + 1))
    assert r.status_code == 413
    assert counts(data_dir) == (1, 1)


def test_db_backstop_counts_body_bytes(tmp_path):
    path = db.init_db(tmp_path / "board.db")
    connection = db.connect(path)
    try:
        over = "é" * (db.MAX_BODY_BYTES // 2 + 1)
        assert len(over) < db.MAX_BODY_BYTES  # a character count would let this in
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO messages(channel, author, body, created_at)"
                " VALUES ('c', 'a', ?, 't')",
                (over,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            db.record_event(connection, type="ping", agent="alice", body=over)

        at_cap = "é" * (db.MAX_BODY_BYTES // 2)
        connection.execute(
            "INSERT INTO messages(channel, author, body, created_at)"
            " VALUES ('c', 'a', ?, 't')",
            (at_cap,),
        )
        assert connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    finally:
        connection.close()


def test_tags_and_refs_bounded_by_count_and_length(board):
    client, token, data_dir = board
    assert post(client, token, tags=["t" * TAG_MAX_LEN] * TAG_MAX_ITEMS).status_code == 201

    assert post(client, token, tags=["x"] * (TAG_MAX_ITEMS + 1)).status_code == 422
    assert post(client, token, tags=["x" * (TAG_MAX_LEN + 1)]).status_code == 422
    assert post(client, token, refs=["x"] * (TAG_MAX_ITEMS + 1)).status_code == 422
    assert post(client, token, refs=["x" * (TAG_MAX_LEN + 1)]).status_code == 422
    assert counts(data_dir) == (1, 1)


def test_lone_surrogates_rejected_with_422_not_500(board):
    client, token, data_dir = board
    # Sent as a raw JSON escape: an HTTP client that encodes UTF-8 cannot put a
    # lone surrogate on the wire any other way, but the server's json parser
    # turns "\ud800" back into one.
    for field in ("body", "author", "client_ref"):
        payload = {"channel": "general", "author": "alice", "body": "hello"}
        payload[field] = "\ud800"
        raw = json.dumps(payload)
        r = client.post(
            "/api/messages",
            content=raw.encode("ascii"),
            headers={**auth(token), "Content-Type": "application/json"},
        )
        assert r.status_code == 422, (field, r.status_code, r.text)
    assert counts(data_dir) == (0, 0)
