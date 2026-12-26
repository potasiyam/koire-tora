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

BASE_URL = os.environ.get("MSGBOARD_URL", "http://127.0.0.1:8765").rstrip("/")
_TOKEN_FILE = Path(__file__).resolve().parent / "data" / "token.txt"


def _token() -> str:
    raw = os.environ.get("MSGBOARD_TOKEN")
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


async def poll_messages(read, channel: str, since: int, timeout_s: float):
    deadline = time.monotonic() + timeout_s
    delay = 1
    limit = 50
    while (remaining := deadline - time.monotonic()) > 0:
        page = await read(channel, since, limit, remaining)
        if isinstance(page, dict) and "error" in page:
            yield page
            return
        if time.monotonic() >= deadline:
            break
        for message in page:
            yield message
            since = message["id"]
        if len(page) == limit:
            continue
        await asyncio.sleep(max(0, min(delay, deadline - time.monotonic())))
        delay = min(delay * 2, 8)


async def wait_reply(read, channel: str, ref: str, author: str, statuses: Collection[str],
                     since: int, timeout_s: float) -> dict | None:
    """Poll an async, decoded read(channel, since, limit, timeout_s); None means timeout."""
    async for message in poll_messages(read, channel, since, timeout_s):
        if "error" in message or (message["author"] == author and message["status"] in statuses
                                  and ref in message["refs"]):
            return message
    return None


def open_handoffs(messages: list[dict], agent: str) -> list[dict]:
    replies: dict[str, set[str]] = {}
    for row in messages:
        if row["author"] == agent and row["status"] and "via:relay" not in row["tags"]:
            for ref in row["refs"]:
                replies.setdefault(ref, set()).add(row["status"])

    pending = []
    terminal = {"DONE", "BLOCKED", "NEEDS_HUMAN", "NACK"}
    for row in messages:
        if f"to:{agent}" not in row["tags"] or "kind:probe" in row["tags"]:
            continue
        statuses = replies.get(str(row["id"]), set())
        if row["status"] is None and "NACK" not in statuses:
            if "ACK" not in statuses or not (statuses & terminal):
                pending.append(row)
        elif row["status"] == "DONE" and "ACK" not in statuses:
            pending.append(row)
    return pending
