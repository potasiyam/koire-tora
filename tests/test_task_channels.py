"""Task-keyed channels and bounded channel discovery (#38)."""
from __future__ import annotations

import json
import threading

import pytest
from fastapi.testclient import TestClient

import db
from app import create_app


@pytest.fixture()
def board(tmp_path):
    data_dir = tmp_path / "data"
    client = TestClient(create_app(data_dir))
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()
    return client, token, data_dir


def auth(token):
    return {"Authorization": f"Bearer {token}"}


# --------------------------------------------------------------------------
# find-or-create
# --------------------------------------------------------------------------

def test_task_resolve_creates_then_returns_the_same_channel(board):
    client, token, _ = board
    r = client.post(
        "/api/tasks",
        json={"task_key": "koire-tora:issue-38", "channel": "task-38-a", "agent": "dev/one"},
        headers=auth(token),
    )
    assert r.status_code == 201
    first = r.json()
    assert first["created"] is True and first["channel"] == "task-38-a"

    # Same key, another proposed name: the first mapping wins and the losing
    # name is never created.
    r = client.post(
        "/api/tasks",
        json={"task_key": "koire-tora:issue-38", "channel": "task-38-b"},
        headers=auth(token),
    )
    assert r.status_code == 200
    assert r.json()["created"] is False
    assert r.json()["channel"] == "task-38-a"
    assert r.json()["created_at"] == first["created_at"]

    channels = {c["name"]: c for c in client.get("/api/channels", headers=auth(token)).json()}
    assert set(channels) == {"task-38-a"}
    # A fresh mapping is an empty channel: no messages, no last id.
    assert channels["task-38-a"]["message_count"] == 0
    assert channels["task-38-a"]["last_id"] == 0

    events = client.get("/api/events?type=task_mapped", headers=auth(token)).json()
    assert len(events) == 1
    assert events[0]["agent"] == "dev/one"
    assert events[0]["channel"] == "task-38-a"
    assert json.loads(events[0]["body"]) == {"task_key": "koire-tora:issue-38"}


def test_task_resolve_refuses_to_rebind_traffic(board):
    client, token, _ = board
    assert client.post(
        "/api/tasks", json={"task_key": "key-1", "channel": "shared"},
        headers=auth(token),
    ).status_code == 201

    # A channel already bound to another key is a conflict, not a rename.
    r = client.post(
        "/api/tasks", json={"task_key": "key-2", "channel": "shared"},
        headers=auth(token),
    )
    assert r.status_code == 409
    assert r.json()["bound_task_key"] == "key-1"
    assert r.json()["channel"] == "shared"

    # An existing unkeyed channel keeps its traffic: it is never silently
    # bound to a task key.
    client.post(
        "/api/messages",
        json={"channel": "human-chat", "author": "alice", "body": "unrelated"},
        headers=auth(token),
    )
    r = client.post(
        "/api/tasks", json={"task_key": "key-3", "channel": "human-chat"},
        headers=auth(token),
    )
    assert r.status_code == 409
    assert "not bound" in r.json()["detail"]
    assert client.get("/api/messages?channel=human-chat", headers=auth(token)).json()[0][
        "body"] == "unrelated"

    # Neither refused call left a mapping or a new channel behind.
    channels = {c["name"] for c in client.get("/api/channels", headers=auth(token)).json()}
    assert channels == {"shared", "human-chat"}
    events = client.get("/api/events?type=task_mapped", headers=auth(token)).json()
    assert len(events) == 1


def test_task_resolve_survives_restart(board):
    client, token, data_dir = board
    first = client.post(
        "/api/tasks", json={"task_key": "durable", "channel": "durable-a"},
        headers=auth(token),
    ).json()

    # A new app instance on the same data directory is a restart.
    restarted = TestClient(create_app(data_dir))
    r = restarted.post(
        "/api/tasks", json={"task_key": "durable", "channel": "durable-b"},
        headers=auth(token),
    )
    assert r.status_code == 200
    assert r.json()["channel"] == first["channel"] == "durable-a"
    assert r.json()["created"] is False


def test_task_resolve_race_leaves_one_mapping_and_no_orphan(tmp_path):
    path = db.init_db(tmp_path / "board.db")
    barrier = threading.Barrier(2)
    results, errors = [], []

    def worker(channel):
        conn = db.connect(path)
        try:
            barrier.wait()
            results.append(db.find_or_create_task_channel(conn, "racy", channel))
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(f"chan-{i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert len(results) == 2
    assert len({r["channel"] for r in results}) == 1
    assert sorted(r["created"] for r in results) == [False, True]
    conn = db.connect(path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM task_channels").fetchone()[0] == 1
        names = [row[0] for row in conn.execute("SELECT name FROM channels")]
        assert names == [results[0]["channel"]]
        assert conn.execute("SELECT COUNT(*) FROM events WHERE type = 'task_mapped'"
                            ).fetchone()[0] == 1
    finally:
        conn.close()


# --------------------------------------------------------------------------
# channel discovery
# --------------------------------------------------------------------------

def _seed(conn, channel, created_at, message_at=None):
    conn.execute("INSERT INTO channels(name, created_at) VALUES (?, ?)", (channel, created_at))
    if message_at is not None:
        conn.execute(
            "INSERT INTO messages(channel, author, body, created_at) VALUES (?, 'a', 'x', ?)",
            (channel, message_at),
        )


def test_channels_page_is_one_query_with_activity(tmp_path):
    path = db.init_db(tmp_path / "board.db")
    conn = db.connect(path)
    try:
        # Names out of insertion order, an empty channel, and two channels
        # whose last activity is identical (a tie the name order breaks).
        _seed(conn, "b", "2027-01-02T10:00:00+00:00", "2027-01-02T10:00:05+00:00")
        _seed(conn, "a", "2027-01-02T09:00:00+00:00", "2027-01-02T12:00:00+00:00")
        _seed(conn, "c", "2027-01-02T11:00:00+00:00", "2027-01-02T12:00:00+00:00")
        _seed(conn, "empty", "2027-01-02T11:30:00+00:00")

        statements = []
        conn.set_trace_callback(statements.append)
        page = db.list_channels(conn, limit=2)
        conn.set_trace_callback(None)

        assert [c["name"] for c in page] == ["a", "b"]
        assert len(statements) == 1, statements  # no per-channel loop
        assert set(page[0]) == {"name", "created_at", "message_count", "last_id", "last_activity"}
        assert page[0]["last_activity"] == "2027-01-02T12:00:00+00:00"
        assert page[0]["message_count"] == 1
        assert page[0]["last_id"] == conn.execute(
            "SELECT MAX(id) FROM messages WHERE channel = 'a'").fetchone()[0]
        assert page[0]["last_id"] > 0

        # Keyset paging: exclusive `after`, stable under the activity tie.
        rest = db.list_channels(conn, after="b", limit=2)
        assert [c["name"] for c in rest] == ["c", "empty"]
        # `a` and `c` share a last activity across the page boundary; the
        # unique name order keeps paging deterministic anyway.
        assert page[0]["last_activity"] == rest[0]["last_activity"]
        assert [c["name"] for c in db.list_channels(conn, after="empty")] == []

        empty = next(c for c in db.list_channels(conn) if c["name"] == "empty")
        assert empty["message_count"] == 0 and empty["last_id"] == 0
        assert empty["last_activity"] == empty["created_at"]

        # The compact view pages the same way and carries no counts.
        assert db.list_channel_names(conn, after="b", limit=2) == [
            {"name": "c"}, {"name": "empty"},
        ]
    finally:
        conn.close()


def test_channels_paging_over_http(board):
    client, token, _ = board
    for name in ("zeta", "alpha", "mid"):
        client.post(
            "/api/messages", json={"channel": name, "author": "a", "body": "hi"},
            headers=auth(token),
        )
    r = client.get("/api/channels?limit=2", headers=auth(token))
    assert [c["name"] for c in r.json()] == ["alpha", "mid"]
    r = client.get("/api/channels?limit=2&after=mid", headers=auth(token))
    assert [c["name"] for c in r.json()] == ["zeta"]
    assert client.get("/api/channels?after=zeta", headers=auth(token)).json() == []
    assert client.get("/api/channels?compact=true&limit=1&after=alpha",
                      headers=auth(token)).json() == [{"name": "mid"}]
    # The empty page still proves the list was reached, not truncated.
    assert len(client.get("/api/channels", headers=auth(token)).json()) == 3
    assert client.get("/api/channels?limit=0", headers=auth(token)).status_code == 422
    assert client.get("/api/channels?limit=501", headers=auth(token)).status_code == 422
