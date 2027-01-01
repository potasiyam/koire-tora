"""Bounded claim waits and one-call reply waits (#18, #16)."""
from __future__ import annotations

import asyncio
import json
import threading

import pytest
from fastapi.testclient import TestClient

import board_client
import cli
import mcp_server
from app import create_app


def run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def board(tmp_path):
    data_dir = tmp_path / "data"
    client = TestClient(create_app(data_dir))
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()
    return client, token, data_dir


def auth(token):
    return {"Authorization": f"Bearer {token}"}


async def no_sleep(_seconds):
    return None


class Board:
    """Blocking callables shaped like the REST client, with call counters."""

    def __init__(self, claims, acquire_results):
        self.claims = claims
        self.acquire_results = list(acquire_results)
        self.acquire_calls = 0
        self.list_calls = 0

    def list_claims(self):
        self.list_calls += 1
        return [dict(claim) for claim in self.claims]

    def acquire(self):
        self.acquire_calls += 1
        return self.acquire_results.pop(0) if self.acquire_results else {"error": 409}


HELD = {"name": "gpu", "owner": "other", "live": True, "expires_in": 60}


# --------------------------------------------------------------------------
# wait_claim
# --------------------------------------------------------------------------

def test_wait_acquires_once_the_holder_releases():
    board = Board([HELD], [{"name": "gpu", "owner": "me", "live": True}])

    async def release_during_sleep(_seconds):
        board.claims = []

    result = run(board_client.wait_claim(board.acquire, board.list_claims, "gpu", "me", 10,
                                         sleep=release_during_sleep))
    assert result["owner"] == "me"
    assert board.acquire_calls == 1
    assert board.list_calls == 2


def test_wait_takes_an_expired_lease():
    board = Board([{**HELD, "live": False}], [{"name": "gpu", "owner": "me"}])
    result = run(board_client.wait_claim(board.acquire, board.list_claims, "gpu", "me", 10,
                                         sleep=no_sleep))
    assert result["owner"] == "me"
    assert board.acquire_calls == 1


def test_wait_times_out_with_one_final_attempt():
    board = Board([HELD], [{"error": 409, "detail": "held"}])
    result = run(board_client.wait_claim(board.acquire, board.list_claims, "gpu", "me", 0,
                                         sleep=no_sleep))
    assert result["error"] == 409
    assert board.acquire_calls == 1  # no POST while the holder kept it, one at the deadline


def test_wait_continues_after_a_lost_race():
    board = Board([], [{"error": 409, "detail": "raced"}, {"name": "gpu", "owner": "me"}])
    result = run(board_client.wait_claim(board.acquire, board.list_claims, "gpu", "me", 10,
                                         sleep=no_sleep))
    assert result["owner"] == "me"
    assert board.acquire_calls == 2


def test_wait_returns_a_board_error_at_once():
    board = Board([HELD], [])
    board.list_claims = lambda: {"error": "unreachable"}
    result = run(board_client.wait_claim(board.acquire, board.list_claims, "gpu", "me", 10,
                                         sleep=no_sleep))
    assert result["error"] == "unreachable"
    assert board.acquire_calls == 0


def test_timed_out_wait_adds_one_conflict_and_keeps_the_lease(board):
    client, token, data_dir = board
    headers = auth(token)
    client.post("/api/claims", json={"name": "gpu", "owner": "holder", "ttl_s": 60}, headers=headers)
    lease = client.get("/api/claims", headers=headers).json()[0]["expires_at"]

    def acquire():
        r = client.post("/api/claims", json={"name": "gpu", "owner": "me", "ttl_s": 60}, headers=headers)
        return {"error": r.status_code, "detail": r.text} if r.status_code == 409 else r.json()

    def list_claims():
        return client.get("/api/claims", headers=headers).json()

    result = run(board_client.wait_claim(acquire, list_claims, "gpu", "me", 0.2, sleep=no_sleep))
    assert result["error"] == 409
    assert client.get("/api/claims", headers=headers).json()[0]["expires_at"] == lease
    conflicts = client.get("/api/events?type=claim_conflict", headers=headers).json()
    assert len(conflicts) == 1
    log = (data_dir / "conflicts.log").read_text(encoding="utf-8").splitlines()
    assert len(log) == 1


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def test_cli_wait_s_range():
    parser = cli.build_parser()
    base = ["claim_acquire", "--name", "gpu", "--owner", "me"]
    assert parser.parse_args([*base, "--wait-s", "0"]).wait_s == 0
    assert parser.parse_args([*base, "--wait-s", "300"]).wait_s == 300
    with pytest.raises(SystemExit) as exc:
        parser.parse_args([*base, "--wait-s", "301"])
    assert exc.value.code == 2


def test_cli_claim_wait_acquires_without_conflict(monkeypatch, capsys):
    calls = []
    claim = {"name": "gpu", "owner": "me", "live": True}

    def fake_call(method, path, body=None, **kwargs):
        calls.append((method, path))
        return "[]" if method == "GET" else json.dumps(claim)

    monkeypatch.setattr(cli, "_call", fake_call)
    assert cli.main(["claim_acquire", "--name", "gpu", "--owner", "me", "--wait-s", "5"]) == 0
    assert json.loads(capsys.readouterr().out) == claim
    assert calls == [("GET", "/api/claims"), ("POST", "/api/claims")]


def test_cli_claim_wait_conflict_exits_1(monkeypatch, capsys):
    def fake_call(method, path, body=None, **kwargs):
        return json.dumps([HELD]) if method == "GET" else json.dumps({"error": 409, "detail": "held"})

    monkeypatch.setattr(cli, "_call", fake_call)
    assert cli.main(["claim_acquire", "--name", "gpu", "--owner", "me", "--wait-s", "1"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == 409


# --------------------------------------------------------------------------
# MCP
# --------------------------------------------------------------------------

def no_request(*args, **kwargs):
    raise AssertionError("a request reached the board")


def test_mcp_claim_wait_rejects_out_of_range(monkeypatch):
    monkeypatch.setattr(mcp_server, "_call", no_request)
    result = json.loads(run(mcp_server.claim_acquire("gpu", "me", wait_s=301)))
    assert "error" in result


def test_mcp_claim_acquire_waits_and_acquires(monkeypatch):
    calls = []
    claim = {"name": "gpu", "owner": "me", "live": True}

    def fake_call(method, path, body=None, **kwargs):
        calls.append((method, path))
        return "[]" if method == "GET" else json.dumps(claim)

    monkeypatch.setattr(mcp_server, "_call", fake_call)
    result = json.loads(run(mcp_server.claim_acquire("gpu", "me", wait_s=5)))
    assert result == claim
    assert calls == [("GET", "/api/claims"), ("POST", "/api/claims")]


def test_mcp_claim_wait_stops_on_cancellation(monkeypatch):
    posted = []

    def fake_call(method, path, body=None, **kwargs):
        if method == "POST":
            posted.append(path)
            return json.dumps({"name": "gpu", "owner": "me"})
        return json.dumps([HELD])

    monkeypatch.setattr(mcp_server, "_call", fake_call)

    async def scenario():
        task = asyncio.create_task(mcp_server.claim_acquire("gpu", "me", wait_s=300))
        await asyncio.sleep(0.05)  # first poll done, now sleeping between polls
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())
    assert posted == []  # no acquire was sent while another owner held the claim


def test_mcp_board_wait_requires_exactly_one_audience(monkeypatch):
    monkeypatch.setattr(mcp_server, "_call", no_request)
    for audience in ({}, {"recipient": "parent", "observe": True}):
        result = json.loads(run(mcp_server.board_wait("c", "1", "a", ["ACK"], **audience)))
        assert "error" in result


def test_mcp_board_wait_validates_timeout(monkeypatch):
    monkeypatch.setattr(mcp_server, "_call", no_request)
    result = json.loads(run(mcp_server.board_wait("c", "1", "a", ["ACK"], recipient="p",
                                                  timeout_s=301)))
    assert "error" in result


def reply_board(messages):
    """Patch _call with a page of decoded messages."""
    def fake_call(method, path, body=None, **kwargs):
        return json.dumps(messages)
    return fake_call


def test_mcp_claim_acquire_without_wait_does_not_block_other_tool_calls(monkeypatch):
    """Two tool calls through a real MCP connection.

    The zero-wait path used to call the blocking ``_call`` inside the async
    tool, stalling the server's event loop for the whole board round-trip.
    The acquire blocks on an event that the test only sets once ``claim_list``
    has answered, so no timing threshold decides the outcome.
    """
    release = threading.Event()

    def slow_call(method, path, body=None, **kwargs):
        if method == "POST":  # only the acquire is slow; claim_list must stay fast
            assert release.wait(10), "claim_list never answered while the acquire was pending"
            return json.dumps({"name": "gpu", "owner": "me"})
        return json.dumps([])

    monkeypatch.setattr(mcp_server, "_call", slow_call)

    async def scenario():
        from mcp import Client

        async with Client(mcp_server.mcp) as client:
            acquire = asyncio.create_task(
                client.call_tool("claim_acquire", {"name": "gpu", "owner": "me"}))
            await asyncio.sleep(0.1)
            await client.call_tool("claim_list", {})
            answered_first = not acquire.done()
            release.set()
            await acquire
            return answered_first

    assert run(scenario())


def test_mcp_board_wait_rejects_unknown_statuses(monkeypatch):
    monkeypatch.setattr(mcp_server, "_call", no_request)
    result = json.loads(run(mcp_server.board_wait("c", "1", "a", ["ack"], recipient="p")))
    assert "error" in result


def test_mcp_board_wait_returns_a_direct_reply(monkeypatch):
    row = {"id": 5, "author": "peer", "status": "ACK", "refs": ["17"],
           "tags": ["to:parent"], "body": "ok"}
    monkeypatch.setattr(mcp_server, "_call", reply_board([row]))
    result = json.loads(run(mcp_server.board_wait("c", "17", "peer", ["ACK"], recipient="parent",
                                                  since=0, timeout_s=5)))
    assert result["id"] == 5


def test_mcp_board_wait_ignores_a_reply_for_someone_else(monkeypatch):
    row = {"id": 5, "author": "peer", "status": "ACK", "refs": ["17"],
           "tags": ["to:other"], "body": "ok"}
    monkeypatch.setattr(mcp_server, "_call", reply_board([row]))
    result = json.loads(run(mcp_server.board_wait("c", "17", "peer", ["ACK"], recipient="parent",
                                                  since=0, timeout_s=0.1)))
    assert result == {"error": "timeout"}


def test_mcp_board_wait_ignores_a_relayed_reply(monkeypatch):
    row = {"id": 5, "author": "peer", "status": "ACK", "refs": ["17"],
           "tags": ["to:parent", "via:relay"], "body": "ok"}
    monkeypatch.setattr(mcp_server, "_call", reply_board([row]))
    result = json.loads(run(mcp_server.board_wait("c", "17", "peer", ["ACK"], recipient="parent",
                                                  since=0, timeout_s=0.1)))
    assert result == {"error": "timeout"}


def test_mcp_board_wait_does_not_block_other_calls(monkeypatch):
    state = {"post_done": False}

    def fake_call(method, path, body=None, **kwargs):
        if method == "POST":
            state["post_done"] = True
            return json.dumps({"id": 1})
        return json.dumps([])

    monkeypatch.setattr(mcp_server, "_call", fake_call)

    async def scenario():
        wait = asyncio.create_task(mcp_server.board_wait(
            "c", "17", "peer", ["ACK"], recipient="parent", since=0, timeout_s=0.2))
        await asyncio.sleep(0.05)
        await asyncio.to_thread(mcp_server._call, "POST", "/api/messages", {})
        return await wait

    assert state["post_done"] is False
    result = json.loads(run(scenario()))
    assert state["post_done"] is True
    assert result == {"error": "timeout"}


def test_mcp_board_wait_returns_a_board_error(monkeypatch):
    monkeypatch.setattr(mcp_server, "_call",
                        lambda *a, **k: json.dumps({"error": "unreachable"}))
    result = json.loads(run(mcp_server.board_wait("c", "17", "peer", ["ACK"], recipient="parent",
                                                  since=0, timeout_s=5)))
    assert result["error"] == "unreachable"
