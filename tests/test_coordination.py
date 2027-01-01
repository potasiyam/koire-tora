from __future__ import annotations

import asyncio
import hashlib
import http.client
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn
from starlette.responses import JSONResponse

from app import create_app

ROOT = Path(__file__).resolve().parents[1]
ROLES = ("parent", "A", "B")
CHANNEL = "round-trip"


class Routes:
    def __init__(self, app):
        self.app = app
        self.token = app.state.token
        self.log = []
        self.block = None
        self.blocked = []

    def url(self, participant):
        return f"http://127.0.0.1:{self.port}/as/{participant}"

    def request(self, path, payload=None):
        request = urllib.request.Request(
            self.url("test") + path,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.load(response)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        _, prefix, participant, path = scope["path"].split("/", 3)
        assert prefix == "as"
        path = "/" + path
        raw_path = b"/" + scope["raw_path"].split(b"/", 3)[-1]
        scope = dict(scope, path=path, raw_path=raw_path)
        method = scope["method"]
        if self.block and participant == self.block[0] and path == "/api/messages":
            action = self.block[1]
            blocked = method == action
            if action == "ACK" and method == "POST":
                original_receive = receive
                buffered = []
                body = bytearray()
                while True:
                    chunk = await original_receive()
                    buffered.append(chunk)
                    body.extend(chunk.get("body", b""))
                    if not chunk.get("more_body"):
                        break
                blocked = bool(body) and json.loads(body).get("status") == "ACK"
                remaining = iter(buffered)

                async def receive():
                    chunk = next(remaining, None)
                    return chunk if chunk is not None else await original_receive()

            if blocked:
                self.blocked.append((participant, action, method))
                self.log.append((participant, method, path, 503, ()))
                await JSONResponse({"detail": "test route blocked"}, status_code=503)(
                    scope, receive, send,
                )
                return

        status = None
        chunks = bytearray()

        async def record(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            if message["type"] == "http.response.body":
                chunks.extend(message.get("body", b""))
                if not message.get("more_body"):
                    ids = ()
                    if path == "/api/messages" and status in (200, 201):
                        data = json.loads(chunks)
                        ids = tuple(row["id"] for row in (data if method == "GET" else [data]))
                    self.log.append((participant, method, path, status, ids))
            await send(message)

        await self.app(scope, receive, record)


@contextmanager
def serve_board(data_dir):
    routes = Routes(create_app(data_dir))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        routes.port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(
            routes, log_level="error", ws="none", timeout_graceful_shutdown=2,
        ))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 8
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started, "local test board did not start"
            yield routes
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive(), "local test board did not stop"


@pytest.fixture
def routes(tmp_path):
    with serve_board(tmp_path / "data") as board:
        yield board


@contextmanager
def workers(routes, transport):
    roster = {}
    processes = []

    def start(role, *, agent=None, timeout=12, pause=False):
        agent = agent or role
        args = [sys.executable, str(ROOT / "tests" / "participant.py"), agent, CHANNEL, role]
        env = dict(os.environ, MSGBOARD_URL=routes.url(agent), MSGBOARD_TOKEN=routes.token,
                   TEST_BOARD_TRANSPORT=transport, TEST_BOARD_TIMEOUT=str(timeout),
                   TEST_BOARD_PAUSE_AFTER_ACK=str(int(pause)))
        proc = subprocess.Popen(
            args, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        processes.append(proc)
        roster[agent] = (proc, args[2:], env)
        return proc

    try:
        yield start, roster
    finally:
        for proc in processes:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)


def await_condition(check, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.02)
    pytest.fail("timed out waiting for the test board condition")


def assert_complete(roster):
    deadline = time.monotonic() + 25
    for role, (proc, _, _) in roster.items():
        out, err = proc.communicate(timeout=max(0.1, deadline - time.monotonic()))
        assert proc.returncode == 0, (role, out, err)


def assert_round_trip(routes, roster):
    rows = [row for row in routes.request(f"/api/messages?channel={CHANNEL}&limit=1000")
            if "task:round-trip" in row["tags"]]
    assert [(row["author"], row["status"]) for row in rows] == [
        ("parent", None), ("A", "ACK"), ("A", None), ("B", "ACK"),
        ("B", "DONE"), ("parent", "ACK"), ("A", "DONE"), ("parent", "ACK"),
    ]
    assert [row["tags"] for row in rows] == [
        [f"to:{recipient}", "task:round-trip"]
        for recipient in ("A", "parent", "B", "A", "parent", "B", "parent", "A")
    ]
    source, a_ack, delegation, b_ack, b_done, receipt_b, a_done, receipt_a = rows
    original = json.loads(source["body"])
    assert original["next"] == "B"
    value = original["value"]
    assert len(value) == 32
    for role in ("A", "B"):
        _, args, env = roster[role]
        assert args == [role, CHANNEL, role]
        leaked = any(value in item for item in [*args, *env, *env.values()])
        assert not leaked, f"source value reached {role} outside the board"
    derived = hashlib.sha256(value.encode()).hexdigest()
    assert json.loads(delegation["body"]) == {"value": derived, "reply_to": "parent"}
    assert b_done["body"] == hashlib.sha256(derived.encode()).hexdigest()
    assert source["refs"] == []

    for reply, targets in (
        (a_ack, [source]), (delegation, [source]), (b_ack, [delegation]),
        (b_done, [delegation, source]), (receipt_b, [b_done]), (a_done, [source]),
        (receipt_a, [a_done]),
    ):
        assert reply["refs"] == [str(target["id"]) for target in targets]
        author = reply["author"]
        post = next(i for i, record in enumerate(routes.log)
                    if record == (author, "POST", "/api/messages", 201, (reply["id"],)))
        for target in targets:
            assert any(
                participant == author and method == "GET" and path == "/api/messages"
                and status == 200 and target["id"] in ids
                for participant, method, path, status, ids in routes.log[:post]
            ), (author, target["id"], reply["id"])
        assert reply["client_ref"].startswith(f"{CHANNEL}:round-trip:")


@pytest.mark.parametrize("transport", ["mcp", "cli"])
def test_round_trip(routes, transport):
    with workers(routes, transport) as (start, roster):
        for role in ROLES:
            start(role)
        assert_complete(roster)
        assert_round_trip(routes, roster)


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("action", ["GET", "POST", "ACK"])
def test_blocked_call_cannot_look_like_a_success(routes, role, action):
    routes.block = (role, action)
    with workers(routes, "cli") as (start, _):
        for child in ("A", "B"):
            start(child, timeout=10)
        parent = start("parent", timeout=10)
        out, err = parent.communicate(timeout=22)
        assert parent.returncode != 0, (out, err)
        assert (role, action, "GET" if action == "GET" else "POST") in routes.blocked, routes.log


def test_interrupted_participant_reuses_ack_without_duplicate_events(routes):
    with workers(routes, "cli") as (start, roster):
        interrupted = start("A", pause=True)
        start("B")
        start("parent")

        def accepted():
            acks = {ids[0] for participant, method, path, status, ids in routes.log
                    if (participant, method, path, status) == ("A", "POST", "/api/messages", 201)}
            return any(acks.intersection(ids) for participant, method, path, status, ids in routes.log
                       if (participant, method, path, status) == ("A", "GET", "/api/messages", 200))

        await_condition(accepted)
        interrupted.kill()
        interrupted.communicate(timeout=5)
        assert interrupted.returncode != 0
        messages = routes.request("/api/messages")
        ack = next(row for row in messages if row["author"] == "A")
        assert ack["status"] == "ACK"
        assert not any(row["author"] == "B" for row in messages)
        start("A")
        assert_complete(roster)
        assert_round_trip(routes, roster)
        assert ("A", "POST", "/api/messages", 200, (ack["id"],)) in routes.log
        events = routes.request("/api/events")
        assert len(events) == 8
        assert sum(event["agent"] == "A" and event["status"] == "ACK" for event in events) == 1


def test_board_restart_preserves_messages_and_retry_identity(tmp_path):
    data_dir = tmp_path / "data"
    payload = {"channel": CHANNEL, "author": "parent", "body": "persist",
               "client_ref": f"{CHANNEL}:round-trip:assign-a"}
    with serve_board(data_dir) as first:
        original = first.request("/api/messages", payload)
        events = first.request("/api/events")
    with serve_board(data_dir) as second:
        assert first.token == second.token
        assert second.request("/api/messages") == [original]
        assert second.request("/api/messages", dict(payload, body="different retry body")) == original
        assert ("test", "POST", "/api/messages", 200, (original["id"],)) in second.log
        assert second.request("/api/events") == events


def test_assignment_is_found_past_first_page(routes):
    for i in range(55):
        routes.request("/api/messages", {"channel": CHANNEL, "author": "other", "body": str(i)})
    with workers(routes, "cli") as (start, roster):
        for role in ROLES:
            start(role)
        assert_complete(roster)
        assert_round_trip(routes, roster)
    reads = [item[4] for item in routes.log if item[:4] == ("A", "GET", "/api/messages", 200)]
    assert reads[0] == tuple(range(1, 51))
    assert any(56 in ids for ids in reads[1:])


def test_claim_loser_gets_holder_and_does_not_work(routes):
    with workers(routes, "cli") as (start, _):
        participants = {agent: start("claim", agent=agent) for agent in ("A", "B")}
        results = {}
        for agent, proc in participants.items():
            out, err = proc.communicate(timeout=8)
            assert out, err
            results[agent] = (proc.returncode, json.loads(out))
    rows = routes.request("/api/messages")
    assert len(rows) == 1 and rows[0]["body"] == "worked"
    winner = rows[0]["author"]
    loser = "A" if winner == "B" else "B"
    assert results[winner] == (0, {"owner": winner})
    assert results[loser] == (1, {"error": 409, "holder": winner})
    assert (loser, "POST", "/api/claims", 409, ()) in routes.log


def test_first_holder_stops_after_lease_is_taken(routes):
    with workers(routes, "cli") as (start, _):
        former = start("lease", agent="A")
        await_condition(lambda: ("A", "POST", "/api/claims", 201, ()) in routes.log)
        await_condition(lambda: not routes.request("/api/claims")[0]["live"])
        replacement = start("claim", agent="B")
        out, err = replacement.communicate(timeout=8)
        assert replacement.returncode == 0, (out, err)
        out, err = former.communicate(timeout=8)
        assert former.returncode == 1 and out, err
        assert json.loads(out) == {"error": "lost_claim", "holder": "B"}
    assert ("A", "GET", "/api/claims", 200, ()) in routes.log
    assert [row["author"] for row in routes.request("/api/messages")] == ["B"]
    assert "claim_expired" in {event["type"] for event in routes.request("/api/events")}


def test_wait_stops_on_unavailable_board_without_waiting_for_timeout():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    result = subprocess.run(
        [sys.executable, str(ROOT / "cli.py"), "wait", "--channel", CHANNEL,
         "--ref", "1", "--author", "B", "--status", "ACK", "--to", "parent", "--timeout", "30"],
        env=dict(os.environ, MSGBOARD_URL=url, MSGBOARD_TOKEN="local-test"),
        cwd=ROOT, capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 1, result.stderr
    assert json.loads(result.stdout)["error"] == "unreachable"


@pytest.mark.parametrize("failure", [TimeoutError, http.client.RemoteDisconnected])
def test_transport_errors_keep_board_error_shape(monkeypatch, failure):
    import mcp_server

    def fail(*args, **kwargs):
        raise failure("connection interrupted")

    monkeypatch.setenv("MSGBOARD_TOKEN", "test-token")
    monkeypatch.setattr(urllib.request, "urlopen", fail)
    assert json.loads(mcp_server.board_read()) == {
        "error": "unreachable", "detail": "connection interrupted",
    }


def test_missing_token_reports_no_token(monkeypatch):
    import mcp_server

    def missing(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.delenv("MSGBOARD_TOKEN", raising=False)
    monkeypatch.setattr(Path, "read_text", missing)
    assert json.loads(mcp_server.board_read())["error"] == "no_token"


def test_wait_reply_drains_pages_then_backs_off(monkeypatch):
    assert importlib.util.find_spec("board_client") is not None, "shared wait is not implemented"
    import board_client

    elapsed = 0
    sleeps = []
    calls = []

    async def sleep(seconds):
        nonlocal elapsed
        sleeps.append(seconds)
        elapsed += seconds

    reply = {"id": 51, "author": "B", "status": "ACK", "refs": ["1"], "tags": ["to:parent"]}

    async def read(channel, since, limit, timeout_s):
        calls.append((channel, since, limit, timeout_s))
        if since == 0:
            return [dict(reply, id=i, author="other") for i in range(1, 51)]
        return [reply] if elapsed >= 15 else []

    monkeypatch.setattr(board_client.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(board_client.asyncio, "sleep", sleep)
    assert asyncio.run(board_client.wait_reply(
        read, "c", "1", "B", {"ACK"}, 0, 20, recipient="parent")) == reply
    assert sleeps == [1, 2, 4, 8]
    assert calls[:2] == [("c", 0, 50, 20), ("c", 50, 50, 20)]
    assert calls[-1] == ("c", 50, 50, 5)


def test_wait_reply_respects_deadline_and_board_errors(monkeypatch):
    assert importlib.util.find_spec("board_client") is not None, "shared wait is not implemented"
    import board_client

    elapsed = 0

    async def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds

    error = {"error": "unreachable"}

    async def offline(*args):
        return error

    async def empty(*args):
        return []

    monkeypatch.setattr(board_client.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(board_client.asyncio, "sleep", sleep)
    assert asyncio.run(board_client.wait_reply(
        offline, "c", "1", "B", {"ACK"}, 0, 5, recipient="parent")) == error
    assert elapsed == 0
    assert asyncio.run(board_client.wait_reply(
        empty, "c", "1", "B", {"ACK"}, 0, 2.5, recipient="parent")) is None
    assert elapsed == 2.5


@pytest.mark.parametrize(("timeout_s", "arrives"), [(3, 1.5), (3, 3), (30, 24)])
def test_wait_reply_finds_a_reply_that_arrives_during_the_last_backoff(monkeypatch, timeout_s, arrives):
    import board_client

    elapsed = 0
    calls = []
    reply = {"id": 5, "author": "B", "status": "ACK", "refs": ["1"], "tags": ["to:parent"]}

    async def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds

    async def read(channel, since, limit, read_timeout):
        calls.append((channel, since, limit, read_timeout))
        assert read_timeout >= 0
        return [reply] if elapsed >= arrives else []

    monkeypatch.setattr(board_client.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(board_client.asyncio, "sleep", sleep)

    assert asyncio.run(board_client.wait_reply(
        read, "c", "1", "B", {"ACK"}, 0, timeout_s, recipient="parent")) == reply
    # The final check lands exactly on the deadline: no sleep past it, no early return.
    assert elapsed == timeout_s
    # Nothing was consumed before the reply, so every read asks for the same page.
    assert {(channel, since, limit) for channel, since, limit, _ in calls} == {("c", 0, 50)}
    # The deadline read is immediate: no budget left, so it asks for no server
    # hold and the HTTP helper gives it the 1 s allowance instead (#32).
    assert calls[-1][3] == 0


def test_wait_reply_advances_since_past_messages_it_does_not_match(monkeypatch):
    import board_client

    elapsed = 0
    seen = []
    other = {"id": 7, "author": "other", "status": "ACK", "refs": ["1"], "tags": ["to:someone"]}
    reply = {"id": 8, "author": "B", "status": "ACK", "refs": ["1"], "tags": ["to:parent"]}

    async def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds

    async def read(channel, since, limit, read_timeout):
        seen.append(since)
        return [other] if since == 0 else [reply]

    monkeypatch.setattr(board_client.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(board_client.asyncio, "sleep", sleep)

    assert asyncio.run(board_client.wait_reply(
        read, "c", "1", "B", {"ACK"}, 0, 5, recipient="parent")) == reply
    # The next read asks only for messages after the one already consumed.
    assert seen == [0, 7]


def test_direct_wait_skips_a_relay_and_wrong_recipient_then_accepts_the_ack():
    import board_client

    relay = {"id": 2, "author": "blue", "status": "ACK", "refs": ["17"],
             "tags": ["to:other", "via:relay", "for:green"]}
    wrong = {"id": 3, "author": "blue", "status": "ACK", "refs": ["17"], "tags": ["to:other"]}
    valid = {"id": 4, "author": "blue", "status": "ACK", "refs": ["17"], "tags": ["to:parent"]}

    async def read(channel, since, limit, timeout_s):
        return [relay, wrong, valid]

    assert asyncio.run(board_client.wait_reply(
        read, "demo", "17", "blue", {"ACK"}, 0, 5, recipient="parent")) == valid
    assert asyncio.run(board_client.wait_reply(
        read, "demo", "17", "blue", {"ACK"}, 0, 5, observe=True)) == wrong


def test_distinct_reply_keys_store_both_acks_and_retries_replay(routes):
    def post(ref):
        return routes.request("/api/messages", {
            "channel": CHANNEL, "author": "parent", "body": f"received {ref}",
            "tags": ["to:blue", "task:check"], "refs": [str(ref)], "status": "ACK",
            "client_ref": f"{CHANNEL}:check:receive:{ref}",
        })

    first, second = post(19), post(20)
    assert first["id"] != second["id"]
    assert post(19) == first and post(20) == second
    stored = [row for row in routes.request("/api/messages") if row["author"] == "parent"]
    assert [row["id"] for row in stored] == [first["id"], second["id"]]


def test_handoff_closes_when_done_is_sent_to_a_third_party():
    import board_client

    rows = [
        {"id": 1, "author": "A", "status": None, "refs": [], "tags": ["to:B"]},
        {"id": 2, "author": "B", "status": "ACK", "refs": ["1"], "tags": ["to:A"]},
        {"id": 3, "author": "B", "status": "DONE", "refs": ["1"], "tags": ["to:parent"]},
    ]
    assert board_client.open_handoffs(rows[:-1], "B") == rows[:1]
    assert board_client.open_handoffs(rows, "B") == []


def test_handoff_stays_open_until_ack_names_the_assigner():
    import board_client

    rows = [
        {"id": 1, "author": "parent", "status": None, "refs": [], "tags": ["to:A"]},
        {"id": 2, "author": "A", "status": "ACK", "refs": ["1"], "tags": ["to:other"]},
        {"id": 3, "author": "A", "status": "DONE", "refs": ["1"], "tags": ["to:parent"]},
    ]
    assert board_client.open_handoffs(rows, "A") == rows[:1]

    rows.append({"id": 4, "author": "A", "status": "ACK", "refs": ["1"], "tags": ["to:parent"]})
    assert board_client.open_handoffs(rows, "A") == []


def test_handoff_stays_open_until_nack_names_the_assigner():
    import board_client

    rows = [
        {"id": 1, "author": "parent", "status": None, "refs": [], "tags": ["to:A"]},
        {"id": 2, "author": "A", "status": "NACK", "refs": ["1"], "tags": ["to:other"]},
    ]
    assert board_client.open_handoffs(rows, "A") == rows[:1]

    rows.append({"id": 3, "author": "A", "status": "NACK", "refs": ["1"], "tags": ["to:parent"]})
    assert board_client.open_handoffs(rows, "A") == []


def test_handoff_index_discards_closed_and_untracked_refs():
    import board_client

    index = board_client.handoff_index()
    for cycle in range(10_000):
        number = cycle * 3 + 1
        board_client.note_handoff(index, {
            "id": number, "author": "parent", "status": None, "refs": [], "tags": ["to:A"],
        }, "A")
        board_client.note_handoff(index, {
            "id": number + 1, "author": "A", "status": "ACK", "refs": [str(number)],
            "tags": ["to:parent"],
        }, "A")
        board_client.note_handoff(index, {
            "id": number + 2, "author": "A", "status": "DONE", "refs": [str(number), str(number + 1)],
            "tags": ["to:parent"],
        }, "A")
    assert index == {"replies": {}, "open": {}}


def test_handoff_index_retains_unresolved_rows_only():
    import board_client

    index = board_client.handoff_index()
    for number in range(1, 501):
        board_client.note_handoff(index, {
            "id": number, "author": "other", "status": None, "refs": [],
            "tags": ["to:other"], "body": "x" * 2000,
        }, "A")
    board_client.note_handoff(index, {
        "id": 501, "author": "parent", "status": None, "refs": [], "tags": ["to:A"], "body": "assign",
    }, "A")
    assert list(index["open"]) == ["501"]
    board_client.note_handoff(index, {
        "id": 502, "author": "A", "status": "ACK", "refs": ["501"], "tags": ["to:parent"],
    }, "A")
    assert index["replies"] == {"501": {"ACK"}}
    board_client.note_handoff(index, {
        "id": 503, "author": "A", "status": "DONE", "refs": ["501"], "tags": ["to:parent"],
    }, "A")
    assert index["open"] == {}
    assert index["replies"] == {}
