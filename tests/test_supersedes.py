"""Correction links on messages (#39): supersedes is an annotation, one per target."""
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

import cli  # noqa: E402
import db  # noqa: E402
import mcp_server  # noqa: E402
from app import create_app  # noqa: E402


@pytest.fixture()
def board(tmp_path):
    data_dir = tmp_path / "data"
    client = TestClient(create_app(data_dir))
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()
    return client, {"Authorization": f"Bearer {token}"}, data_dir


def post(client, auth, **fields):
    payload = {"channel": "c", "author": "alice", "body": "body", **fields}
    return client.post("/api/messages", json=payload, headers=auth)


def connect(data_dir):
    return db.connect(data_dir / "board.db")


# --------------------------------------------------------------------------
# the link is an annotation
# --------------------------------------------------------------------------

def test_correction_links_without_rewriting_the_target(board):
    client, auth, data_dir = board
    original = post(client, auth, body="deploy at 5", status="DONE",
                    refs=["17"], tags=["task:x"]).json()
    correction = post(client, auth, body="deploy at 6", supersedes=original["id"])
    assert correction.status_code == 201
    correction = correction.json()
    assert correction["supersedes"] == original["id"]

    rows = client.get("/api/messages?channel=c", headers=auth).json()
    by_id = {row["id"]: row for row in rows}
    target = by_id[original["id"]]
    # Nothing on the target changed; only the derived counterpart appeared.
    assert target["body"] == "deploy at 5"
    assert target["status"] == "DONE" and target["refs"] == ["17"]
    assert target["tags"] == ["task:x"]
    assert target["superseded_by"] == correction["id"]
    assert target["supersedes"] is None
    assert by_id[correction["id"]]["superseded_by"] is None

    conn = connect(data_dir)
    try:
        events = db.list_events(conn, type="message_posted")
    finally:
        conn.close()
    # The target's event is untouched; the correction's event names the link.
    assert json.loads(events[0]["body"]) == {"message_id": original["id"]}
    assert json.loads(events[1]["body"]) == {
        "message_id": correction["id"], "supersedes": original["id"],
    }


def test_correction_rejects_missing_cross_channel_and_foreign_author(board):
    client, auth, data_dir = board
    original = post(client, auth, channel="c1").json()
    other = post(client, auth, channel="c2").json()

    assert post(client, auth, channel="c1", supersedes=9999).status_code == 404
    cross = post(client, auth, channel="c2", supersedes=original["id"])
    assert cross.status_code == 422 and "channel" in cross.json()["detail"]
    foreign = post(client, auth, channel="c2", author="bob", supersedes=other["id"])
    assert foreign.status_code == 422
    assert "self-asserted" in foreign.json()["detail"]

    # A refused correction writes no message and no event.
    rows = client.get("/api/messages", headers=auth).json()
    assert [row["id"] for row in rows] == [original["id"], other["id"]]
    conn = connect(data_dir)
    try:
        assert len(db.list_events(conn, type="message_posted")) == 2
    finally:
        conn.close()


def test_one_correction_per_target_then_a_chain(board):
    client, auth, _ = board
    original = post(client, auth, body="v1").json()
    first = post(client, auth, body="v2", supersedes=original["id"])
    assert first.status_code == 201
    first = first.json()

    loser = post(client, auth, body="v2 alt", supersedes=original["id"])
    assert loser.status_code == 409
    assert loser.json()["superseded_by"] == first["id"]
    assert str(first["id"]) in loser.json()["detail"]

    # Correcting the correction is the way forward.
    second = post(client, auth, body="v3", supersedes=first["id"])
    assert second.status_code == 201

    rows = {row["id"]: row for row in client.get("/api/messages?channel=c", headers=auth).json()}
    assert rows[original["id"]]["superseded_by"] == first["id"]
    assert rows[first["id"]]["supersedes"] == original["id"]
    assert rows[first["id"]]["superseded_by"] == second.json()["id"]
    assert rows[second.json()["id"]]["superseded_by"] is None


def test_client_ref_replay_keeps_the_correction(board):
    client, auth, data_dir = board
    original = post(client, auth, body="v1").json()
    first = post(client, auth, body="v2", supersedes=original["id"], client_ref="fix-1")
    assert first.status_code == 201

    replay = post(client, auth, body="v2", supersedes=original["id"], client_ref="fix-1")
    assert replay.status_code == 200
    assert replay.json()["id"] == first.json()["id"]
    assert replay.json()["supersedes"] == original["id"]

    # A competing correction is refused, but the replay still succeeds.
    assert post(client, auth, body="v2 alt", supersedes=original["id"]).status_code == 409
    assert post(client, auth, body="v2", supersedes=original["id"],
                client_ref="fix-1").status_code == 200

    conn = connect(data_dir)
    try:
        assert len(db.list_events(conn, type="message_posted")) == 2
    finally:
        conn.close()


def test_concurrent_corrections_leave_exactly_one_winner(board):
    client, auth, data_dir = board
    original = post(client, auth, body="v1").json()
    barrier = threading.Barrier(2)
    responses = []
    lock = threading.Lock()

    def worker(n):
        barrier.wait(timeout=5)
        r = post(client, auth, body=f"v2-{n}", supersedes=original["id"])
        with lock:
            responses.append(r)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    assert sorted(r.status_code for r in responses) == [201, 409]
    winner = next(r for r in responses if r.status_code == 201).json()
    loser = next(r for r in responses if r.status_code == 409).json()
    assert loser["superseded_by"] == winner["id"]
    conn = connect(data_dir)
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE supersedes = ?", (original["id"],)
        ).fetchone()[0]
    finally:
        conn.close()
    assert count == 1


# --------------------------------------------------------------------------
# reads, paging, old databases, indexes
# --------------------------------------------------------------------------

def test_history_shows_both_ids_across_pages_and_keeps_cursor_order(board):
    client, auth, _ = board
    original = post(client, auth, body="v1").json()
    fillers = [post(client, auth, body=f"f{i}").json()["id"] for i in range(4)]
    correction = post(client, auth, body="v2", supersedes=original["id"]).json()
    ids = [original["id"], *fillers, correction["id"]]

    newest = client.get("/api/history?channel=c&limit=2", headers=auth).json()
    assert [m["id"] for m in newest["messages"]] == ids[-2:]
    assert newest["messages"][-1]["supersedes"] == original["id"]

    older = client.get(
        f"/api/history?channel=c&limit=5&before={ids[-2]}", headers=auth
    ).json()
    assert [m["id"] for m in older["messages"]] == ids[:-2]  # ascending, unchanged
    target = next(m for m in older["messages"] if m["id"] == original["id"])
    # The correction is on another page, and the id still resolves here.
    assert target["superseded_by"] == correction["id"]


def test_old_database_gains_the_column_and_index(tmp_path):
    path = tmp_path / "board.db"
    raw = sqlite3.connect(path)
    raw.executescript(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel TEXT NOT NULL,
            author TEXT NOT NULL,
            body TEXT NOT NULL,
            tags TEXT NOT NULL DEFAULT '[]',
            refs TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL
        );
        INSERT INTO messages(channel, author, body, created_at)
        VALUES ('c', 'alice', 'old', '2020-01-01T00:00:00+00:00');
        """
    )
    raw.commit()
    raw.close()

    db.init_db(path)
    db.init_db(path)  # idempotent: one column, one index
    conn = db.connect(path)
    try:
        columns = [r["name"] for r in conn.execute("PRAGMA table_info(messages)")]
        assert columns.count("supersedes") == 1
        indexes = {r["name"] for r in conn.execute("PRAGMA index_list(messages)")}
        assert "idx_messages_supersedes" in indexes
        page = db.list_history(conn, channel="c", archive=True)
        old = page["messages"][0]
        assert old["supersedes"] is None and old["superseded_by"] is None
        # The old row is a valid correction target.
        correction, created = db.add_message(
            conn, "c", "alice", "new", supersedes=old["id"]
        )
        assert created and correction["supersedes"] == old["id"]
    finally:
        conn.close()


def test_supersedes_lookups_use_the_index(tmp_path):
    with db.connect(db.init_db(tmp_path / "board.db")) as conn:
        plans = [
            "EXPLAIN QUERY PLAN SELECT id FROM messages WHERE supersedes = 1",
            "EXPLAIN QUERY PLAN SELECT id, supersedes FROM messages"
            " WHERE supersedes IN (1, 2)",
        ]
        for sql in plans:
            detail = " ".join(r["detail"] for r in conn.execute(sql))
            assert "idx_messages_supersedes" in detail, (sql, detail)


# --------------------------------------------------------------------------
# clients
# --------------------------------------------------------------------------

def test_cli_and_mcp_send_supersedes(monkeypatch, capsys):
    sent = []

    def fake_call(method, path, body=None, **options):
        sent.append((method, path, body))
        return json.dumps({"id": 1})

    monkeypatch.setattr(cli, "_call", fake_call)
    assert cli.main(["board_post", "--channel", "c", "--author", "alice",
                     "--body", "fix", "--supersedes", "7"]) == 0
    assert sent[-1][2]["supersedes"] == 7
    capsys.readouterr()

    monkeypatch.setattr(mcp_server, "_call", fake_call)
    mcp_server.board_post(channel="c", author="alice", body="fix", supersedes=8)
    assert sent[-1][2]["supersedes"] == 8
    mcp_server.board_post(channel="c", author="alice", body="plain")
    assert "supersedes" not in sent[-1][2]
