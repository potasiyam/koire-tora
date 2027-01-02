from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

import mcp_server

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def cli():
    assert importlib.util.find_spec("cli") is not None, "CLI is not implemented"
    import cli

    return cli


def test_cli_exposes_all_mcp_tools(cli):
    parser = cli.build_parser()
    names = {tool.name for tool in asyncio.run(mcp_server.mcp.list_tools())}
    commands = next(action.choices for action in parser._actions if action.choices)
    # board_wait is the MCP form of the CLI's `wait`; pending and doctor are CLI-only.
    assert set(commands) - {"wait", "pending", "doctor"} == names - {"board_wait"}
    assert {"wait", "pending"} <= set(commands)


@pytest.mark.parametrize(("tool", "kwargs", "options"), [
    ("board_post", {"channel": "c", "author": "A", "body": "stdin é",
                    "tags": ["to:B", "task:t"], "refs": ["1", "2"], "status": "ACK",
                    "client_ref": "c:t:ack"},
     ["--channel", "c", "--author", "A", "--body", "-", "--tag", "to:B", "--tag", "task:t",
      "--ref", "1", "--ref", "2", "--status", "ACK", "--client-ref", "c:t:ack"]),
    ("board_post", {"channel": "c", "author": "A", "body": "plain"},
     ["--channel", "c", "--author", "A", "--body", "plain"]),
    ("board_post", {"channel": "c", "author": "A", "body": "hi", "broadcast": True},
     ["--channel", "c", "--author", "A", "--body", "hi", "--broadcast"]),
    ("board_post", {"channel": "c", "author": "A", "body": "hi", "compact": True},
     ["--channel", "c", "--author", "A", "--body", "hi", "--compact"]),
    ("board_read", {"channel": "a & b", "since": 7, "limit": 4},
     ["--channel", "a & b", "--since", "7", "--limit", "4"]),
    ("board_read", {"channel": "c", "since": 3, "limit": 2, "envelope": True},
     ["--channel", "c", "--since", "3", "--limit", "2", "--envelope"]),
    ("board_read", {}, []),
    ("board_history", {"channel": "c & d", "before": 9, "limit": 5, "archive": True},
     ["--channel", "c & d", "--before", "9", "--limit", "5", "--archive"]),
    ("board_history", {"channel": "c", "limit": 3, "max_body": 120},
     ["--channel", "c", "--limit", "3", "--max-body", "120"]),
    ("board_history", {}, []),
    ("board_events", {"since_id": 8, "limit": 13}, ["--since-id", "8", "--limit", "13"]),
    ("claim_acquire", {"name": "a b", "owner": "A"},
     ["--name", "a b", "--owner", "A"]),
    ("claim_acquire", {"name": "a b", "owner": "A", "ttl_s": 9, "note": "working"},
     ["--name", "a b", "--owner", "A", "--ttl-s", "9", "--note", "working"]),
    ("claim_release", {"name": "a/b", "owner": "A & B"}, ["--name", "a/b", "--owner", "A & B"]),
    ("claim_list", {}, []),
    ("presence_set", {"agent": "A", "status": "working", "ttl_s": 7},
     ["--agent", "A", "--status", "working", "--ttl-s", "7"]),
    ("agent_set", {"agent": "a/b/c", "state": "waiting", "ttl_s": 30, "status": "idle"},
     ["--agent", "a/b/c", "--state", "waiting", "--ttl-s", "30", "--status", "idle"]),
    ("agent_list", {"recent_s": 60}, ["--recent-s", "60"]),
    ("cursor_get", {"agent": "a", "channel": "c"}, ["--agent", "a", "--channel", "c"]),
    ("cursor_set", {"agent": "a", "channel": "c", "last_id": 7},
     ["--agent", "a", "--channel", "c", "--last-id", "7"]),
])
def test_cli_and_mcp_send_the_same_request(cli, monkeypatch, capsys, tool, kwargs, options):
    requests = []

    def call(method, path, body=None, **options):
        requests.append((method, path, body))
        return '{"ok": true}'

    monkeypatch.setattr(cli, "_call", call)
    monkeypatch.setattr(mcp_server, "_call", call)
    monkeypatch.setattr(sys, "stdin", io.StringIO("stdin é"))
    assert cli.main([tool, *options]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True}
    result = getattr(mcp_server, tool)(**kwargs)
    if asyncio.iscoroutine(result):
        asyncio.run(result)
    assert len(requests) == 2 and requests[0] == requests[1]


def test_cli_uses_only_standard_library_and_imports_without_requests():
    code = (
        "import urllib.request\n"
        "def no_request(*args, **kwargs): raise AssertionError('request on import')\n"
        "urllib.request.urlopen = no_request\n"
        "import cli\n"
        "raise SystemExit(cli.main(['--help']))\n"
    )
    proc = subprocess.run([sys.executable, "-S", "-c", code], cwd=ROOT, timeout=10,
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert "board_post" in proc.stdout


def test_cli_wait_exit_codes_and_timeout_bound(cli, monkeypatch, capsys):
    args = ["wait", "--channel", "c", "--ref", "1", "--author", "A", "--status", "ACK", "--to", "parent"]
    monkeypatch.setattr(cli, "_call", lambda *args, **kwargs: "[]")
    assert cli.main([*args, "--timeout", "0.05"]) == 3
    assert json.loads(capsys.readouterr().out)["error"] == "timeout"

    monkeypatch.setattr(cli, "_call", lambda *args, **kwargs: '{"error": 409}')
    assert cli.main(args) == 1
    assert json.loads(capsys.readouterr().out) == {"error": 409}
    assert cli.main(["claim_list"]) == 1

    for timeout in ("0", "301", "nan"):
        with pytest.raises(SystemExit) as exc:
            cli.main([*args, "--timeout", timeout])
        assert exc.value.code == 2
    assert cli.build_parser().parse_args([*args, "--timeout", "300"]).timeout == 300


def test_malformed_token_is_not_printed(cli, monkeypatch, capsys):
    monkeypatch.setenv("MSGBOARD_TOKEN", "SECRET-TOKEN\rSECRET")
    assert cli.main(["board_read"]) == 1
    captured = capsys.readouterr()
    assert "SECRET" not in captured.out + captured.err
    assert json.loads(captured.out) == {"error": "invalid_token"}


def test_pending_reads_an_entire_channel_and_leaves_resolved_work_out(cli, monkeypatch, capsys):
    def message(id, author, to, status=None, ref=None, via=None):
        return {"id": id, "author": author, "status": status, "refs": [str(ref)] if ref else [],
                "tags": [f"to:{to}"] + ([f"via:{via}"] if via else [])}

    rows = [
        message(1, "parent", "A"),
        message(2, "parent", "A"),
        message(3, "parent", "A"),
        message(4, "parent", "A"),
        message(5, "parent", "A"),
        message(6, "parent", "A"),
        message(7, "parent", "A"),
        message(8, "B", "A", "DONE"),
        message(9, "B", "A", "DONE"),
        message(10, "parent", "B"),
        message(11, "B", "parent", "ACK", 1),
        message(12, "A", "parent", "ACK", 2),
        message(13, "A", "parent", "NACK", 3),
        message(14, "A", "parent", "ACK", 4),
        message(15, "A", "parent", "ACK", 5),
        message(16, "A", "parent", "ACK", 6),
        message(17, "A", "parent", "ACK", 7),
        message(18, "A", "parent", "BLOCKED", 5),
        message(19, "A", "parent", "NEEDS_HUMAN", 6),
        message(20, "A", "parent", "NACK", 7),
        message(21, "A", "B", "ACK", 9),
        message(22, "A", "B", "ACK", 8, "relay"),
    ]
    rows += [message(i, "B", "other") for i in range(23, 51)]
    rows.append(message(51, "A", "parent", "DONE", 4))

    requests = []

    def call(method, path, body=None, **options):
        requests.append((method, path, body))
        return json.dumps(rows[:50] if len(requests) == 1 else rows[50:])

    monkeypatch.setattr(cli, "_call", call)
    assert cli.main(["pending", "--channel", "c", "--agent", "A"]) == 0
    assert [row["id"] for row in json.loads(capsys.readouterr().out)] == [1, 2, 8]
    assert requests == [("GET", "/api/messages?since=0&limit=50&channel=c", None),
                        ("GET", "/api/messages?since=50&limit=50&channel=c", None)]


def test_pending_pages_a_long_channel_without_returning_noise(cli, monkeypatch, capsys):
    def row(number):
        return {"id": number, "author": "other", "status": None, "refs": [],
                "tags": ["to:other"], "body": "x" * 4000}

    rows = [row(number) for number in range(1, 151)]
    rows.append({"id": 151, "author": "parent", "status": None, "refs": [],
                 "tags": ["to:A"], "body": "assign"})
    requests = []

    def call(method, path, body=None, **options):
        requests.append(path)
        since = int(path.split("since=")[1].split("&")[0])
        return json.dumps(rows[since:since + 50])

    monkeypatch.setattr(cli, "_call", call)
    assert cli.main(["pending", "--channel", "c", "--agent", "A"]) == 0
    assert [item["id"] for item in json.loads(capsys.readouterr().out)] == [151]
    assert requests == [
        "/api/messages?since=0&limit=50&channel=c",
        "/api/messages?since=50&limit=50&channel=c",
        "/api/messages?since=100&limit=50&channel=c",
        "/api/messages?since=150&limit=50&channel=c",
    ]


def test_pending_keeps_a_result_until_the_ack_names_its_author(cli, monkeypatch, capsys):
    rows = [
        {"id": 17, "author": "blue", "status": "DONE", "refs": [], "tags": ["to:parent"]},
        {"id": 18, "author": "parent", "status": "ACK", "refs": ["17"], "tags": ["to:other"]},
    ]
    monkeypatch.setattr(cli, "_call", lambda *args, **kwargs: json.dumps(rows))
    args = ["pending", "--channel", "c", "--agent", "parent"]
    assert cli.main(args) == 0
    assert [row["id"] for row in json.loads(capsys.readouterr().out)] == [17]

    rows.append({"id": 19, "author": "parent", "status": "ACK", "refs": ["17"], "tags": ["to:blue"]})
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == []
