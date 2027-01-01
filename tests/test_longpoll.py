"""Long-poll reads (#16): wait, wake-up, cap, pacing and client wiring."""
from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
    assert 1 <= len(calls) <= 4  # initial read, lock-free re-check, one after the wait


def test_no_database_read_happens_while_holding_the_wait_lock(board, monkeypatch):
    """The global condition lock must never be held across a SQLite read."""
    client, token = board
    condition = client.app.state.message_condition
    violations = []
    original = db.list_messages

    def checking(*args, **kwargs):
        if condition._is_owned():
            violations.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(db, "list_messages", checking)
    timed_get(client, token, "/api/messages?wait=0.4")
    assert violations == []


def test_wait_is_capped_by_the_server(tmp_path):
    data_dir = tmp_path / "data"
    app = create_app(data_dir, longpoll_max_s=0.3)
    client = TestClient(app)
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()
    _, elapsed = timed_get(client, token, "/api/messages?wait=100")
    assert 0.25 <= elapsed < 3
    # No upper bound on the parameter: a huge value is capped, not rejected.
    response, elapsed = timed_get(client, token, "/api/messages?wait=1000000000")
    assert response.status_code == 200 and elapsed < 3


def test_wait_is_validated(board):
    client, token = board
    assert client.get("/api/messages?wait=-1", headers=auth(token)).status_code == 422
    assert client.get("/api/messages?wait=abc", headers=auth(token)).status_code == 422


def test_waiters_are_bounded_so_the_board_stays_responsive(tmp_path):
    """MAX_WAITERS+10 concurrent waiters: the surplus returns without blocking."""
    data_dir = tmp_path / "data"
    max_waiters = 4
    app = create_app(data_dir, longpoll_max_s=5, max_waiters=max_waiters)
    client = TestClient(app)
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()

    outcomes = []
    lock = threading.Lock()
    start = threading.Barrier(max_waiters + 10 + 1)

    def waiter():
        start.wait()
        started = time.monotonic()
        response = client.get("/api/messages?wait=5", headers=auth(token))
        with lock:
            outcomes.append((response.status_code, time.monotonic() - started))

    threads = [threading.Thread(target=waiter) for _ in range(max_waiters + 10)]
    for thread in threads:
        thread.start()
    start.wait()
    time.sleep(1.0)
    with lock:
        returned = len(outcomes)
    # Without the bound all 14 would still be blocked here.
    assert returned >= 10

    started = time.monotonic()
    post(client, token)
    assert client.get("/healthz").status_code == 200
    assert time.monotonic() - started < 1

    for thread in threads:
        thread.join(timeout=10)
    assert len(outcomes) == max_waiters + 10
    assert all(status == 200 for status, _ in outcomes)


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


def test_longpoll_cap_constants_agree():
    import app

    assert app.MAX_LONGPOLL_S == board_client.LONGPOLL_CAP_S


def test_http_timeout_outlasts_the_wait_within_bounds():
    assert board_client.http_timeout(0) == 5
    assert board_client.http_timeout(1) == 6
    assert board_client.http_timeout(board_client.LONGPOLL_CAP_S) == 30
    assert board_client.http_timeout(300) == 30


def test_http_timeout_is_bounded_by_a_reply_budget():
    # Remaining deadline plus the 1 s allowance the wait spec documents.
    assert board_client.http_timeout(1, 1) == 2
    assert board_client.http_timeout(5, 3) == 4
    assert board_client.http_timeout(board_client.LONGPOLL_CAP_S,
                                     board_client.LONGPOLL_CAP_S) == 26
    # A budget never extends the timeout past the plain bound.
    assert board_client.http_timeout(300, 300) == 30
    # The final read of a wait has no budget left: exactly the allowance,
    # not the 5 s standalone floor. A sub-second budget keeps its fraction.
    assert board_client.http_timeout(0, 0) == 1
    assert board_client.http_timeout(0, 0.5) == 1.5
    assert board_client.http_timeout(0, 0.01) == pytest.approx(1.01)


def test_reply_reads_pass_the_remaining_budget_to_the_http_timeout(monkeypatch):
    calls = []

    def call(method, path, body=None, **options):
        calls.append((path, options.get("timeout_s")))
        return "[]"

    monkeypatch.setattr(mcp_server, "_call", call)
    asyncio.run(mcp_server._read_messages("c", 0, 50, 1.0))
    assert len(calls) == 1
    path, timeout_s = calls[0]
    assert "wait=1" in path and timeout_s == 2

    calls.clear()
    monkeypatch.setattr(cli, "_call", call)
    asyncio.run(cli._read("c", 0, 50, 1.0))
    assert len(calls) == 1
    path, timeout_s = calls[0]
    assert "wait=1" in path and timeout_s == 2


@pytest.mark.parametrize("client", ["cli", "mcp"])
def test_reply_reads_preserve_fractional_and_zero_wait_budgets(monkeypatch, client):
    calls = []

    def call(method, path, body=None, **options):
        calls.append((path, options.get("timeout_s")))
        return "[]"

    _install_call(monkeypatch, client, call)
    reader = cli._read if client == "cli" else mcp_server._read_messages
    asyncio.run(reader("c", 0, 50, 0.75))
    asyncio.run(reader("c", 0, 50, 0))

    assert len(calls) == 2
    fractional_params = urllib.parse.parse_qs(urllib.parse.urlsplit(calls[0][0]).query)
    zero_params = urllib.parse.parse_qs(urllib.parse.urlsplit(calls[1][0]).query)
    assert fractional_params["wait"] == ["0.75"] and calls[0][1] == 1.75
    assert "wait" not in zero_params and calls[1][1] == 1


@pytest.fixture()
def fake_clock(monkeypatch):
    clock = [0.0]

    async def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(board_client.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(board_client.asyncio, "sleep", sleep)
    return clock


def _install_call(monkeypatch, client, call):
    monkeypatch.setattr(cli if client == "cli" else mcp_server, "_call", call)


def _run_wait(client):
    """One one-second reply wait through the CLI's or the MCP server's reader."""
    if client == "cli":
        return asyncio.run(board_client.wait_reply(
            cli._read, "c", "1", "peer", {"ACK"}, 0, 1, recipient="parent", blocking=True))
    result = json.loads(asyncio.run(mcp_server.board_wait(
        "c", "1", "peer", ["ACK"], recipient="parent", timeout_s=1)))
    return None if result == {"error": "timeout"} else result


@pytest.mark.parametrize("client", ["cli", "mcp"])
def test_two_read_wait_bounds_the_final_read(monkeypatch, fake_clock, client):
    """#32: an instant empty first page, then a stalled read.

    The final read must not ask the server to hold again, and its socket
    budget must fit the allowance, so the wait ends a second past the
    deadline instead of several.
    """
    calls = []

    def call(method, path, body=None, **options):
        calls.append((path, options.get("timeout_s")))
        if len(calls) > 1:
            fake_clock[0] += options.get("timeout_s") or 0  # the stalled read uses its whole budget
        return "[]"

    _install_call(monkeypatch, client, call)
    assert _run_wait(client) is None
    assert len(calls) == 2
    first_path, first_timeout = calls[0]
    final_path, final_timeout = calls[1]
    assert "wait=1" in first_path and first_timeout == 2
    assert "wait=" not in final_path
    assert final_timeout <= board_client.REPLY_WAIT_ALLOWANCE_S
    assert fake_clock[0] <= 1 + board_client.REPLY_WAIT_ALLOWANCE_S


@pytest.mark.parametrize("client", ["cli", "mcp"])
def test_two_read_wait_keeps_a_reply_from_the_final_read(monkeypatch, fake_clock, client):
    """#32: dropping the final immediate read would lose this reply."""
    row = {"id": 5, "author": "peer", "status": "ACK", "refs": ["1"],
           "tags": ["to:parent"], "body": "ok"}
    calls = []

    def call(method, path, body=None, **options):
        calls.append(path)
        return "[]" if len(calls) == 1 else json.dumps([row])

    _install_call(monkeypatch, client, call)
    assert _run_wait(client) == row
    assert len(calls) == 2


@contextlib.contextmanager
def slow_responder(delay, payload="[]"):
    """A board endpoint that answers ``payload`` after sleeping ``delay``."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            time.sleep(delay)
            body = payload.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_board_wait_is_bounded_when_the_board_stalls(monkeypatch):
    with slow_responder(3.0) as url:
        monkeypatch.setattr(board_client, "BASE_URL", url)
        monkeypatch.setenv("KOIRE_TORA_TOKEN", "t")
        started = time.monotonic()
        result = json.loads(asyncio.run(mcp_server.board_wait(
            "c", "1", "peer", ["ACK"], recipient="parent", timeout_s=1)))
        elapsed = time.monotonic() - started
    assert "error" in result
    # One read of at most remaining + 1 s, not the stalled responder's 3 s.
    # Measured ~2.07 s; 2.6 keeps headroom for load while still failing if the
    # bound regresses to ~3 s.
    assert 1 <= elapsed < 2.6


def test_board_wait_keeps_a_reply_that_arrives_at_the_deadline(monkeypatch):
    row = {"id": 5, "author": "peer", "status": "ACK", "refs": ["17"],
           "tags": ["to:parent"], "body": "ok"}
    with slow_responder(1.05, json.dumps([row])) as url:
        monkeypatch.setattr(board_client, "BASE_URL", url)
        monkeypatch.setenv("KOIRE_TORA_TOKEN", "t")
        result = json.loads(asyncio.run(mcp_server.board_wait(
            "c", "17", "peer", ["ACK"], recipient="parent", timeout_s=1)))
    assert result["id"] == 5


def test_cli_board_read_caps_the_forwarded_wait(monkeypatch):
    requests = []

    def call(method, path, body=None, **options):
        requests.append((path, options.get("timeout_s")))
        return "[]"

    monkeypatch.setattr(cli, "_call", call)
    assert cli.main(["board_read", "--wait", "100"]) == 0
    path, timeout_s = requests[0]
    assert f"wait={board_client.LONGPOLL_CAP_S}" in path
    assert timeout_s == board_client.http_timeout(board_client.LONGPOLL_CAP_S)
