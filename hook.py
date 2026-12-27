"""Opt-in stop checkpoint for Claude Code, Codex, and Cursor.

Single-shot and read-only: when KOIRE_TORA_CHANNEL and KOIRE_TORA_AGENT are
both set, check that channel for open handoffs to the agent and block the
stop while any remain. Without both variables there is no board traffic.
Board rows are untrusted input here: only validated message ids and counts
reach the output, never bodies, tags, or error details.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
from collections.abc import Callable, Mapping

from board_client import _call, handoff_index, note_handoff, open_from_index

PAGE_SIZE = 250
MAX_PAGES = 20
TIMEOUT_S = 10.0
PER_PAGE_TIMEOUT_S = 5.0
MAX_IDS_SHOWN = 10

FetchPage = Callable[[str, int, int, float], object]


class _CheckpointFailure(Exception):
    def __init__(self, label: str):
        super().__init__(label)
        self.label = label


def _display(value: str) -> str:
    text = "".join(char if char.isprintable() else "?" for char in value.strip())
    return text[:100] or "?"


def _blocked(cursor: bool, reason: str) -> dict:
    if cursor:
        return {"followup_message": reason}
    return {"decision": "block", "reason": reason}


def _error_label(error: object) -> str:
    if error == "unreachable":
        return "board unreachable"
    if error == "no_token":
        return "board token is missing"
    if error == "invalid_token":
        return "board token is invalid"
    if isinstance(error, int) and not isinstance(error, bool) and 100 <= error <= 599:
        return f"board returned HTTP {error}"
    return "board returned an error"


def _validate_row(row: object, since: int) -> dict:
    if not isinstance(row, dict):
        raise _CheckpointFailure("board returned an invalid response")
    row_id = row.get("id")
    if not isinstance(row_id, int) or isinstance(row_id, bool) or row_id <= since:
        raise _CheckpointFailure("board returned an invalid response")
    if not isinstance(row.get("author"), str):
        raise _CheckpointFailure("board returned an invalid response")
    tags = row.get("tags")
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise _CheckpointFailure("board returned an invalid response")
    refs = row.get("refs")
    if not isinstance(refs, list) or not all(
        isinstance(ref, str) or (isinstance(ref, int) and not isinstance(ref, bool))
        for ref in refs
    ):
        raise _CheckpointFailure("board returned an invalid response")
    status = row.get("status")
    if status is not None and not isinstance(status, str):
        raise _CheckpointFailure("board returned an invalid response")
    return row


def _open_ids(channel, agent, fetch_page, *, timeout_s, max_pages, now) -> list[int]:
    if timeout_s <= 0:
        raise _CheckpointFailure(f"board read exceeded the {timeout_s:g}s checkpoint time limit")
    if max_pages <= 0:
        raise _CheckpointFailure("board read exceeded the checkpoint page limit")
    deadline = now() + timeout_s
    index = handoff_index()
    since = 0
    for _ in range(max_pages):
        remaining = deadline - now()
        if remaining <= 0:
            raise _CheckpointFailure(f"board read exceeded the {timeout_s:g}s checkpoint time limit")
        try:
            page = fetch_page(channel, since, PAGE_SIZE, min(PER_PAGE_TIMEOUT_S, remaining))
        except (OSError, ValueError):
            raise _CheckpointFailure("board read failed") from None
        if now() > deadline:
            raise _CheckpointFailure(f"board read exceeded the {timeout_s:g}s checkpoint time limit")
        if isinstance(page, dict) and "error" in page:
            raise _CheckpointFailure(_error_label(page.get("error")))
        if not isinstance(page, list) or len(page) > PAGE_SIZE:
            raise _CheckpointFailure("board returned an invalid response")
        for row in page:
            validated = _validate_row(row, since)
            try:
                note_handoff(index, validated, agent)
            except (KeyError, TypeError, ValueError):
                raise _CheckpointFailure("board returned an invalid response") from None
            since = validated["id"]
        if len(page) < PAGE_SIZE:
            return [row["id"] for row in open_from_index(index)]
    raise _CheckpointFailure(
        f"board read exceeded the checkpoint limit of {max_pages} pages"
    )


def _default_fetch_page(channel: str, since: int, limit: int, timeout_s: float):
    params = {"channel": channel, "since": since, "limit": limit}
    path = "/api/messages?" + urllib.parse.urlencode(params)
    return json.loads(_call("GET", path, timeout_s=timeout_s))


def evaluate(payload: Mapping, *, channel: str, agent: str, fetch_page: FetchPage | None = None,
             timeout_s: float = TIMEOUT_S, max_pages: int = MAX_PAGES,
             now: Callable[[], float] = time.monotonic) -> dict:
    """Return the hook output dict for one stop payload."""
    if not isinstance(payload, Mapping):
        return {}
    event = payload.get("hook_event_name")
    if payload.get("agent_id") or payload.get("stop_hook_active"):
        return {}
    cursor = event == "stop" or (event is None and "loop_count" in payload)
    if cursor:
        if payload.get("status", "completed") != "completed" or payload.get("loop_count") != 0:
            return {}
    elif event != "Stop":
        return {}
    shown_channel = _display(channel)
    shown_agent = _display(agent)
    try:
        ids = _open_ids(
            channel, agent, fetch_page or _default_fetch_page,
            timeout_s=timeout_s, max_pages=max_pages, now=now,
        )
    except _CheckpointFailure as exc:
        reason = (
            f"koire-tora checkpoint could not verify open handoffs for {shown_agent} "
            f"in channel {shown_channel}: {exc.label}. Start or reconnect the local "
            "board, confirm the configured board URL and token, then stop again; "
            "if this persists, inspect the board manually before stopping."
        )
        return _blocked(cursor, reason)
    if not ids:
        return {}
    shown = ", ".join(str(row_id) for row_id in ids[:MAX_IDS_SHOWN])
    extra = f" and {len(ids) - MAX_IDS_SHOWN} more" if len(ids) > MAX_IDS_SHOWN else ""
    reason = (
        f"koire-tora checkpoint: {len(ids)} open handoff(s) for {shown_agent} "
        f"in channel {shown_channel} (message id(s): {shown}{extra}). Read the "
        "board channel and ACK, process, or complete each handoff under your own "
        "distinct identity (do not share this agent identity with a child or "
        "delegate), then stop again."
    )
    return _blocked(cursor, reason)


def main(*, stdin=None, stdout=None, environ=None, fetch_page=None) -> int:
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    environ = os.environ if environ is None else environ
    channel = environ.get("KOIRE_TORA_CHANNEL", "").strip()
    agent = environ.get("KOIRE_TORA_AGENT", "").strip()
    result = {}
    if channel and agent:
        try:
            payload = json.load(stdin)
        except (ValueError, OSError):
            payload = None
        result = evaluate(payload, channel=channel, agent=agent, fetch_page=fetch_page)
    stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
