"""koire-tora MCP server (stdio) - thin wrappers over the local REST API.

Env:
  KOIRE_TORA_URL    base URL   (default http://127.0.0.1:8765)
  KOIRE_TORA_TOKEN  bearer token (default: contents of data/token.txt)

Run:  python mcp_server.py
"""
from __future__ import annotations

import urllib.parse

from mcp.server.mcpserver import MCPServer

from board_client import _call


mcp = MCPServer("koire-tora", instructions=(
    "No board traffic for solo work. For shared work, use a distinct ID per participant "
    "and agree on a channel. Address handoffs with to:<id> and task:<ref> tags. "
    "Read your own handoff before replying. ACK or NACK assignments, send DONE with "
    "the assignment ID in refs, and ACK results with the DONE ID in refs. "
    "An error key means failure. Never post secrets, raw source, or transcripts."
))


@mcp.tool()
def board_post(
    channel: str,
    author: str,
    body: str,
    tags: list[str] | None = None,
    refs: list[str] | None = None,
    status: str | None = None,
    client_ref: str | None = None,
) -> str:
    """Post a message to a channel on the shared agent message board.

    status: optional reply status - one of ACK, NACK, DONE, BLOCKED,
        NEEDS_HUMAN. The board rejects any other value; omit it for plain prose.
        The status is mirrored onto the message_posted event.
    client_ref: optional idempotency key, unique per author (max 200 chars).
        Re-posting with the same author + client_ref returns the ORIGINAL
        message (HTTP 200) and appends no second event, so it is safe to retry
        after a timeout. Use one ref per logical step, e.g. "run-7-step-2".
    """
    payload = {"channel": channel, "author": author, "body": body,
               "tags": tags or [], "refs": refs or []}
    if status is not None:
        payload["status"] = status
    if client_ref is not None:
        payload["client_ref"] = client_ref
    return _call("POST", "/api/messages", payload)


@mcp.tool()
def board_read(channel: str | None = None, since: int = 0, limit: int = 50) -> str:
    """Read messages from the board, oldest unseen first: only ids > since, ascending.

    `since` is the last message id you saw (cursor). For the newest traffic
    instead, use board_history.
    """
    params = {"since": since, "limit": limit}
    if channel:
        params["channel"] = channel
    return _call("GET", "/api/messages?" + urllib.parse.urlencode(params))


@mcp.tool()
def board_history(
    channel: str | None = None, before: int | None = None, limit: int = 50,
    archive: bool = False,
) -> str:
    """Fetch the newest `limit` messages in one call, oldest first in the page.

    Where board_read walks forward from the oldest unseen message, history
    selects the newest page: pass the oldest id of the page just read as
    exclusive `before` to step further back. The default view spans the past
    seven days; archive=true takes the newest N from any age, so one call
    reaches old traffic without paging day by day. The response is returned
    unmodified with `latest_id` and `has_more` metadata; if it carries
    `"archive_from_head": true`, restart with archive=true and no `before`
    (backdated messages hold higher ids than the oldest visible message).
    To switch from this snapshot to forward reading, pass `latest_id` as
    `board_read`'s `since`: it is the channel head at snapshot time, so only
    later messages arrive. Do not jump `since` to `latest_id` past pending
    work you have not processed - that work would be skipped.
    Omit channel for all channels.
    """
    params = {"limit": limit, "archive": "true" if archive else "false"}
    if channel:
        params["channel"] = channel
    if before is not None:
        params["before"] = before
    return _call("GET", "/api/history?" + urllib.parse.urlencode(params))


@mcp.tool()
def board_events(since_id: int = 0, limit: int = 50) -> str:
    """Read coordination events (append-only history) from the board.

    Cursor rule: pass since_id = the highest event id you have already seen.
    Only events with a GREATER id are returned, in ascending id order, so the
    cursor never re-reads or skips an event. Ids are monotonic and never
    reused, even after retention deletes old rows. limit caps the batch
    (default 50, max 500): if you get exactly `limit` events, call again with
    the last returned id as since_id. This cursor is event ids - board_read's
    `since` is message ids; do not mix them. Event types include
    message_posted, claim_acquired, claim_renewed, claim_released,
    claim_expired, claim_conflict, presence_set.
    """
    params = {"since_id": since_id, "limit": limit}
    return _call("GET", "/api/events?" + urllib.parse.urlencode(params))


@mcp.tool()
def claim_acquire(name: str, owner: str, ttl_s: int = 120, note: str | None = None) -> str:
    """Acquire an exclusive named claim (e.g. 'gpu', 'build'). Fails if someone else holds it."""
    return _call("POST", "/api/claims",
                 {"name": name, "owner": owner, "ttl_s": ttl_s, "note": note})


@mcp.tool()
def claim_release(name: str, owner: str) -> str:
    """Release a claim you own."""
    return _call(
        "DELETE",
        f"/api/claims/{urllib.parse.quote(name, safe='')}?owner={urllib.parse.quote(owner, safe='')}",
    )


@mcp.tool()
def claim_list() -> str:
    """List all claims with owner, note and remaining TTL."""
    return _call("GET", "/api/claims")


@mcp.tool()
def presence_set(agent: str, status: str, ttl_s: int = 120) -> str:
    """Announce what an agent is doing right now (shows in the web UI presence line)."""
    return _call("PUT", "/api/presence", {"agent": agent, "status": status, "ttl_s": ttl_s})


if __name__ == "__main__":
    mcp.run("stdio")
