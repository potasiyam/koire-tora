from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys

import pytest

from test_coordination import ROOT, routes
import hook

AGENT = "worker"
CHANNEL = "hooks-live"
MARKER = "RAW-BOARD-SECRET-MARKER"
CLAUDE_STOP = {"hook_event_name": "Stop", "stop_hook_active": False, "session_id": "s1"}
# Actual Codex Stop payload shape (docs: common fields + turn_id,
# permission_mode, stop_hook_active, last_assistant_message).
CODEX_STOP = {
    "session_id": "thr_123",
    "transcript_path": "/tmp/codex-rollout.jsonl",
    "cwd": "/tmp/project",
    "hook_event_name": "Stop",
    "model": "gpt-test",
    "turn_id": "turn_123",
    "permission_mode": "default",
    "stop_hook_active": False,
    "last_assistant_message": "done",
}
OPTED_IN = {"KOIRE_TORA_CHANNEL": CHANNEL, "KOIRE_TORA_AGENT": AGENT}


def row(row_id, *, author="parent", status=None, tags=(), refs=(), body="x"):
    return {
        "id": row_id, "author": author, "status": status,
        "tags": list(tags), "refs": list(refs), "body": body,
    }


def assignment(row_id=1, *, body="do the task"):
    return row(row_id, tags=[f"to:{AGENT}", "task:demo"], body=body)


def reply(row_id, ref, status):
    return row(row_id, author=AGENT, status=status,
              tags=["to:parent", "task:demo"], refs=[str(ref)])


def fetch_queue(pages):
    calls = []
    remaining = list(pages)

    def fetch(channel, since, limit, timeout_s):
        calls.append((channel, since, limit, timeout_s))
        assert remaining, "hook read past the supplied pages"
        return remaining.pop(0)

    return fetch, calls


def forbidden_fetch(*args):
    raise AssertionError("hook made board traffic")


def cache_env(tmp_path, **extra):
    env = dict(OPTED_IN, XDG_CACHE_HOME=str(tmp_path))
    env.update(extra)
    return env


def invoke_main(raw, environ, *, argv=(), fetch_page=forbidden_fetch):
    out, err = io.StringIO(), io.StringIO()
    code = hook.main(
        stdin=io.StringIO(raw) if isinstance(raw, str) else raw,
        stdout=out, stderr=err, environ=environ,
        fetch_page=fetch_page, argv=list(argv),
    )
    text = out.getvalue()
    return code, (json.loads(text) if text else None), err.getvalue()


def evaluate(payload, fetch, **kwargs):
    return hook.evaluate(payload, channel=CHANNEL, agent=AGENT, fetch_page=fetch, **kwargs)



@pytest.mark.parametrize("env", [
    {},
    {"KOIRE_TORA_CHANNEL": CHANNEL},
    {"KOIRE_TORA_AGENT": AGENT},
    {"KOIRE_TORA_CHANNEL": "  ", "KOIRE_TORA_AGENT": AGENT},
    {"KOIRE_TORA_CHANNEL": CHANNEL, "KOIRE_TORA_AGENT": ""},
])
def test_no_opt_in_means_no_traffic_and_stop_allowed(env):
    out, err = io.StringIO(), io.StringIO()
    code = hook.main(
        stdin=io.StringIO(json.dumps(CLAUDE_STOP)), stdout=out, stderr=err,
        environ=env, fetch_page=forbidden_fetch,
    )
    assert code == 0
    assert err.getvalue() == ""
    assert json.loads(out.getvalue()) == {}


def test_malformed_input_without_opt_in_stays_quiet():
    out, err = io.StringIO(), io.StringIO()
    code = hook.main(
        stdin=io.StringIO(f"not json {MARKER}"), stdout=out, stderr=err,
        environ={}, fetch_page=forbidden_fetch,
    )
    assert code == 0
    assert err.getvalue() == ""
    assert json.loads(out.getvalue()) == {}


def test_pending_assignment_blocks_claude_stop_without_leaking_board_text():
    fetch, calls = fetch_queue([[assignment(body=MARKER)]])
    result = evaluate(CLAUDE_STOP, fetch)
    assert result["decision"] == "block"
    reason = result["reason"]
    assert "1 open handoff(s)" in reason
    assert "message id(s): 1" in reason
    assert CHANNEL in reason and AGENT in reason
    assert MARKER not in json.dumps(result)
    assert calls == [(CHANNEL, 0, hook.PAGE_SIZE, calls[0][3])]


def test_ack_alone_stays_open_until_terminal_reply():
    fetch, _ = fetch_queue([[assignment(), reply(2, 1, "ACK")]])
    assert evaluate(CLAUDE_STOP, fetch)["decision"] == "block"


def test_ack_plus_done_closes_the_handoff():
    rows = [assignment(), reply(2, 1, "ACK"), reply(3, 1, "DONE")]
    fetch, _ = fetch_queue([rows])
    assert evaluate(CLAUDE_STOP, fetch) == {}


def test_stop_hook_active_allows_without_reading_the_board():
    payload = dict(CLAUDE_STOP, stop_hook_active=True)
    assert evaluate(payload, forbidden_fetch) == {}


def test_parent_stop_with_agent_id_is_not_skipped():
    fetch, _ = fetch_queue([[assignment(body=MARKER)]])
    payload = dict(CLAUDE_STOP, agent_id="blue", agent_type="general-purpose")
    result = evaluate(payload, fetch)
    assert result["decision"] == "block"
    assert MARKER not in json.dumps(result)


def test_codex_stop_payload_with_turn_id_blocks_pending_handoff():
    fetch, _ = fetch_queue([[assignment(body=MARKER)]])
    result = evaluate(CODEX_STOP, fetch)
    assert result["decision"] == "block"
    assert "1 open handoff(s)" in result["reason"]
    assert "message id(s): 1" in result["reason"]
    assert MARKER not in json.dumps(result)
    # Continuation guard: a continued Codex turn may stop without a read.
    assert evaluate(dict(CODEX_STOP, stop_hook_active=True), forbidden_fetch) == {}


def test_codex_subagent_stop_payload_is_skipped():
    payload = dict(
        CODEX_STOP, hook_event_name="SubagentStop", agent_id="blue",
        agent_type="worker", agent_transcript_path=None,
        last_assistant_message="subagent done",
    )
    assert evaluate(payload, forbidden_fetch) == {}


def test_cursor_stop_uses_followup_message_and_loop_count_guard():
    fetch, _ = fetch_queue([[assignment(body=MARKER)]])
    pending = {"hook_event_name": "stop", "loop_count": 0, "conversation_id": "c1"}
    result = evaluate(pending, fetch)
    assert set(result) == {"followup_message"}
    assert MARKER not in json.dumps(result)

    guarded = {"hook_event_name": "stop", "loop_count": 1, "conversation_id": "c1"}
    assert evaluate(guarded, forbidden_fetch) == {}


def test_non_stop_event_is_allowed_without_traffic():
    payload = {"hook_event_name": "PreToolUse", "loop_count": 0}
    assert evaluate(payload, forbidden_fetch) == {}


@pytest.mark.parametrize("raw", [
    f"not json {MARKER}", "", "[1, 2]", f'["{MARKER}"]', f'"{MARKER}"', "123", "null",
])
def test_malformed_hook_input_blocks_once_without_traffic_or_leak(raw, tmp_path):
    code, result, err = invoke_main(raw, cache_env(tmp_path))
    assert code == 0
    assert err == ""
    assert result["decision"] == "block"
    reason = result["reason"]
    assert "could not read hook input" in reason
    assert "Claude Code/Codex" in reason
    assert "inspect the board manually" in reason
    assert "followup_message" not in json.dumps(result)
    assert MARKER not in json.dumps(result)


def test_unreadable_hook_input_blocks_once_without_traffic_or_leak(tmp_path):
    class BrokenStdin:
        def read(self, *args):
            raise OSError(MARKER)

    code, result, err = invoke_main(BrokenStdin(), cache_env(tmp_path))
    assert code == 0
    assert err == ""
    assert result["decision"] == "block"
    assert "could not read hook input" in result["reason"]
    assert MARKER not in json.dumps(result) + err


@pytest.mark.parametrize("argv,host", [(["--cursor"], "Cursor"), ([], "Claude Code/Codex")])
def test_broken_input_blocks_once_then_repeats_are_suppressed(argv, host, tmp_path):
    env = cache_env(tmp_path)
    first_code, first, first_err = invoke_main(MARKER, env, argv=argv)
    assert first_code == 0 and first_err == ""
    if argv:
        assert set(first) == {"followup_message"}
        assert host in first["followup_message"]
    else:
        assert first["decision"] == "block"
        assert host in first["reason"]
    assert MARKER not in json.dumps(first)
    for _ in range(2):
        code, result, err = invoke_main(MARKER, env, argv=argv)
        assert code == 0 and err == ""
        assert result == {}
    assert MARKER not in json.dumps(result)


def test_guarded_continuation_does_not_rearm_the_malformed_guard(tmp_path):
    env = cache_env(tmp_path)
    assert invoke_main(MARKER, env)[1]["decision"] == "block"
    code, result, err = invoke_main(json.dumps(dict(CLAUDE_STOP, stop_hook_active=True)), env)
    assert code == 0 and err == "" and result == {}
    assert invoke_main(MARKER, env)[1] == {}

    cursor_env = cache_env(tmp_path / "cursor")
    assert set(invoke_main(MARKER, cursor_env, argv=["--cursor"])[1]) == {"followup_message"}
    guarded = {"hook_event_name": "stop", "loop_count": 1, "conversation_id": "c1"}
    assert invoke_main(json.dumps(guarded), cursor_env, argv=["--cursor"])[1] == {}
    assert invoke_main(MARKER, cursor_env, argv=["--cursor"])[1] == {}
    aborted_env = cache_env(tmp_path / "aborted")
    assert set(invoke_main(MARKER, aborted_env, argv=["--cursor"])[1]) == {"followup_message"}
    aborted = {"hook_event_name": "stop", "status": "aborted", "loop_count": 0}
    assert invoke_main(json.dumps(aborted), aborted_env, argv=["--cursor"]) == (0, {}, "")
    assert invoke_main(MARKER, aborted_env, argv=["--cursor"])[1] == {}


def test_valid_fresh_stop_rearms_the_malformed_guard(tmp_path):
    env = cache_env(tmp_path)
    assert invoke_main(MARKER, env)[1]["decision"] == "block"
    assert invoke_main(MARKER, env)[1] == {}
    fetch, _ = fetch_queue([[]])
    code, result, err = invoke_main(json.dumps(CLAUDE_STOP), env, fetch_page=fetch)
    assert code == 0 and err == "" and result == {}
    assert invoke_main(MARKER, env)[1]["decision"] == "block"
    assert invoke_main(MARKER, env)[1] == {}

    cursor_env = cache_env(tmp_path / "cursor")
    assert set(invoke_main(MARKER, cursor_env, argv=["--cursor"])[1]) == {"followup_message"}
    fetch, _ = fetch_queue([[]])
    assert invoke_main(json.dumps({"hook_event_name": "stop", "loop_count": 0}),
                       cursor_env, argv=["--cursor"], fetch_page=fetch)[1] == {}
    assert set(invoke_main(MARKER, cursor_env, argv=["--cursor"])[1]) == {"followup_message"}


def test_guard_marker_is_scoped_by_host_channel_and_agent(tmp_path):
    env = cache_env(tmp_path)
    assert invoke_main(MARKER, env)[1]["decision"] == "block"
    assert invoke_main(MARKER, env, argv=["--cursor"])[1] != {}
    other_agent = cache_env(tmp_path, KOIRE_TORA_AGENT="other")
    assert invoke_main(MARKER, other_agent)[1]["decision"] == "block"
    other_channel = cache_env(tmp_path, KOIRE_TORA_CHANNEL="other")
    assert invoke_main(MARKER, other_channel)[1]["decision"] == "block"
    guarded = invoke_main(json.dumps(CLAUDE_STOP), env, fetch_page=fetch_queue([[]])[0])
    assert guarded[1] == {}
    assert invoke_main(MARKER, other_agent)[1] == {}


def test_missing_opt_in_never_creates_guard_state(tmp_path):
    for argv in ((), ("--cursor",)):
        code, result, err = invoke_main(MARKER, {"XDG_CACHE_HOME": str(tmp_path)}, argv=argv)
        assert code == 0 and result == {} and err == ""
    assert list(tmp_path.iterdir()) == []
    code, result, err = invoke_main(
        MARKER, {"XDG_CACHE_HOME": str(tmp_path), "KOIRE_TORA_CHANNEL": CHANNEL},
        argv=("--cursor",),
    )
    assert code == 0 and result == {} and err == ""
    assert list(tmp_path.iterdir()) == []


def test_hostile_scope_stays_inside_the_cache_with_no_leak(tmp_path):
    hostile_agent = "../../../escape\n\x1b[31mAGENT-SECRET"
    hostile_channel = "../../evil\n\x1b[31mCHANNEL"
    env = cache_env(tmp_path, KOIRE_TORA_AGENT=hostile_agent,
                    KOIRE_TORA_CHANNEL=hostile_channel)
    raw = f"broken {MARKER}"
    code, result, err = invoke_main(raw, env)
    assert code == 0 and err == ""
    assert result["decision"] == "block"
    text = json.dumps(result)
    assert MARKER not in text and "\x1b" not in text
    assert "inspect the board manually" in result["reason"]
    scoped = sorted(tmp_path.rglob("*"))
    guard_files = [p for p in scoped if p.is_file()]
    assert len(guard_files) == 1
    assert guard_files[0].parent == tmp_path / "koire-tora" / "stop-guard"
    assert len(guard_files[0].name) == 64
    assert all(ch in "0123456789abcdef" for ch in guard_files[0].name)
    assert not any(name in p.name for p in scoped for name in ("escape", "evil", "AGENT-SECRET", "CHANNEL"))


@pytest.mark.parametrize("argv", [["--cursor"], []])
def test_marker_io_failure_falls_back_to_visible_nonblocking_diagnostic(argv, tmp_path):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x")
    env = cache_env(tmp_path, XDG_CACHE_HOME=str(blocker))
    for _ in range(2):
        code, result, err = invoke_main(MARKER, env, argv=argv)
        assert code == 1
        assert result is None
        assert "could not read hook input" in err
        assert "marker could not be written" in err
        assert "followup_message" not in err
        assert "Cursor" in err if argv else "Claude Code/Codex" in err
        assert MARKER not in err


def test_cli_broken_input_guard_recovers_across_processes(routes, tmp_path):
    env = dict(
        os.environ, KOIRE_TORA_URL=routes.url(AGENT),
        KOIRE_TORA_TOKEN=routes.token,
        KOIRE_TORA_AGENT=AGENT, KOIRE_TORA_CHANNEL=CHANNEL,
        XDG_CACHE_HOME=str(tmp_path),
    )

    def run(raw, *args):
        result = subprocess.run(
            [sys.executable, "-S", str(ROOT / "hook.py"), *args],
            input=raw, capture_output=True, text=True,
            cwd=ROOT, env=env, timeout=15, check=False,
        )
        assert result.stderr == ""
        assert result.returncode == 0
        return json.loads(result.stdout)

    assert run(f"broken {MARKER}", "--cursor")["followup_message"]
    assert run(f"broken {MARKER}", "--cursor") == {}
    assert run(json.dumps({"hook_event_name": "stop", "loop_count": 0}), "--cursor") == {}
    assert run(f"broken {MARKER}", "--cursor")["followup_message"]
    assert run(json.dumps({"hook_event_name": "stop", "loop_count": 1}), "--cursor") == {}
    assert run(f"broken {MARKER}", "--cursor") == {}

    assert run("not json")["decision"] == "block"
    assert run("not json") == {}
    assert run(json.dumps(CLAUDE_STOP)) == {}
    assert run("not json")["decision"] == "block"


def test_cli_cursor_flag_on_broken_input(routes, tmp_path):
    env = dict(
        os.environ, KOIRE_TORA_URL=routes.url(AGENT),
        KOIRE_TORA_TOKEN=routes.token,
        KOIRE_TORA_AGENT=AGENT, KOIRE_TORA_CHANNEL=CHANNEL,
        XDG_CACHE_HOME=str(tmp_path),
    )
    result = subprocess.run(
        [sys.executable, "-S", str(ROOT / "hook.py"), "--cursor"],
        input=f"broken {MARKER}", capture_output=True, text=True,
        cwd=ROOT, env=env, timeout=15, check=False,
    )
    assert result.returncode == 0
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert set(payload) == {"followup_message"}
    assert "Cursor" in payload["followup_message"]
    assert "could not read hook input" in payload["followup_message"]
    assert MARKER not in result.stdout


def test_many_open_ids_are_truncated_in_the_reason():
    rows = [assignment(i) for i in range(1, 13)]
    fetch, _ = fetch_queue([rows])
    reason = evaluate(CLAUDE_STOP, fetch)["reason"]
    assert "12 open handoff(s)" in reason
    assert "and 2 more" in reason
    assert "12)" not in reason



def test_board_error_blocks_once_with_actionable_feedback_and_no_detail():
    fetch, _ = fetch_queue([{"error": "unreachable", "detail": MARKER}])
    result = evaluate(CLAUDE_STOP, fetch)
    assert result["decision"] == "block"
    assert "board unreachable" in result["reason"]
    assert "inspect the board manually" in result["reason"]
    assert MARKER not in json.dumps(result)


def test_board_http_error_is_reported_by_status_code_only():
    fetch, _ = fetch_queue([{"error": 503, "detail": MARKER}])
    result = evaluate(CLAUDE_STOP, fetch)
    assert "board returned HTTP 503" in result["reason"]
    assert MARKER not in json.dumps(result)


@pytest.mark.parametrize("page", [
    {"id": "1", "author": "parent", "status": None, "tags": [f"to:{AGENT}"], "refs": []},
    [{"id": 1, "author": "parent", "status": None, "tags": f"to:{AGENT}", "refs": []}],
    [{"id": 1}],
    "not-a-list",
    [assignment(0)],
])
def test_malformed_board_pages_block_with_invalid_response(page):
    fetch, _ = fetch_queue([page])
    result = evaluate(CLAUDE_STOP, fetch)
    assert result["decision"] == "block"
    assert "invalid response" in result["reason"]


def test_pagination_follows_full_pages_until_a_short_page():
    page1 = [row(i, author="other") for i in range(1, hook.PAGE_SIZE + 1)]
    fetch, calls = fetch_queue([page1, [assignment(hook.PAGE_SIZE + 1)]])
    result = evaluate(CLAUDE_STOP, fetch)
    assert result["decision"] == "block"
    assert f"message id(s): {hook.PAGE_SIZE + 1}" in result["reason"]
    assert [call[1] for call in calls] == [0, hook.PAGE_SIZE]


def test_page_bound_blocks_after_max_pages():
    def full_page(channel, since, limit, timeout_s):
        calls.append(since)
        return [row(since + i + 1, author="other") for i in range(limit)]

    calls = []
    result = evaluate(CLAUDE_STOP, full_page, max_pages=2)
    assert calls == [0, hook.PAGE_SIZE]
    assert "exceeded the checkpoint limit of 2 pages" in result["reason"]


def test_time_bound_blocks_before_any_read_when_the_budget_is_spent():
    result = evaluate(CLAUDE_STOP, forbidden_fetch, timeout_s=0)
    assert result["decision"] == "block"
    assert "time limit" in result["reason"]


def test_time_bound_blocks_when_a_read_overruns_the_deadline():
    clock = [100.0]

    def slow_fetch(channel, since, limit, timeout_s):
        clock[0] += 60
        return []

    result = evaluate(CLAUDE_STOP, slow_fetch, timeout_s=10, now=lambda: clock[0])
    assert result["decision"] == "block"
    assert "time limit" in result["reason"]


def test_cursor_board_error_uses_followup_message():
    fetch, _ = fetch_queue([{"error": "no_token", "detail": MARKER}])
    result = evaluate({"hook_event_name": "stop", "loop_count": 0}, fetch)
    assert set(result) == {"followup_message"}
    assert "token is missing" in result["followup_message"]
    assert MARKER not in json.dumps(result)


@pytest.mark.parametrize("payload", [
    {"hook_event_name": "SubagentStop", "agent_id": "blue"},
    {"hook_event_name": "subagentStop", "status": "completed", "loop_count": 0},
    {"hook_event_name": "Interrupt"},
    {"hook_event_name": "StopFailure"},
    {"status": "aborted", "loop_count": 0},
    {"status": "error", "loop_count": 0},
    {},
])
def test_ignore_child_cancelled_and_unknown_events(payload):
    assert evaluate(payload, forbidden_fetch) == {}


def test_explicit_cursor_host_uses_followup_without_event_name():
    fetch, _ = fetch_queue([[assignment()]])
    result = evaluate({"status": "completed", "loop_count": 0}, fetch, cursor_host=True)
    assert set(result) == {"followup_message"}
    # An explicit event name still wins: a real subagent stop is skipped
    # even when the Cursor command option is present.
    payload = {"hook_event_name": "subagentStop", "status": "completed", "loop_count": 0}
    assert evaluate(payload, forbidden_fetch, cursor_host=True) == {}


def test_cursor_completion_without_event_name():
    fetch, _ = fetch_queue([[assignment()]])
    result = evaluate({"status": "completed", "loop_count": 0}, fetch)
    assert set(result) == {"followup_message"}


def test_result_needs_own_receipt():
    done = row(1, status="DONE", tags=[f"to:{AGENT}"])
    fetch, _ = fetch_queue([[done], [done, reply(2, 1, "ACK")]])
    assert evaluate(CLAUDE_STOP, fetch)["decision"] == "block"
    assert evaluate(CLAUDE_STOP, fetch) == {}


def run_hook(routes, payload, *, opted_in=True, url=None):
    env = dict(os.environ, KOIRE_TORA_URL=url or routes.url(AGENT),
               KOIRE_TORA_TOKEN=routes.token,
               KOIRE_TORA_AGENT=AGENT if opted_in else "",
               KOIRE_TORA_CHANNEL=CHANNEL if opted_in else "")
    result = subprocess.run(
        [sys.executable, "-S", str(ROOT / "hook.py")], input=json.dumps(payload),
        capture_output=True, text=True, cwd=ROOT, env=env, timeout=15, check=True,
    )
    assert result.stderr == ""
    return json.loads(result.stdout)


def test_live_pending_then_completed_flows(routes):
    def post(**payload):
        return routes.request("/api/messages", payload)

    assigned = post(
        channel=CHANNEL, author="parent", body=f"please {MARKER}",
        tags=[f"to:{AGENT}", "task:demo"],
    )

    # No opt-in: no checkpoint at all, even with a pending handoff.
    assert run_hook(routes, CLAUDE_STOP, opted_in=False) == {}

    blocked = run_hook(routes, CLAUDE_STOP)
    assert blocked["decision"] == "block"
    assert f"message id(s): {assigned['id']}" in blocked["reason"]
    assert MARKER not in json.dumps(blocked)

    cursor = run_hook(routes, {"hook_event_name": "stop", "loop_count": 0})
    assert set(cursor) == {"followup_message"}
    assert MARKER not in json.dumps(cursor)

    # Loop guards allow the retry stop even while still pending.
    assert run_hook(routes, dict(CLAUDE_STOP, stop_hook_active=True)) == {}
    assert run_hook(routes, {"hook_event_name": "stop", "loop_count": 1}) == {}

    # ACK alone is still pending; DONE closes it. The hook never posts.
    post(
        channel=CHANNEL, author=AGENT, body="accepted",
        tags=["to:parent", "task:demo"], refs=[str(assigned["id"])], status="ACK",
    )
    assert run_hook(routes, CLAUDE_STOP)["decision"] == "block"
    post(
        channel=CHANNEL, author=AGENT, body="finished",
        tags=["to:parent", "task:demo"], refs=[str(assigned["id"])], status="DONE",
    )
    assert run_hook(routes, CLAUDE_STOP) == {}
    assert run_hook(routes, {"hook_event_name": "stop", "loop_count": 0}) == {}

    rows = routes.request(f"/api/messages?channel={CHANNEL}&limit=100")
    assert [message["id"] for message in rows] == [assigned["id"], assigned["id"] + 1, assigned["id"] + 2]


def test_live_unreachable_board_blocks_with_actionable_feedback(routes):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        dead_url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        blocked = run_hook(routes, CLAUDE_STOP, url=dead_url)
    assert blocked["decision"] == "block"
    assert "board unreachable" in blocked["reason"]
