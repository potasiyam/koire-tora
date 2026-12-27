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
    out = io.StringIO()
    code = hook.main(
        stdin=io.StringIO(json.dumps(CLAUDE_STOP)), stdout=out,
        environ=env, fetch_page=forbidden_fetch,
    )
    assert code == 0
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


@pytest.mark.parametrize("raw", ["not json", "[1, 2]", '"text"', ""])
def test_malformed_hook_input_fails_open_without_traffic(raw):
    out = io.StringIO()
    code = hook.main(
        stdin=io.StringIO(raw), stdout=out,
        environ={"KOIRE_TORA_CHANNEL": CHANNEL, "KOIRE_TORA_AGENT": AGENT},
        fetch_page=forbidden_fetch,
    )
    assert code == 0
    assert json.loads(out.getvalue()) == {}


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
    {"hook_event_name": "Stop", "agent_id": "blue"},
    {"status": "aborted", "loop_count": 0},
    {"status": "error", "loop_count": 0},
    {},
])
def test_ignore_child_cancelled_and_unknown_events(payload):
    assert evaluate(payload, forbidden_fetch) == {}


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
