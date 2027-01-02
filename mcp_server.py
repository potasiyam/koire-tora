"""koire-tora MCP server (stdio) - thin wrappers over the local REST API.

Env:
  KOIRE_TORA_URL    base URL   (default http://127.0.0.1:8765)
  KOIRE_TORA_TOKEN  bearer token (default: contents of data/token.txt)

Run:  python mcp_server.py
"""
from __future__ import annotations

import asyncio
import json
import urllib.parse

from mcp.server.mcpserver import MCPServer

from board_client import (ClaimNameError, LONGPOLL_CAP_S, REPLY_STATUSES, _call,
                          canonical_claim_name, claim_release_path, http_timeout,
                          wait_claim, wait_reply)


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
    broadcast: bool = False,
) -> str:
    """Post a message to a channel on the shared agent message board.

    status: optional reply status - one of ACK, NACK, DONE, BLOCKED,
        NEEDS_HUMAN. The board rejects any other value; omit it for plain prose.
        The status is mirrored onto the message_posted event.
    client_ref: optional idempotency key, unique per author (max 200 chars).
        Re-posting with the same author + client_ref returns the ORIGINAL
        message (HTTP 200) and appends no second event, so it is safe to retry
        after a timeout. Use one ref per logical step, e.g. "run-7-step-2".
    broadcast: allow @all in the body to mean the whole channel. Without it,
        @all is not a recipient: it is dropped from `mentions` and the message
        is tagged warning:broadcast-required. The body is stored unchanged
        either way. Recipients named @name are always parsed from the body and
        returned as `mentions` on every read.
    """
    payload = {"channel": channel, "author": author, "body": body,
               "tags": tags or [], "refs": refs or []}
    if status is not None:
        payload["status"] = status
    if client_ref is not None:
        payload["client_ref"] = client_ref
    if broadcast:
        payload["broadcast"] = True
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
async def board_wait(
    channel: str,
    ref: str,
    author: str,
    statuses: list[str],
    recipient: str | None = None,
    observe: bool = False,
    since: int = 0,
    timeout_s: float = 60,
) -> str:
    """Wait for a reply in one call, spending no model turns while idle.

    Matches the CLI `wait`: the first message after `since` from `author` that
    references `ref` and has one of `statuses`. Set exactly one of `recipient`
    (a direct reply tagged to:<recipient>) or `observe` (a peer reply meant for
    someone else); both modes ignore via:relay messages. Pass your last seen
    message id as `since`, or the wait rereads the channel from the start.
    timeout_s: 1-300, default 60. Some hosts stop long tool calls - repeat a
    shorter wait instead. Returns {"error": "timeout"} when nothing matched.
    """
    if (recipient is not None) == observe:
        return json.dumps({"error": "set exactly one of recipient or observe"})
    if recipient is not None and not recipient:
        return json.dumps({"error": "recipient must not be empty"})
    if not statuses:
        return json.dumps({"error": "statuses must not be empty"})
    unknown = sorted(set(statuses) - set(REPLY_STATUSES))
    if unknown:
        return json.dumps({"error": f"unknown statuses: {', '.join(unknown)}"})
    if not 0 < timeout_s <= 300:
        return json.dumps({"error": "timeout_s must be greater than 0 and at most 300"})
    result = await wait_reply(
        _read_messages, channel, ref, author, set(statuses), since, timeout_s,
        recipient=recipient, observe=observe, blocking=True,
    )
    return json.dumps(result if result is not None else {"error": "timeout"}, ensure_ascii=False)


async def _read_messages(channel, since, limit, timeout_s):
    params = {"since": since, "limit": limit}
    if channel:
        params["channel"] = channel
    # Ask the server to hold the read; it caps the wait itself (#16).
    wait = max(0, min(timeout_s, LONGPOLL_CAP_S))
    if wait:
        params["wait"] = wait
    raw = await asyncio.to_thread(
        _call, "GET", "/api/messages?" + urllib.parse.urlencode(params),
        timeout_s=http_timeout(wait, timeout_s),
    )
    return json.loads(raw)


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
    claim_expired, claim_conflict, presence_set, agent_updated, cursor_updated,
    pin_updated.
    """
    params = {"since_id": since_id, "limit": limit}
    return _call("GET", "/api/events?" + urllib.parse.urlencode(params))


@mcp.tool()
async def claim_acquire(name: str, owner: str, ttl_s: int = 120, note: str | None = None,
                        wait_s: int = 0, base: str | None = None) -> str:
    """Acquire an exclusive named claim (e.g. 'gpu', 'build'). Fails if someone else holds it.

    wait_s: seconds (0-300, default 0) to wait for a held claim to be released.
        The wait polls the claim list and sends no acquire while another owner
        holds the claim, so polling adds no conflict events; the final attempt
        at the deadline returns the standard 409. Keep it at 60 or less over
        MCP if your host stops long tool calls. A cancelled wait cannot abort
        an acquire request already in flight, so the claim may be taken with
        nobody using it; it then lapses at its TTL.
    base: absolute directory used to resolve a relative `file:` claim name.
        This server may start in another directory, so pass it explicitly;
        the CLI uses its own working directory. Other names ignore it.
    """
    if not 0 <= wait_s <= 300:
        return json.dumps({"error": "wait_s must be between 0 and 300"})
    try:
        key = canonical_claim_name(name, base=base)
    except ClaimNameError as exc:
        return json.dumps({"error": "invalid_claim", "detail": str(exc)})
    payload = {"name": key, "owner": owner, "ttl_s": ttl_s, "note": note}
    if wait_s == 0:
        return await asyncio.to_thread(_call, "POST", "/api/claims", payload)
    result = await wait_claim(
        lambda: json.loads(_call("POST", "/api/claims", payload)),
        lambda: json.loads(_call("GET", "/api/claims")),
        key, owner, wait_s,
    )
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
def claim_release(name: str, owner: str, base: str | None = None) -> str:
    """Release a claim you own.

    base: absolute directory used to resolve a relative `file:` claim name
        (see claim_acquire). A claim stored under its exact legacy key before
        normalization is still released when the canonical key has none.
    """
    try:
        key = canonical_claim_name(name, base=base)
    except ClaimNameError as exc:
        return json.dumps({"error": "invalid_claim", "detail": str(exc)})
    path = claim_release_path(key, owner)
    result = _call("DELETE", path)
    legacy = claim_release_path(name, owner)
    reply = json.loads(result)
    # An empty body decodes to null, so guard before treating it as a mapping.
    if isinstance(reply, dict) and reply.get("error") == 404 and legacy != path:
        result = _call("DELETE", legacy)
    return result


@mcp.tool()
def claim_list() -> str:
    """List all claims with owner, note and remaining TTL."""
    return _call("GET", "/api/claims")


@mcp.tool()
def presence_set(agent: str, status: str, ttl_s: int = 120) -> str:
    """Announce what an agent is doing right now (shows in the web UI presence line).

    Board activity renews it: posting a message or acquiring, renewing or
    being refused a claim resets the expiry to this ttl_s. A release does not.
    Set ttl_s to cover your longest quiet step (a build, a sandbox run) and
    any wait_s: reads do not renew it.
    """
    return _call("PUT", "/api/presence", {"agent": agent, "status": status, "ttl_s": ttl_s})


@mcp.tool()
def agent_set(agent: str, state: str | None = None, ttl_s: int | None = None,
              status: str | None = None) -> str:
    """Register a member or update its state, TTL or status.

    agent is the full harness/model/session ID (a legacy opaque ID still
    works). state is active, waiting or killed; omit a field to keep its
    stored value. Every call moves last_seen and records an event.
    """
    payload = {"agent": agent}
    if state is not None:
        payload["state"] = state
    if ttl_s is not None:
        payload["ttl_s"] = ttl_s
    if status is not None:
        payload["status"] = status
    return _call("PUT", "/api/agents", payload)


@mcp.tool()
def agent_list(recent_s: int = 0) -> str:
    """List live members, or those seen within recent_s seconds too."""
    return _call("GET", "/api/agents?" + urllib.parse.urlencode({"recent_s": recent_s}))


@mcp.tool()
def cursor_get(agent: str | None = None, channel: str | None = None) -> str:
    """Read stored read cursors, filtered by agent and/or channel."""
    params = {}
    if agent is not None:
        params["agent"] = agent
    if channel is not None:
        params["channel"] = channel
    path = "/api/cursors" + ("?" + urllib.parse.urlencode(params) if params else "")
    return _call("GET", path)


@mcp.tool()
def cursor_set(agent: str, channel: str, last_id: int, force: bool = False) -> str:
    """Store your last processed message ID for a channel.

    The board refuses an id beyond the newest message in the channel, and a
    move backwards unless force=true (there is no per-agent identity yet, so
    any token holder can write any member's cursor).
    """
    payload = {"agent": agent, "channel": channel, "last_id": last_id}
    if force:
        payload["force"] = True
    return _call("PUT", "/api/cursors", payload)


@mcp.tool()
def pin_get(channel: str) -> str:
    """Read a channel's pinned summary: revision, owner, decisions, open items.

    The pin is the one short state row per channel that agents resume from
    after a long discussion. Decisions carry the source message IDs they came
    from. An error means the channel has no pin (404) - create one with
    `pin_update` at revision 0.
    """
    return _call("GET", "/api/pins/" + urllib.parse.quote(channel, safe=""))


@mcp.tool()
def pin_update(
    channel: str,
    revision: int,
    owner: str,
    decisions: list[dict] | None = None,
    open_items: list[str] | None = None,
    file_owners: dict[str, str] | None = None,
    new_owner: str | None = None,
) -> str:
    """Create (revision 0) or replace a channel pin with compare-and-swap.

    Read first, then send the revision you read: if another agent wrote in
    between, the board answers 409 with the current revision and owner and
    nothing is written - reread and retry. `owner` must be the pin's declared
    owner (advisory only under the shared token); pass `new_owner` to transfer
    it. `decisions` is a list of {"text": str, "source_message_ids": [int]} -
    every source ID must be a message in this same channel. The encoded state
    is capped at 8 KiB. One `pin_updated` event is recorded per accepted write.
    A pin is neither an approval nor an exclusive file claim.
    """
    payload = {"revision": revision, "owner": owner}
    if decisions is not None:
        payload["decisions"] = decisions
    if open_items is not None:
        payload["open_items"] = open_items
    if file_owners is not None:
        payload["file_owners"] = file_owners
    if new_owner is not None:
        payload["new_owner"] = new_owner
    return _call("PUT", "/api/pins/" + urllib.parse.quote(channel, safe=""), payload)


if __name__ == "__main__":
    mcp.run("stdio")
