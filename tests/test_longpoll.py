"""Long-poll reads (#16): wait, wake-up, cap, pacing and client wiring."""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import board_client  # noqa: E402
import cli  # noqa: E402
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


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def post(client, token, channel="c", body="hello"):
    response = client.post(
        "/api/messages",
        json={"channel": channel, "author": "a", "body": body},
        headers=auth(token),
    )
    assert response.status_code == 201
    return response.json()


def timed_get(client, token, path):
    started = time.monotonic()
    response = client.get(path, headers=auth(token))
    return response, time.monotonic() - started


# --------------------------------------------------------------------------
# server
# --------------------------------------------------------------------------

def test_wait_times_out_with_an_empty_list(board):
    client, token = board
    response, elapsed = timed_get(client, token, "/api/messages?wait=0.5")
    assert response.status_code == 200
    assert response.json() == []
    assert 0.4 <= elapsed < 3


def test_wait_returns_a_new_message_as_soon_as_it_is_posted(board):
    client, token = board
    poster = TestClient(client.app)

    def post_later():
        time.sleep(0.3)
        post(poster, token)

    thread = threading.Thread(target=post_later)
    thread.start()
    try:
        response, elapsed = timed_get(client, token, "/api/messages?wait=5")
    finally:
        thread.join()
    assert [m["body"] for m in response.json()] == ["hello"]
    assert elapsed < 3  # woke on the post, not after the 5 s wait


def test_wait_respects_the_since_cursor(board):
    client, token = board
    first = post(client, token)
    poster = TestClient(client.app)

    def post_later():
        time.sleep(0.3)
        post(poster, token, body="second")

    thread = threading.Thread(target=post_later)
    thread.start()
    try:
        response, elapsed = timed_get(
            client, token, f"/api/messages?since={first['id']}&wait=5"
        )
    finally:
        thread.join()
    assert [m["body"] for m in response.json()] == ["second"]
    assert elapsed < 3


def test_wait_does_not_busy_loop(board, monkeypatch):
    client, token = board
    calls = []
    original = db.list_messages

    def counting(*args, **kwargs):
        calls.append(time.monotonic())
        return original(*args, **kwargs)

    monkeypatch.setattr(db, "list_messages", counting)
    _, elapsed = timed_get(client, token, "/api/messages?wait=0.6")
    assert elapsed >= 0.5
    assert 1 <= len(calls) <= 4  # initial read, lock re-check, one after the wait


def test_wait_is_capped_by_the_server(tmp_path):
    data_dir = tmp_path / "data"
    app = create_app(data_dir, longpoll_max_s=0.3)
    client = TestClient(app)
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()
    _, elapsed = timed_get(client, token, "/api/messages?wait=100")
    assert 0.25 <= elapsed < 3


def test_wait_is_validated(board):
    client, token = board
    assert client.get("/api/messages?wait=-1", headers=auth(token)).status_code == 422
    assert client.get("/api/messages?wait=301", headers=auth(token)).status_code == 422


# --------------------------------------------------------------------------
# clients
# --------------------------------------------------------------------------

def test_board_read_wait_sends_the_wait_parameter(monkeypatch, capsys):
    requests = []

    def call(method, path, body=None, **options):
        requests.append((method, path, options.get("timeout_s")))
        return "[]"

    monkeypatch.setattr(cli, "_call", call)
    assert cli.main(["board_read", "--wait", "5"]) == 0
    assert len(requests) == 1
    method, path, timeout_s = requests[0]
    assert method == "GET" and "wait=5" in path
    assert timeout_s > 5  # the HTTP timeout must outlast the server wait
    assert json.loads(capsys.readouterr().out) == []


def test_mcp_board_wait_uses_the_server_wait(monkeypatch):
    row = {"id": 5, "author": "peer", "status": "ACK", "refs": ["17"],
           "tags": ["to:parent"], "body": "ok"}
    paths = []

    def call(method, path, body=None, **kwargs):
        paths.append(path)
        return json.dumps([row])

    monkeypatch.setattr(mcp_server, "_call", call)
    result = json.loads(asyncio.run(mcp_server.board_wait(
        "c", "17", "peer", ["ACK"], recipient="parent", since=0, timeout_s=5)))
    assert result["id"] == 5
    assert paths and all("wait=" in path for path in paths)


def test_blocking_poll_does_not_back_off_after_a_long_read(monkeypatch):
    elapsed = 0.0
    sleeps = []

    async def sleep(seconds):
        nonlocal elapsed
        sleeps.append(seconds)
        elapsed += seconds

    async def read(channel, since, limit, timeout_s):
        nonlocal elapsed
        elapsed += timeout_s  # the read used its whole wait
        return []

    monkeypatch.setattr(board_client.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(board_client.asyncio, "sleep", sleep)
    assert asyncio.run(board_client.wait_reply(
        read, "c", "1", "B", {"ACK"}, 0, 2, recipient="parent", blocking=True,
    )) is None
    assert sleeps == []
