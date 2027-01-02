"""Channel mode of the MCP board_wait (#35): any-message waits and cursors."""
from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import board_client  # noqa: E402
import mcp_server  # noqa: E402
from app import create_app  # noqa: E402


def run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def fake_clock(monkeypatch):
    clock = [0.0]

    async def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(board_client.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(board_client.asyncio, "sleep", sleep)
    return clock


# --------------------------------------------------------------------------
# client-level: matching, paging and cursors
# --------------------------------------------------------------------------

def test_channel_wait_returns_an_immediate_match():
    row = {"id": 5, "tags": ["to:me"], "body": "hello"}

    async def read(channel, since, limit, timeout_s):
        return [row]

    assert run(board_client.wait_channel(read, "c", 0, 5, blocking=True)) == {
        "message": row, "cursor": 5}


def test_channel_wait_finds_a_match_later_on_the_same_page():
    page = [{"id": i, "tags": []} for i in range(1, 40)]
    page.append({"id": 40, "tags": ["to:me"], "body": "match"})

    async def read(channel, since, limit, timeout_s):
        return page

    result = run(board_client.wait_channel(read, "c", 0, 5, to="me", blocking=True))
    assert result == {"message": page[-1], "cursor": 40}


def test_channel_wait_pages_past_more_than_fifty_rows():
    pages = [[{"id": i, "tags": []} for i in range(1, 51)],
             [{"id": 51, "tags": []}, {"id": 52, "tags": ["to:me"], "body": "match"}]]
    calls = []

    async def read(channel, since, limit, timeout_s):
        calls.append((channel, since))
        return pages.pop(0)

    result = run(board_client.wait_channel(read, "c", 0, 5, to="me", blocking=True))
    assert result["message"]["id"] == 52 and result["cursor"] == 52
    # The second page starts after the last row of the first, not at the match.
    assert calls == [("c", 0), ("c", 50)]


def test_channel_wait_exact_to_filter():
    async def read(channel, since, limit, timeout_s):
        return [{"id": 1, "tags": ["to:alice2"]}, {"id": 2, "tags": ["to:alice"]}]

    result = run(board_client.wait_channel(read, "c", 0, 5, to="alice", blocking=True))
    assert result["message"]["id"] == 2


def test_channel_wait_timeout_reports_the_last_scanned_row(fake_clock):
    pages = [[{"id": 3, "tags": []}, {"id": 4, "tags": ["to:other"]}]]

    async def read(channel, since, limit, timeout_s):
        fake_clock[0] += timeout_s  # the server holds the read for its whole budget
        return pages.pop(0) if pages else []

    result = run(board_client.wait_channel(read, "c", 2, 0.5, to="me", blocking=True))
    assert result == {"error": "timeout", "cursor": 4}


def test_channel_wait_returns_a_board_error_unchanged():
    error = {"error": "unreachable", "detail": "connection refused"}

    async def read(channel, since, limit, timeout_s):
        return error

    assert run(board_client.wait_channel(read, "c", 0, 5, blocking=True)) == error


# --------------------------------------------------------------------------
# MCP tool: modes, validation and request discipline
# --------------------------------------------------------------------------

def no_request(*args, **kwargs):
    pytest.fail("a rejected call must not reach the board")


@pytest.mark.parametrize("kwargs", [
    {"ref": "1", "to": "me"},
    {"recipient": "me", "to": "me"},
    {"observe": True, "to": "me"},
    {"ref": "1"},
    {"author": "a", "statuses": ["ACK"], "recipient": "me"},
    {"statuses": ["ACK"], "recipient": "me"},
    {"ref": "1", "author": "a", "statuses": ["ACK"]},
    {"ref": "1", "author": "a", "statuses": ["ACK"], "recipient": "me", "observe": True},
    {"ref": "1", "author": "a", "statuses": ["ACK"], "recipient": "me", "to": "me"},
])
def test_channel_wait_rejects_mixed_or_incomplete_modes(monkeypatch, kwargs):
    monkeypatch.setattr(mcp_server, "_call", no_request)
    result = json.loads(run(mcp_server.board_wait("c", timeout_s=1, **kwargs)))
    assert "error" in result


@pytest.mark.parametrize("timeout_s", [0, -1, 301])
def test_channel_wait_validates_timeout(monkeypatch, timeout_s):
    monkeypatch.setattr(mcp_server, "_call", no_request)
    assert "error" in json.loads(run(mcp_server.board_wait("c", timeout_s=timeout_s)))


def test_channel_wait_rejects_an_empty_to_filter(monkeypatch):
    monkeypatch.setattr(mcp_server, "_call", no_request)
    assert "error" in json.loads(run(mcp_server.board_wait("c", to="", timeout_s=1)))


@pytest.mark.parametrize("kwargs", [
    {},
    {"ref": "1", "author": "a", "statuses": ["ACK"], "recipient": "me"},
])
def test_channel_wait_rejects_an_empty_channel(monkeypatch, kwargs):
    # An empty channel would drop the filter and read every channel.
    monkeypatch.setattr(mcp_server, "_call", no_request)
    result = json.loads(run(mcp_server.board_wait("", since=17, timeout_s=1, **kwargs)))
    assert result == {"error": "channel must not be empty"}


def test_channel_mode_read_is_scoped_to_the_channel(monkeypatch, fake_clock):
    paths = []

    def call(method, path, body=None, **options):
        paths.append(path)
        return "[]"

    monkeypatch.setattr(mcp_server, "_call", call)
    run(mcp_server.board_wait(channel="koire-dev", since=17, timeout_s=1))
    assert paths
    assert all("channel=koire-dev" in path for path in paths)


def test_reply_mode_timeout_shape_is_unchanged(monkeypatch):
    monkeypatch.setattr(mcp_server, "_call", lambda *a, **k: "[]")
    result = json.loads(run(mcp_server.board_wait(
        "c", "17", "peer", ["ACK"], recipient="parent", timeout_s=0.1)))
    assert result == {"error": "timeout"}


def test_quiet_channel_wait_makes_two_reads_and_writes_nothing(monkeypatch, fake_clock):
    calls = []

    def call(method, path, body=None, **options):
        calls.append((method, path, options.get("timeout_s")))
        return "[]"  # an instant empty read; the poll's one-second pause paces it

    monkeypatch.setattr(mcp_server, "_call", call)
    result = json.loads(run(mcp_server.board_wait(channel="c", timeout_s=1)))
    assert result == {"error": "timeout", "cursor": 0}
    # One long-poll read plus the final immediate read; no presence or cursor
    # write, and a quiet wait costs exactly two requests.
    assert [(method, path.split("?")[0]) for method, path, _ in calls] == [
        ("GET", "/api/messages"), ("GET", "/api/messages")]
    assert "wait=1" in calls[0][1]
    assert "wait=" not in calls[1][1]
    assert calls[1][2] <= board_client.REPLY_WAIT_ALLOWANCE_S


def test_channel_wait_respects_the_server_cap(monkeypatch, fake_clock):
    calls = []

    def call(method, path, body=None, **options):
        calls.append((path, options.get("timeout_s")))
        fake_clock[0] += options.get("timeout_s") or 0
        return "[]"

    monkeypatch.setattr(mcp_server, "_call", call)
    run(mcp_server.board_wait(channel="c", timeout_s=30))
    assert f"wait={board_client.LONGPOLL_CAP_S}" in calls[0][0]
    assert calls[0][1] == board_client.http_timeout(board_client.LONGPOLL_CAP_S)


def test_channel_wait_does_not_block_other_mcp_calls(monkeypatch):
    state = {"post_done": False, "wake": threading.Event()}

    def call(method, path, body=None, **kwargs):
        if method == "POST":
            state["post_done"] = True
            state["wake"].set()
            return json.dumps({"id": 1})
        state["wake"].wait(10)
        return "[]"

    monkeypatch.setattr(mcp_server, "_call", call)

    async def scenario():
        wait = asyncio.create_task(mcp_server.board_wait(channel="c", timeout_s=0.2))
        await asyncio.sleep(0.05)
        await asyncio.to_thread(mcp_server._call, "POST", "/api/messages", {})
        return await wait

    assert state["post_done"] is False
    result = json.loads(run(scenario()))
    assert state["post_done"] is True
    assert result["error"] == "timeout"


# --------------------------------------------------------------------------
# real HTTP flow on a temporary port
# --------------------------------------------------------------------------

@contextlib.contextmanager
def serve_board(data_dir):
    app = create_app(data_dir)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(
            app, log_level="error", ws="none", timeout_graceful_shutdown=2))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 8
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started, "local test board did not start"
            token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()
            yield f"http://127.0.0.1:{port}", token
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive(), "local test board did not stop"


def http_post(base, token, channel="c", body="hello", tags=()):
    request = urllib.request.Request(
        base + "/api/messages",
        data=json.dumps({"channel": channel, "author": "a", "body": body,
                         "tags": list(tags)}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read())


@contextlib.contextmanager
def pointed_at(base, token, monkeypatch):
    monkeypatch.setattr(board_client, "BASE_URL", base)
    monkeypatch.setenv("KOIRE_TORA_TOKEN", token)
    yield


def test_channel_wait_wakes_on_a_real_post(tmp_path, monkeypatch):
    with serve_board(tmp_path / "data") as (base, token), pointed_at(base, token, monkeypatch):
        http_post(base, token, channel="other", body="cross-channel noise")

        def post_later():
            time.sleep(0.4)
            http_post(base, token, channel="c", body="wanted")

        thread = threading.Thread(target=post_later)
        thread.start()
        try:
            started = time.monotonic()
            result = json.loads(run(mcp_server.board_wait(channel="c", timeout_s=5)))
            elapsed = time.monotonic() - started
        finally:
            thread.join()
    assert result["message"]["body"] == "wanted"
    assert result["cursor"] == result["message"]["id"]
    assert elapsed < 4  # woke on the post, not after the 5 s wait


def test_channel_wait_filters_and_resumes_on_a_real_board(tmp_path, monkeypatch):
    with serve_board(tmp_path / "data") as (base, token), pointed_at(base, token, monkeypatch):
        http_post(base, token, body="for alice2", tags=["to:alice2"])
        second = http_post(base, token, body="for alice", tags=["to:alice"])
        result = json.loads(run(mcp_server.board_wait(channel="c", timeout_s=2, to="alice")))
        assert result["message"]["id"] == second["id"]
        assert result["cursor"] == second["id"]
        # Resume from the cursor: nothing new, so it times out where it stopped.
        again = json.loads(run(mcp_server.board_wait(
            channel="c", since=result["cursor"], timeout_s=0.4)))
    assert again == {"error": "timeout", "cursor": second["id"]}


def test_channel_wait_fractional_timeout_wakes_promptly(tmp_path, monkeypatch):
    with serve_board(tmp_path / "data") as (base, token), pointed_at(base, token, monkeypatch):
        started = time.monotonic()
        result = json.loads(run(mcp_server.board_wait(channel="c", timeout_s=0.6)))
        elapsed = time.monotonic() - started
    assert result == {"error": "timeout", "cursor": 0}
    assert 0.5 <= elapsed < 3
