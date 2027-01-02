"""Crossed-post reports on board_post (#36): newer_ids and has_more."""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import db  # noqa: E402
import mcp_server  # noqa: E402
from app import create_app  # noqa: E402


@pytest.fixture()
def board(tmp_path):
    data_dir = tmp_path / "data"
    app = create_app(data_dir)
    client = TestClient(app)
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()
    return client, token


@pytest.fixture()
def cli():
    import cli

    return cli


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def post(client, token, *, channel="general", author="alice", body="hello", **extra):
    return client.post(
        "/api/messages",
        json={"channel": channel, "author": author, "body": body, **extra},
        headers=auth(token),
    )


def ids(client, token, channel="general"):
    rows = client.get(
        f"/api/messages?channel={channel}&limit=1000", headers=auth(token)
    ).json()
    return [row["id"] for row in rows]


# --------------------------------------------------------------------------
# default reply is unchanged
# --------------------------------------------------------------------------

def test_omitted_cursor_keeps_the_default_reply(board):
    client, token = board
    post(client, token)
    body = post(client, token).json()
    assert body["id"] > 0
    assert "newer_ids" not in body and "has_more" not in body


# --------------------------------------------------------------------------
# cursor scoping: same channel only, before the post, ascending
# --------------------------------------------------------------------------

def test_zero_cursor_reports_same_channel_posts_before_this_one(board):
    client, token = board
    first = post(client, token, channel="c1", body="one").json()["id"]
    second = post(client, token, channel="c1", body="two").json()["id"]
    other = post(client, token, channel="c2", body="elsewhere").json()["id"]

    body = post(client, token, channel="c1", last_seen_id=0).json()

    assert body["newer_ids"] == [first, second]
    assert body["has_more"] is False
    assert other not in body["newer_ids"]
    assert body["id"] not in body["newer_ids"]  # never the post itself


def test_current_cursor_reports_nothing(board):
    client, token = board
    head = post(client, token).json()["id"]
    body = post(client, token, last_seen_id=head).json()
    assert body["newer_ids"] == [] and body["has_more"] is False


def test_stale_and_out_of_range_cursors_never_block_the_post(board):
    client, token = board
    post(client, token)
    for cursor in (1, 10**6, db.MAX_INT64):
        reply = post(client, token, last_seen_id=cursor)
        assert reply.status_code == 201, reply.text
        assert reply.json()["newer_ids"] == []
        assert reply.json()["has_more"] is False


def test_cursor_beyond_int64_is_refused(board):
    client, token = board
    reply = post(client, token, last_seen_id=db.MAX_INT64 + 1)
    assert reply.status_code == 422


def test_negative_cursor_is_refused_and_writes_nothing(board):
    client, token = board
    before = len(ids(client, token))
    reply = post(client, token, last_seen_id=-1)
    assert reply.status_code == 422
    assert len(ids(client, token)) == before


# --------------------------------------------------------------------------
# bounded overflow
# --------------------------------------------------------------------------

def test_at_most_twenty_ids_with_has_more(board):
    client, token = board
    for _ in range(25):
        post(client, token, channel="busy", author="bot")

    body = post(client, token, channel="busy", last_seen_id=0).json()
    assert len(body["newer_ids"]) == db.NEWER_IDS_LIMIT == 20
    assert body["has_more"] is True
    # Ascending, and the page reaches forward from the cursor.
    assert body["newer_ids"] == sorted(body["newer_ids"])
    assert body["newer_ids"][0] == ids(client, token, "busy")[0]


def test_exactly_twenty_is_not_has_more(board):
    client, token = board
    for _ in range(20):
        post(client, token, channel="busy", author="bot")
    body = post(client, token, channel="busy", last_seen_id=0).json()
    assert len(body["newer_ids"]) == 20 and body["has_more"] is False


# --------------------------------------------------------------------------
# serialization: two writers, one starting cursor
# --------------------------------------------------------------------------

def test_two_writers_same_cursor_serialize(tmp_path):
    db_path = tmp_path / "crossed.db"
    db.init_db(db_path)
    barrier = threading.Barrier(2)
    results: list[dict] = []
    lock = threading.Lock()

    def worker(author: str) -> None:
        conn = db.connect(db_path)
        try:
            barrier.wait(timeout=5)
            message, created = db.add_message(
                conn, "shared", author, f"from {author}", last_seen_id=0
            )
        finally:
            conn.close()
        with lock:
            results.append(message)

    threads = [threading.Thread(target=worker, args=(a,)) for a in ("alice", "bob")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert len(results) == 2
    early, late = sorted(results, key=lambda row: row["id"])
    # Only the later writer sees the earlier post.
    assert early["newer_ids"] == []
    assert late["newer_ids"] == [early["id"]]


# --------------------------------------------------------------------------
# client_ref replay: original channel and original post id as upper bound
# --------------------------------------------------------------------------

def test_client_ref_replay_reports_the_original_post(board):
    client, token = board
    before = post(client, token, channel="orig", author="bot").json()["id"]
    first = post(
        client, token, channel="orig", client_ref="run-1", last_seen_id=0
    ).json()

    # The replay names another channel: the report must still use the original.
    replay = post(
        client, token, channel="elsewhere", body="retry", client_ref="run-1",
        last_seen_id=0,
    )
    assert replay.status_code == 200
    body = replay.json()
    assert body["id"] == first["id"] and body["channel"] == "orig"
    assert body["newer_ids"] == [before] == first["newer_ids"]
    assert body["has_more"] is False
    # No duplicate event.
    events = client.get(
        "/api/events?type=message_posted&limit=500", headers=auth(token)
    ).json()
    assert [e["body"] for e in events].count(json.dumps({"message_id": first["id"]})) == 1


# --------------------------------------------------------------------------
# CLI and MCP transports
# --------------------------------------------------------------------------

def test_cli_forwards_last_seen_id(cli):
    args = cli.build_parser().parse_args(
        ["board_post", "--channel", "c", "--author", "A", "--body", "hi",
         "--last-seen-id", "7"]
    )
    method, path, payload = cli._tool_request(args)
    assert (method, path) == ("POST", "/api/messages")
    assert payload["last_seen_id"] == 7


def test_cli_rejects_a_negative_last_seen_id(cli):
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(
            ["board_post", "--channel", "c", "--author", "A", "--body", "hi",
             "--last-seen-id", "-1"]
        )
    assert exc.value.code == 2


def test_mcp_forwards_last_seen_id(monkeypatch):
    calls: list[tuple[str, str, dict | None]] = []

    def fake_call(method, path, body=None):
        calls.append((method, path, body))
        return "ok"

    monkeypatch.setattr(mcp_server, "_call", fake_call)
    assert mcp_server.board_post(channel="c", author="A", body="hi", last_seen_id=9) == "ok"
    assert calls[-1][2]["last_seen_id"] == 9

    # Omitted stays omitted, so the default reply has no report fields.
    mcp_server.board_post(channel="c", author="A", body="hi")
    assert "last_seen_id" not in calls[-1][2]
