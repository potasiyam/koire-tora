"""Opt-in stop checkpoint for Claude Code, Codex, and Cursor.

Single-shot and read-only: when KOIRE_TORA_CHANNEL and KOIRE_TORA_AGENT are
both set, check that channel for open handoffs to the agent and block the
stop while any remain. Without both variables there is no board traffic.
Board rows are untrusted input here: only validated message ids and counts
reach the output, never bodies, tags, or error details. With opt-in, the
first unreadable hook input triggers one blocking follow-up without board
traffic, guarded by a one-shot marker in the user cache that clears on the
next valid fresh stop; if the marker cannot be written, it fails visibly on
stderr with exit 1 instead. Cursor entries must pass --cursor so the host
is known even when input cannot be read.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.parse
from collections.abc import Callable, Mapping
from pathlib import Path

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


def _host_label(cursor_host: bool) -> str:
    return "Cursor" if cursor_host else "Claude Code/Codex"


def _guard_path(environ: Mapping[str, str], cursor_host: bool, channel: str, agent: str) -> Path:
    base = environ.get("XDG_CACHE_HOME", "").strip()
    if base:
        root = Path(base)
    else:
        home = environ.get("HOME", "").strip() or environ.get("USERPROFILE", "").strip()
        root = Path(home or str(Path.home())) / ".cache"
    host = "cursor" if cursor_host else "claude-codex"
    scope = "\0".join(("koire-tora-stop-guard-v1", host, channel, agent))
    digest = hashlib.sha256(scope.encode("utf-8", "surrogatepass")).hexdigest()
    return root / "koire-tora" / "stop-guard" / digest


def _claim_guard(path: Path) -> bool:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        fd = os.open(
            path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
    except FileExistsError:
        return False
    os.close(fd)
    return True


def _fresh_stop(payload: Mapping, cursor_host: bool) -> bool:
    if payload.get("stop_hook_active"):
        return False
    event = payload.get("hook_event_name")
    if event == "stop" or (event is None and (cursor_host or "loop_count" in payload)):
        return (
            payload.get("status", "completed") == "completed"
            and payload.get("loop_count") == 0
        )
    return event == "Stop"


def _unreadable_reason(cursor_host: bool, channel: str, agent: str) -> str:
    return (
        f"koire-tora checkpoint ({_host_label(cursor_host)}): could not read hook "
        f"input for {_display(agent)} in channel {_display(channel)}: expected one "
        "JSON object from the host. No board request was made and the unreadable "
        "input is not shown. Check the hook command and the host version, confirm "
        "the configured Python path exists and can run hook.py, then stop again or "
        "inspect the board manually before stopping. This follow-up is sent once; "
        "repeated unreadable stops are allowed until a normal stop is read "
        "successfully."
    )


def _unreadable_fallback(cursor_host: bool, channel: str, agent: str) -> str:
    return (
        f"koire-tora checkpoint ({_host_label(cursor_host)}): could not read hook "
        f"input for {_display(agent)} in channel {_display(channel)}: expected one "
        "JSON object from the host. No board request was made and the unreadable "
        "input is not shown. The one-shot stop guard marker could not be written, "
        "so this failure does not block the stop and repeated unreadable input "
        "cannot loop a follow-up. Check the hook command and the configured Python "
        "path, then inspect the board manually before stopping.\n"
    )


def evaluate(payload: Mapping, *, channel: str, agent: str, fetch_page: FetchPage | None = None,
             timeout_s: float = TIMEOUT_S, max_pages: int = MAX_PAGES,
             now: Callable[[], float] = time.monotonic, cursor_host: bool = False) -> dict:
    """Return the hook output dict for one stop payload."""
    if not isinstance(payload, Mapping):
        return {}
    event = payload.get("hook_event_name")
    if payload.get("stop_hook_active"):
        return {}
    # agent_id alone is not a subagent-stop signal (a parent Stop may carry
    # one); the separate SubagentStop/subagentStop events are skipped below.
    if event == "stop" or (event is None and (cursor_host or "loop_count" in payload)):
        cursor = True
    elif event == "Stop":
        cursor = False
    else:
        return {}
    if cursor:
        if payload.get("status", "completed") != "completed" or payload.get("loop_count") != 0:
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


def main(*, stdin=None, stdout=None, stderr=None, environ=None, fetch_page=None, argv=None) -> int:
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    environ = os.environ if environ is None else environ
    argv = sys.argv[1:] if argv is None else argv
    cursor_host = "--cursor" in argv
    channel = environ.get("KOIRE_TORA_CHANNEL", "").strip()
    agent = environ.get("KOIRE_TORA_AGENT", "").strip()
    if not (channel and agent):
        stdout.write(json.dumps({}) + "\n")
        return 0
    guard_path = _guard_path(environ, cursor_host, channel, agent)
    try:
        payload = json.load(stdin)
    except (ValueError, OSError):
        payload = None
    if not isinstance(payload, Mapping):
        # Opted in but input is unreadable: trigger one blocking follow-up
        # without board traffic or echoing raw input. The atomic one-shot
        # marker suppresses repeats until a valid fresh stop clears it. If
        # the marker cannot be written, fall back to a visible non-blocking
        # failure (exit 1, no stdout JSON) so repeated bad input cannot loop.
        try:
            first = _claim_guard(guard_path)
        except OSError:
            stderr.write(_unreadable_fallback(cursor_host, channel, agent))
            return 1
        if not first:
            stdout.write(json.dumps({}) + "\n")
            return 0
        result = _blocked(
            cursor_host, _unreadable_reason(cursor_host, channel, agent)
        )
        stdout.write(json.dumps(result) + "\n")
        return 0
    if _fresh_stop(payload, cursor_host):
        try:
            guard_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            stderr.write(
                f"koire-tora checkpoint ({_host_label(cursor_host)}): could not "
                f"clear the one-shot stop guard for {_display(agent)} in channel "
                f"{_display(channel)}; unreadable hook input will stay suppressed "
                "until the user cache is writable.\n"
            )
    result = evaluate(
        payload, channel=channel, agent=agent, fetch_page=fetch_page,
        cursor_host=cursor_host,
    )
    stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
