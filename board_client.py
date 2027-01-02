"""Standard-library transport and coordination helpers for the local board."""
from __future__ import annotations

import asyncio
import http.client
import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Collection
from pathlib import Path

BASE_URL = (os.environ.get("KOIRE_TORA_URL") or os.environ.get("MSGBOARD_URL")
            or "http://127.0.0.1:8765").rstrip("/")

# Fixed reply vocabulary shared by the CLI and the MCP tools. The board's
# storage constraint keeps its own copy in db.STATUS_VALUES; a test pins the
# two together so they cannot drift.
REPLY_STATUSES = ("ACK", "NACK", "DONE", "BLOCKED", "NEEDS_HUMAN")
# Server-side cap on GET /api/messages?wait= (#16). Clients may ask for more;
# the server holds the request for at most this long.
LONGPOLL_CAP_S = 25
# The wait spec (openspec add-mcp-wait) gives each read at least 1 s to answer,
# so a reply wait may end about a second after its deadline - not later.
REPLY_WAIT_ALLOWANCE_S = 1.0


def http_timeout(wait_s: float, budget_s: float | None = None) -> float:
    """HTTP timeout for one long-poll request: outlast the wait, bounded.

    A short wait must not leave the socket open for a fixed 15 s when the
    server stalls, and a 25 s wait needs more than 30 s only if the cap moves.
    ``budget_s`` is what is left of a reply wait's deadline: the timeout is
    then bounded by that budget plus REPLY_WAIT_ALLOWANCE_S, so one stalled
    read cannot run the wait on for seconds past its deadline. The final read
    of a wait runs with no budget left and gets exactly the allowance. A
    standalone read passes no ``budget_s`` and keeps the plain 5 s floor.
    """
    timeout = min(30.0, max(5.0, wait_s + 5.0))
    if budget_s is not None:
        timeout = min(timeout, max(0.0, budget_s) + REPLY_WAIT_ALLOWANCE_S)
    return timeout

_TOKEN_FILE = Path(__file__).resolve().parent / "data" / "token.txt"


def _token() -> str:
    raw = os.environ.get("KOIRE_TORA_TOKEN") or os.environ.get("MSGBOARD_TOKEN")
    token = raw.strip() if raw else _TOKEN_FILE.read_text(encoding="utf-8").strip()
    if any(ord(char) < 32 or ord(char) == 127 for char in token):
        raise ValueError("invalid token")
    return token


def _call(method: str, path: str, body: dict | None = None, *,
          timeout_s: float = 15, authenticated: bool = True) -> str:
    headers = {"Content-Type": "application/json"}
    if authenticated:
        try:
            headers["Authorization"] = "Bearer " + _token()
        except FileNotFoundError:
            return json.dumps({"error": "no_token", "detail": "board token file is missing"})
        except ValueError:
            return json.dumps({"error": "invalid_token"})
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE_URL + path,
        data=data,
        method=method,
        headers=headers,
    )
    try:
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read()
                return json.dumps(json.loads(raw), ensure_ascii=False) if raw else "null"
        except urllib.error.HTTPError as exc:
            with exc:
                detail = exc.read().decode("utf-8", "replace")
            return json.dumps({"error": exc.code, "detail": detail})
    except json.JSONDecodeError:
        raise
    except ValueError:
        return json.dumps({"error": "invalid_token"})
    except (OSError, http.client.HTTPException) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        return json.dumps({"error": "unreachable", "detail": str(reason)})


async def poll_messages(read, channel: str, since: int, timeout_s: float, *,
                        blocking: bool = False):
    """Poll an async read until the deadline, yielding messages as they arrive.

    ``blocking`` means the read callable long-polls on the server: an empty
    page already cost up to the wait, so the exponential backoff is skipped.
    An instant empty page still gets a one-second pause, so a server that
    ignores ``wait`` cannot turn this into a busy loop.
    """
    deadline = time.monotonic() + timeout_s
    delay = 1
    limit = 50
    final = False
    while not final:
        remaining = deadline - time.monotonic()
        final = remaining <= 0
        started = time.monotonic()
        # Hand the reader the actual remaining budget, never raised to a
        # second: it derives the server hold from it, so the final read is
        # immediate instead of asking for another one-second hold.
        page = await read(channel, since, limit, max(0.0, remaining))
        if isinstance(page, dict) and "error" in page:
            yield page
            return
        for message in page:
            yield message
            since = message["id"]
        # Checked after the page: a long poll can return a message a moment
        # past the deadline, and dropping it would lose a reply that arrived.
        if time.monotonic() >= deadline:
            break
        if len(page) == limit:
            continue
        if blocking:
            if time.monotonic() - started < 1:
                await asyncio.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
            continue
        await asyncio.sleep(max(0, min(delay, deadline - time.monotonic())))
        delay = min(delay * 2, 8)


async def wait_claim(acquire, list_claims, name: str, owner: str, wait_s: float,
                     sleep=asyncio.sleep):
    """Poll the claim list until ``name`` is free, then acquire it.

    ``acquire`` and ``list_claims`` are blocking callables returning decoded
    JSON. While another owner holds a live claim no acquire request is sent,
    so the polling writes no conflict history; the final attempt at the
    deadline is the only refused acquire and returns the standard 409.
    A lost race (another waiter acquires first) is a real conflict: it is
    recorded and the wait continues until its deadline.
    """
    deadline = time.monotonic() + wait_s
    delay = 1.0
    while True:
        claims = await asyncio.to_thread(list_claims)
        if isinstance(claims, dict) and "error" in claims:
            return claims
        holder = next((c for c in claims if c.get("name") == name and c.get("live")), None)
        if holder is None or holder.get("owner") == owner:
            result = await asyncio.to_thread(acquire)
            if not (isinstance(result, dict) and result.get("error") == 409):
                return result
            if time.monotonic() >= deadline:
                return result
        elif time.monotonic() >= deadline:
            return await asyncio.to_thread(acquire)
        await sleep(max(0.0, min(delay, deadline - time.monotonic())))
        delay = 2.0


def _is_direct_reply(message, ref, author, statuses, recipient, observe):
    tags = message.get("tags", [])
    if (message.get("author") != author or message.get("status") not in statuses
            or ref not in message.get("refs", []) or "via:relay" in tags):
        return False
    return observe or f"to:{recipient}" in tags


async def wait_reply(read, channel: str, ref: str, author: str, statuses: Collection[str],
                     since: int, timeout_s: float, *, recipient: str | None = None,
                     observe: bool = False, blocking: bool = False) -> dict | None:
    """Poll an async, decoded read(channel, since, limit, timeout_s); None means timeout.

    A direct wait matches ``to:<recipient>`` and ignores relays. ``observe`` watches a
    peer reply addressed to someone else, and still ignores relays. ``blocking``
    says the read callable long-polls on the server.
    """
    async for message in poll_messages(read, channel, since, timeout_s, blocking=blocking):
        if "error" in message or _is_direct_reply(message, ref, author, statuses, recipient, observe):
            return message
    return None


async def wait_channel(read, channel: str, since: int, timeout_s: float, *,
                       to: str | None = None, blocking: bool = False) -> dict:
    """Poll an async, decoded read(channel, since, limit, timeout_s) for any message.

    Returns ``{"message": row, "cursor": row["id"]}`` on the first message in
    ``channel`` after ``since``; ``cursor`` is the resume position for the next
    call. ``to`` keeps only messages carrying the exact ``to:<to>`` tag. On
    timeout returns ``{"error": "timeout", "cursor": <last scanned id>}``, and a
    board error is returned unchanged. ``blocking`` says the read callable
    long-polls on the server.
    """
    last = since
    async for message in poll_messages(read, channel, since, timeout_s, blocking=blocking):
        if "error" in message:
            return message
        last = message["id"]
        if to is None or f"to:{to}" in message.get("tags", []):
            return {"message": message, "cursor": last}
    return {"error": "timeout", "cursor": last}


_TERMINAL = {"DONE", "BLOCKED", "NEEDS_HUMAN", "NACK"}


def handoff_index():
    return {"replies": {}, "open": {}}


def _is_open(row, replies):
    statuses = replies.get(str(row["id"]), set())
    if row["status"] is None and "NACK" not in statuses:
        return "ACK" not in statuses or not (statuses & _TERMINAL)
    return row["status"] == "DONE" and "ACK" not in statuses


def note_handoff(index, row, agent):
    """Rows must arrive in ID order; keep reply statuses only for open handoffs."""
    if row["author"] == agent and row["status"] and "via:relay" not in row["tags"]:
        for ref in row["refs"]:
            if ref not in index["open"]:
                continue
            handoff = index["open"][ref]
            if row["status"] in ("ACK", "NACK") and f"to:{handoff['author']}" not in row["tags"]:
                continue
            index["replies"].setdefault(ref, set()).add(row["status"])
            if not _is_open(handoff, index["replies"]):
                del index["open"][ref]
                del index["replies"][ref]
    if f"to:{agent}" in row["tags"] and "kind:probe" not in row["tags"]:
        key = str(row["id"])
        if _is_open(row, index["replies"]):
            index["open"][key] = row
        else:
            index["open"].pop(key, None)


def open_from_index(index) -> list[dict]:
    return [index["open"][key] for key in sorted(index["open"], key=int)]


def open_handoffs(messages: list[dict], agent: str) -> list[dict]:
    index = handoff_index()
    for row in messages:
        note_handoff(index, row, agent)
    return open_from_index(index)
