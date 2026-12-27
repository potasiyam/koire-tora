from __future__ import annotations

import json
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import cli  # noqa: E402
import db  # noqa: E402
import mcp_server  # noqa: E402
from app import create_app  # noqa: E402


def test_history_is_ascending_cursor_exclusive_and_keeps_head(tmp_path):
    data_dir = tmp_path / "data"
    client = TestClient(create_app(data_dir))
    token = (data_dir / "token.txt").read_text().strip()
    auth = {"Authorization": f"Bearer {token}"}
    ids = [client.post("/api/messages", headers=auth, json={"channel": "c", "author": "a", "body": str(i)}).json()["id"] for i in range(4)]

    result = client.get("/api/history?channel=c&limit=2", headers=auth).json()
    assert [m["id"] for m in result["messages"]] == ids[-2:]
    assert result["latest_id"] == ids[-1] and result["has_more"]
    older = client.get(f"/api/history?channel=c&before={ids[-2]}&limit=2", headers=auth).json()
    assert [m["id"] for m in older["messages"]] == ids[:2]
    assert older["has_more"] is False


def test_history_default_window_archive_and_compact_channels(tmp_path):
    data_dir = tmp_path / "data"
    client = TestClient(create_app(data_dir))
    token = (data_dir / "token.txt").read_text().strip()
    auth = {"Authorization": f"Bearer {token}"}
    old = client.post("/api/messages", headers=auth, json={"channel": "c", "author": "a", "body": "old"}).json()
    conn = db.connect(data_dir / "board.db")
    try:
        conn.execute("UPDATE messages SET created_at = ? WHERE id = ?", ((datetime.now(timezone.utc) - timedelta(days=8)).isoformat(timespec="seconds"), old["id"]))
    finally:
        conn.close()
    empty = client.get("/api/history?channel=c", headers=auth).json()
    assert empty == {"messages": [], "has_more": True, "latest_id": old["id"]}
    recent = client.post("/api/messages", headers=auth, json={"channel": "c", "author": "a", "body": "new"}).json()

    result = client.get("/api/history?channel=c", headers=auth).json()
    assert [m["id"] for m in result["messages"]] == [recent["id"]]
    assert result["has_more"] is True and result["latest_id"] == recent["id"]
    archived = client.get("/api/history?channel=c&archive=true", headers=auth).json()
    assert [m["id"] for m in archived["messages"]] == [old["id"], recent["id"]]
    assert client.get("/api/channels?compact=true", headers=auth).json() == [{"name": "c"}]


def test_claim_conflict_includes_holder_and_remaining_ttl(tmp_path):
    data_dir = tmp_path / "data"
    client = TestClient(create_app(data_dir))
    token = (data_dir / "token.txt").read_text().strip()
    auth = {"Authorization": f"Bearer {token}"}
    assert client.post("/api/claims", headers=auth, json={"name": "x", "owner": "alice", "ttl_s": 60}).status_code == 201
    response = client.post("/api/claims", headers=auth, json={"name": "x", "owner": "bob", "ttl_s": 60})
    assert response.status_code == 409
    assert response.json()["detail"] and response.json()["holder"] == "alice"
    assert 0 < response.json()["remaining_ttl"] <= 60


def test_concurrent_post_appears_once_across_history_and_live_poll(tmp_path):
    path = db.init_db(tmp_path / "board.db")
    with closing(db.connect(path)) as reader, closing(db.connect(path)) as writer:
        first, _ = db.add_message(writer, "c", "alice", "first")
        db.add_message(writer, "other", "bob", "different channel")

        def post_between_reads(sql):
            if sql.startswith("SELECT * FROM messages"):
                db.add_message(writer, "c", "alice", "arrived during read")

        reader.set_trace_callback(post_between_reads)
        page = db.list_history(reader, channel="c")
        reader.set_trace_callback(None)
        assert page["latest_id"] == first["id"]
        live = db.list_messages(reader, channel="c", since=page["latest_id"])
        assert [m["body"] for m in page["messages"] + live] == [
            "first", "arrived during read"
        ]


def test_backdated_high_id_does_not_displace_recent_messages(tmp_path):
    with closing(db.connect(db.init_db(tmp_path / "board.db"))) as conn:
        for body in ("first", "second", "backdated"):
            last, _ = db.add_message(conn, "c", "alice", body)
        conn.execute("UPDATE messages SET created_at = ? WHERE id = ?",
                     ("2020-01-01T00:00:00+00:00", last["id"]))
        db.add_message(conn, "other", "bob", "unrelated")

        page = db.list_history(conn, channel="c", limit=2)
        assert [m["body"] for m in page["messages"]] == ["first", "second"]
        assert page["latest_id"] == last["id"]
        assert page["has_more"]
        assert page["archive_from_head"]
        archive = db.list_history(conn, channel="c", archive=True, limit=1)
        assert archive["messages"][0]["id"] == last["id"]


def test_history_clients_fetch_newest_page_and_reach_any_age(tmp_path, monkeypatch, capsys):
    data_dir = tmp_path / "data"
    client = TestClient(create_app(data_dir))
    token = (data_dir / "token.txt").read_text().strip()
    auth = {"Authorization": f"Bearer {token}"}
    old = client.post("/api/messages", headers=auth, json={"channel": "c", "author": "a", "body": "old"}).json()
    recent = [client.post("/api/messages", headers=auth, json={"channel": "c", "author": "a", "body": str(i)}).json()["id"] for i in range(4)]
    conn = db.connect(data_dir / "board.db")
    try:
        conn.execute("UPDATE messages SET created_at = ? WHERE id = ?", ((datetime.now(timezone.utc) - timedelta(days=8)).isoformat(timespec="seconds"), old["id"]))
    finally:
        conn.close()
    ids = [old["id"], *recent]

    requests = []

    def call(method, path, body=None, **options):
        requests.append(path)
        return client.get(path, headers=auth).text

    monkeypatch.setattr(mcp_server, "_call", call)
    page = json.loads(mcp_server.board_history(channel="c", limit=3))
    assert [m["id"] for m in page["messages"]] == recent[-3:]
    assert page["latest_id"] == ids[-1] and page["has_more"]
    default = json.loads(mcp_server.board_history(channel="c", limit=5))
    assert [m["id"] for m in default["messages"]] == recent
    archived = json.loads(mcp_server.board_history(channel="c", limit=5, archive=True))
    assert [m["id"] for m in archived["messages"]] == ids
    assert archived["has_more"] is False
    assert requests == ["/api/history?limit=3&archive=false&channel=c",
                        "/api/history?limit=5&archive=false&channel=c",
                        "/api/history?limit=5&archive=true&channel=c"]

    monkeypatch.setattr(cli, "_call", call)
    assert cli.main(["board_history", "--channel", "c", "--before", str(recent[0]),
                     "--limit", "2", "--archive"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [m["id"] for m in payload["messages"]] == [old["id"]]
    assert payload["has_more"] is False
    assert requests[-1] == f"/api/history?limit=2&archive=true&channel=c&before={recent[0]}"
