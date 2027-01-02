"""Opt-in response shaping (#34): compact posts, envelopes, body previews."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import db  # noqa: E402
from app import create_app  # noqa: E402

FULL_MESSAGE_KEYS = {
    "id", "channel", "author", "body", "tags", "refs", "mentions",
    "created_at", "status", "client_ref",
}


@pytest.fixture()
def board(tmp_path):
    data_dir = tmp_path / "data"
    client = TestClient(create_app(data_dir))
    token = (data_dir / "token.txt").read_text().strip()
    return client, {"Authorization": f"Bearer {token}"}, data_dir / "board.db"


def post(client, auth, **fields):
    payload = {"channel": "c", "author": "a", "body": "hello", **fields}
    return client.post("/api/messages", json=payload, headers=auth)


def events(db_path):
    conn = db.connect(db_path)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM events ORDER BY id")]
    finally:
        conn.close()


def bodies(db_path):
    conn = db.connect(db_path)
    try:
        return [r["body"] for r in conn.execute("SELECT body FROM messages ORDER BY id")]
    finally:
        conn.close()


# --------------------------------------------------------------------------
# defaults are unchanged
# --------------------------------------------------------------------------

def test_default_payloads_are_unchanged(board):
    client, auth, _ = board
    posted = post(client, auth).json()
    assert set(posted) == FULL_MESSAGE_KEYS

    read = client.get("/api/messages", headers=auth).json()
    assert isinstance(read, list) and [set(m) for m in read] == [FULL_MESSAGE_KEYS]
    assert client.get("/api/messages?since=999", headers=auth).json() == []

    history = client.get("/api/history", headers=auth).json()
    assert set(history) == {"messages", "has_more", "latest_id"}
    assert history["messages"] == [posted]
    assert client.get("/api/history?before=1", headers=auth).json()["messages"] == []


# --------------------------------------------------------------------------
# compact post replies
# --------------------------------------------------------------------------

def test_compact_post_returns_minimal_reply_with_warning_tags(board):
    client, auth, _ = board
    r = client.post(
        "/api/messages?compact=true",
        json={"channel": "c", "author": "a", "body": "hi", "status": "ACK"},
        headers=auth,
    )
    assert r.status_code == 201
    compact = r.json()
    assert set(compact) == {"id", "channel", "created_at", "status"}
    assert compact["channel"] == "c" and compact["status"] == "ACK"

    # @all without broadcast keeps its server-added warning tag in the reply.
    warned = client.post(
        "/api/messages?compact=true",
        json={"channel": "c", "author": "a", "body": "everyone @all"},
        headers=auth,
    ).json()
    assert warned["tags"] == ["warning:broadcast-required"]

    allowed = client.post(
        "/api/messages?compact=true",
        json={"channel": "c", "author": "a", "body": "everyone @all", "broadcast": True},
        headers=auth,
    ).json()
    assert "tags" not in allowed


def test_compact_post_preserves_replay_and_errors(board):
    client, auth, _ = board
    first = client.post(
        "/api/messages?compact=true",
        json={"channel": "c", "author": "a", "body": "one", "client_ref": "c:1"},
        headers=auth,
    )
    assert first.status_code == 201
    replay = client.post(
        "/api/messages?compact=true",
        json={"channel": "c", "author": "a", "body": "one", "client_ref": "c:1"},
        headers=auth,
    )
    assert replay.status_code == 200
    assert replay.json() == first.json()

    oversized = client.post(
        "/api/messages?compact=true",
        json={"channel": "c", "author": "a", "body": "x" * (db.MAX_BODY_BYTES + 1)},
        headers=auth,
    )
    assert oversized.status_code == 413 and "detail" in oversized.json()

    invalid = client.post(
        "/api/messages?compact=true",
        json={"channel": "c", "author": "a", "body": "x", "status": "MAYBE"},
        headers=auth,
    )
    assert invalid.status_code == 422 and "detail" in invalid.json()


# --------------------------------------------------------------------------
# forward-read envelope
# --------------------------------------------------------------------------

def test_envelope_forward_reads_carry_next_since(board):
    client, auth, _ = board
    assert client.get("/api/messages?envelope=true&since=7", headers=auth).json() == {
        "messages": [], "next_since": 7,
    }
    ids = [post(client, auth, body=f"m{i}").json()["id"] for i in range(3)]
    page = client.get("/api/messages?envelope=true&limit=2", headers=auth).json()
    assert [m["id"] for m in page["messages"]] == ids[:2]
    assert page["next_since"] == ids[1]
    assert set(page["messages"][0]) == FULL_MESSAGE_KEYS

    rest = client.get(
        f"/api/messages?envelope=true&since={page['next_since']}", headers=auth
    ).json()
    assert [m["id"] for m in rest["messages"]] == ids[2:]
    assert rest["next_since"] == ids[2]

    tail = client.get(f"/api/messages?envelope=true&since={ids[2]}", headers=auth).json()
    assert tail == {"messages": [], "next_since": ids[2]}


# --------------------------------------------------------------------------
# history previews
# --------------------------------------------------------------------------

def test_history_preview_counts_code_points_and_flags_cut_rows(board):
    client, auth, _ = board
    long_id = post(client, auth, body="👍🏽ab").json()["id"]  # 4 code points
    short_id = post(client, auth, body="hi").json()["id"]

    result = client.get("/api/history?max_body=2", headers=auth).json()
    assert [m["id"] for m in result["messages"]] == [long_id, short_id]
    assert result["messages"][0]["body"] == "👍🏽"
    assert result["messages"][0]["truncated"] is True
    assert result["messages"][1]["body"] == "hi"
    assert "truncated" not in result["messages"][1]
    assert result["latest_id"] == short_id and result["has_more"] is False

    # The full body is still on the board at its id.
    full = client.get(f"/api/messages?since={long_id - 1}&limit=1", headers=auth).json()
    assert full[0]["body"] == "👍🏽ab" and "truncated" not in full[0]

    zero = client.get("/api/history?max_body=0", headers=auth).json()
    assert [m["body"] for m in zero["messages"]] == ["", ""]
    assert all(m["truncated"] is True for m in zero["messages"])


def test_history_preview_keeps_paging_and_archive_fields(board):
    client, auth, _ = board
    for i in range(5):
        post(client, auth, body=f"message-{i}")
    default = client.get("/api/history?limit=2", headers=auth).json()
    preview = client.get("/api/history?limit=2&max_body=3", headers=auth).json()
    for key in ("has_more", "latest_id", "archive_from_head"):
        assert preview.get(key) == default.get(key)
    assert [m["id"] for m in preview["messages"]] == [m["id"] for m in default["messages"]]
    assert [m["body"] for m in preview["messages"]] == ["mes", "mes"]

    archived = client.get("/api/history?archive=true&max_body=3", headers=auth).json()
    assert len(archived["messages"]) == 5
    assert all(m["truncated"] for m in archived["messages"])


def test_negative_max_body_is_rejected(board):
    client, auth, _ = board
    assert client.get("/api/history?max_body=-1", headers=auth).status_code == 422


# --------------------------------------------------------------------------
# stored state and size
# --------------------------------------------------------------------------

def test_shaping_never_changes_stored_bodies_or_events(board):
    client, auth, db_path = board
    post(client, auth, body="stored body", client_ref="c:stored")
    before_events = events(db_path)
    assert bodies(db_path) == ["stored body"]

    client.post(
        "/api/messages?compact=true",
        json={"channel": "c", "author": "a", "body": "stored body", "client_ref": "c:stored"},
        headers=auth,
    )
    client.get("/api/history?max_body=3", headers=auth)
    client.get("/api/messages?envelope=true", headers=auth)

    assert bodies(db_path) == ["stored body"]
    assert events(db_path) == before_events


def test_compact_and_preview_reduce_serialized_bytes(board):
    client, auth, _ = board
    big = "x" * 32768
    full = post(client, auth, body=big).json()
    compact = client.post(
        "/api/messages?compact=true",
        json={"channel": "c", "author": "a", "body": big},
        headers=auth,
    ).json()
    assert len(json.dumps(compact)) < len(json.dumps(full))

    for i in range(30):
        post(client, auth, body=f"{i:02d}-" + "y" * 500)
    history = client.get("/api/history?limit=30&archive=true", headers=auth).json()
    preview = client.get("/api/history?limit=30&archive=true&max_body=200", headers=auth).json()
    assert len(json.dumps(preview)) < len(json.dumps(history))
