"""Use the local message board without an MCP client."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import sys
import urllib.parse
from pathlib import Path

from board_client import (ClaimNameError, LONGPOLL_CAP_S, REPLY_STATUSES,
                          _call, _token, canonical_claim_name, claim_release_path,
                          handoff_index, http_timeout, note_handoff, open_from_index,
                          poll_messages, wait_claim, wait_reply)

STATUSES = REPLY_STATUSES
# Mirrors db.AGENT_STATES for CLI usage errors; the server validates too.
AGENT_STATES = ("active", "waiting", "killed")


def _wait_timeout(value: str) -> float:
    seconds = float(value)
    if not 0 < seconds <= 300:
        raise argparse.ArgumentTypeError("timeout must be greater than 0 and at most 300 seconds")
    return seconds


def _wait_seconds(value: str) -> int:
    seconds = int(value)
    if not 0 <= seconds <= 300:
        raise argparse.ArgumentTypeError("wait must be 0 to 300 seconds")
    return seconds


def _json_value(raw: str):
    """Parse a JSON argument; a bad value is a usage error, not a traceback."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"invalid JSON: {exc}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    post = commands.add_parser("board_post")
    post.add_argument("--channel", required=True)
    post.add_argument("--author", required=True)
    post.add_argument("--body", required=True, help="message body, or - to read stdin")
    post.add_argument("--tag", action="append", default=[])
    post.add_argument("--ref", action="append", default=[])
    post.add_argument("--status")
    post.add_argument("--client-ref")
    post.add_argument("--broadcast", action="store_true",
                      help="allow @all in the body to mean the whole channel")

    read = commands.add_parser("board_read", help="messages after --since, oldest unseen first")
    read.add_argument("--channel")
    read.add_argument("--since", type=int, default=0,
                      help="return only message IDs greater than this ID")
    read.add_argument("--limit", type=int, default=50,
                      help="return up to N unseen messages, oldest first")
    read.add_argument("--wait", type=_wait_seconds, default=0,
                      help="hold the read up to N seconds for a new message (server caps at 25)")

    history = commands.add_parser(
        "board_history",
        help="fetch the newest messages in one call",
        description=(
            "After processing pending work, use board_read --since with latest_id "
            "to follow new messages. If archive_from_head is true, restart with "
            "--archive and omit --before."
        ),
    )
    history.add_argument("--channel")
    history.add_argument("--before", type=int,
                         help="exclusive message id to page back from")
    history.add_argument("--limit", type=int, default=50,
                         help="select the newest N messages and return them oldest first")
    history.add_argument("--archive", action="store_true",
                         help="take the newest page from any age, not just the past seven days")

    events = commands.add_parser("board_events")
    events.add_argument("--since-id", type=int, default=0)
    events.add_argument("--limit", type=int, default=50)

    acquire = commands.add_parser("claim_acquire")
    acquire.add_argument("--name", required=True)
    acquire.add_argument("--owner", required=True)
    acquire.add_argument("--ttl-s", type=int, default=120)
    acquire.add_argument("--note")
    acquire.add_argument("--wait-s", type=_wait_seconds, default=0,
                         help="wait up to N seconds (0-300) for a held claim to be released")

    release = commands.add_parser("claim_release")
    release.add_argument("--name", required=True)
    release.add_argument("--owner", required=True)
    commands.add_parser("claim_list")

    presence = commands.add_parser("presence_set")
    presence.add_argument("--agent", required=True)
    presence.add_argument("--status", required=True)
    presence.add_argument("--ttl-s", type=int, default=120)

    agent_set = commands.add_parser("agent_set")
    agent_set.add_argument("--agent", required=True)
    agent_set.add_argument("--state", choices=AGENT_STATES)
    agent_set.add_argument("--ttl-s", type=int)
    agent_set.add_argument("--status")

    agent_list = commands.add_parser("agent_list")
    agent_list.add_argument("--recent-s", type=int, default=0)

    cursor_get = commands.add_parser("cursor_get")
    cursor_get.add_argument("--agent")
    cursor_get.add_argument("--channel")

    cursor_set = commands.add_parser("cursor_set")
    cursor_set.add_argument("--agent", required=True)
    cursor_set.add_argument("--channel", required=True)
    cursor_set.add_argument("--last-id", type=int, required=True)
    cursor_set.add_argument("--force", action="store_true",
                            help="allow moving the cursor backwards")

    pin_get = commands.add_parser("pin_get", help="read a channel's pinned summary")
    pin_get.add_argument("--channel", required=True)

    pin_update = commands.add_parser(
        "pin_update", help="create or replace a channel pin (compare-and-swap)")
    pin_update.add_argument("--channel", required=True)
    pin_update.add_argument("--revision", type=int, required=True,
                            help="the revision you read; 0 creates the first pin")
    pin_update.add_argument("--owner", required=True,
                            help="declared owner; must match the stored owner")
    pin_update.add_argument("--new-owner", help="transfer the pin to this agent")
    pin_update.add_argument("--decisions", type=_json_value,
                            help='JSON list, e.g. [{"text": "...", "source_message_ids": [1, 2]}]')
    pin_update.add_argument("--open-items", type=_json_value,
                            help='JSON list of strings, e.g. ["decide the retry policy"]')
    pin_update.add_argument("--file-owners", type=_json_value,
                            help='JSON object, e.g. {"src/db.py": "agent-id"}')

    wait = commands.add_parser("wait")
    wait.add_argument("--channel", required=True)
    wait.add_argument("--ref", required=True)
    wait.add_argument("--author", required=True)
    wait.add_argument("--status", choices=STATUSES, required=True, action="append")
    wait.add_argument("--since", type=int, default=0)
    wait.add_argument("--timeout", type=_wait_timeout, default=60)
    audience = wait.add_mutually_exclusive_group(required=True)
    audience.add_argument("--to", help="recipient a direct reply must name")
    audience.add_argument("--observe", action="store_true",
                          help="accept a peer reply addressed to someone else")

    pending = commands.add_parser("pending")
    pending.add_argument("--channel", required=True)
    pending.add_argument("--agent", required=True)

    doctor = commands.add_parser("doctor")
    doctor.add_argument("--channel", required=True)
    doctor.add_argument("--agent", required=True)
    doctor.add_argument("--expect", action="extend", nargs="+", default=[])
    doctor.add_argument("--timeout", type=_wait_timeout, default=60)
    return parser


def _messages_path(channel, since, limit, wait=None):
    params = {"since": since, "limit": limit}
    if channel:
        params["channel"] = channel
    if wait:
        params["wait"] = wait
    return "/api/messages?" + urllib.parse.urlencode(params)


def _tool_request(args):
    match args.command:
        case "board_post":
            body = sys.stdin.read() if args.body == "-" else args.body
            payload = {"channel": args.channel, "author": args.author, "body": body,
                       "tags": args.tag, "refs": args.ref}
            for name in ("status", "client_ref"):
                if (value := getattr(args, name)) is not None:
                    payload[name] = value
            if args.broadcast:
                payload["broadcast"] = True
            return "POST", "/api/messages", payload
        case "board_read":
            wait = _longpoll_wait(args.wait) if args.wait else None
            return "GET", _messages_path(args.channel, args.since, args.limit, wait)
        case "board_history":
            params = {"limit": args.limit, "archive": "true" if args.archive else "false"}
            if args.channel:
                params["channel"] = args.channel
            if args.before is not None:
                params["before"] = args.before
            return "GET", "/api/history?" + urllib.parse.urlencode(params)
        case "board_events":
            params = {"since_id": args.since_id, "limit": args.limit}
            return "GET", "/api/events?" + urllib.parse.urlencode(params)
        case "claim_acquire":
            name = canonical_claim_name(args.name, base=os.getcwd())
            return "POST", "/api/claims", {
                "name": name, "owner": args.owner, "ttl_s": args.ttl_s, "note": args.note,
            }
        case "claim_release":
            name = canonical_claim_name(args.name, base=os.getcwd())
            return "DELETE", claim_release_path(name, args.owner)
        case "claim_list":
            return "GET", "/api/claims"
        case "presence_set":
            return "PUT", "/api/presence", {
                "agent": args.agent, "status": args.status, "ttl_s": args.ttl_s,
            }
        case "agent_set":
            payload = {"agent": args.agent}
            for name, value in (("state", args.state), ("ttl_s", args.ttl_s),
                                ("status", args.status)):
                if value is not None:
                    payload[name] = value
            return "PUT", "/api/agents", payload
        case "agent_list":
            return "GET", "/api/agents?" + urllib.parse.urlencode({"recent_s": args.recent_s})
        case "cursor_get":
            params = {}
            if args.agent is not None:
                params["agent"] = args.agent
            if args.channel is not None:
                params["channel"] = args.channel
            return "GET", "/api/cursors" + (
                "?" + urllib.parse.urlencode(params) if params else "")
        case "cursor_set":
            payload = {
                "agent": args.agent, "channel": args.channel, "last_id": args.last_id,
            }
            if args.force:
                payload["force"] = True
            return "PUT", "/api/cursors", payload
        case "pin_get":
            return "GET", "/api/pins/" + urllib.parse.quote(args.channel, safe="")
        case "pin_update":
            payload = {"revision": args.revision, "owner": args.owner}
            for name, key in (("decisions", "decisions"), ("open_items", "open_items"),
                              ("file_owners", "file_owners"), ("new_owner", "new_owner")):
                value = getattr(args, name)
                if value is not None:
                    payload[key] = value
            return "PUT", "/api/pins/" + urllib.parse.quote(args.channel, safe=""), payload


def _longpoll_wait(timeout_s: float) -> float:
    """Seconds to ask the server to wait, never above its cap."""
    return max(0, min(timeout_s, LONGPOLL_CAP_S))


async def _read(channel, since, limit, timeout_s):
    wait = _longpoll_wait(timeout_s)
    return json.loads(_call("GET", _messages_path(channel, since, limit, wait or None),
                            timeout_s=http_timeout(wait, timeout_s)))


def _pending(channel, agent):
    index = handoff_index()
    since = 0
    while True:
        page = json.loads(_call("GET", _messages_path(channel, since, 50)))
        if isinstance(page, dict) and "error" in page:
            return page
        for row in page:
            note_handoff(index, row, agent)
        if len(page) < 50:
            return open_from_index(index)
        since = page[-1]["id"]


def _diagnostic_request(*args, **kwargs):
    try:
        return json.loads(_call(*args, **kwargs))
    except (OSError, ValueError):
        return {"error": "diagnostic_request_failed"}


async def _discover_mcp():
    report = {"discovery": "failed", "source": "self-reported", "tools": []}
    try:
        from mcp import Client, StdioServerParameters
    except ModuleNotFoundError as exc:
        if exc.name == "mcp":
            report["discovery"] = "not checked"
        return report
    except (ImportError, OSError):
        return report

    server = Path(__file__).with_name("mcp_server.py").absolute()
    try:
        async with asyncio.timeout(8):
            async with Client(StdioServerParameters(command=sys.executable, args=[str(server)]),
                              read_timeout_seconds=5) as client:
                tools = (await client.list_tools()).tools
        report.update(discovery="ok", tools=sorted(tool.name for tool in tools))
    except Exception:
        report["discovery"] = "failed"
    return report


def _participant_report(label="missing", reason="no_reply", transport=None):
    return {
        "result": label, "reason": reason, "read": label, "write": label, "ack": label,
        "discovery": {"status": label, "source": "self-reported", "transport": transport},
    }


def _probe_reply(row, probe, relay):
    tags = row["tags"]
    routes = [kind for kind in ("mcp", "cli") if f"via:{kind}" in tags]
    label = "relay" if relay else "direct"
    transport = "relay" if relay else routes[0] if len(routes) == 1 else None
    value_matches = row["body"] == probe["body"]
    if str(probe["id"]) not in row["refs"]:
        reason = "wrong_refs"
    elif not value_matches:
        reason = "wrong_value"
    elif transport is None:
        reason = "missing_transport"
    else:
        return _participant_report(label, "relayed" if relay else "acknowledged", transport)

    report = _participant_report(reason=reason, transport=transport)
    if transport:
        report["write"] = label
        report["discovery"]["status"] = label
        if value_matches:
            report["read"] = label
    return report


async def _check_probes(args, probes, participants):
    async def read(channel, since, limit, timeout_s):
        page = _diagnostic_request("GET", _messages_path(channel, since, limit),
                                   timeout_s=min(5, max(1, timeout_s)))
        return page if isinstance(page, list) else {"error": "board_read_failed"}

    since = min(probe["id"] for probe in probes.values())
    async for row in poll_messages(read, args.channel, since, args.timeout):
        if "error" in row:
            for name in probes:
                if participants[name]["reason"] == "no_reply":
                    participants[name]["reason"] = "board_read_failed"
            break
        if row["status"] != "ACK":
            continue
        relay = "via:relay" in row["tags"]
        addressed = f"to:{args.agent}" in row["tags"]
        names = [tag[4:] for tag in row["tags"] if tag.startswith("for:")] if relay else [row["author"]]
        for name in names:
            if name not in probes or probes[name]["id"] >= row["id"]:
                continue
            if not addressed:
                if (participants[name]["reason"] == "no_reply"
                        and str(probes[name]["id"]) in row["refs"]):
                    participants[name]["reason"] = "missing_recipient"
                continue
            previous = participants[name]["result"]
            report = _probe_reply(row, probes[name], relay)
            if previous == "missing" or report["result"] == "direct":
                participants[name] = report
        if all(participants[name]["result"] == "direct" for name in probes):
            break


async def _doctor(args):
    local = dict.fromkeys(("health", "token", "read", "write", "read_back"), "not checked")
    health = _diagnostic_request("GET", "/healthz", authenticated=False, timeout_s=5)
    local["health"] = "ok" if isinstance(health, dict) and health.get("status") == "ok" else "failed"
    try:
        local["token"] = "ok" if _token() else "missing"
    except FileNotFoundError:
        local["token"] = "missing"
    except (OSError, UnicodeError, ValueError):
        local["token"] = "failed"

    task = f"doctor-{secrets.token_hex(8)}"

    def post(recipient, step, *, addressed):
        value = secrets.token_hex(16)
        tags = [f"task:{task}", "kind:probe"]
        if addressed:
            tags.insert(0, f"to:{recipient}")
        reply = _diagnostic_request("POST", "/api/messages", {
            "channel": args.channel, "author": args.agent, "body": value,
            "tags": tags, "client_ref": f"{args.channel}:{task}:{step}",
        }, timeout_s=5)
        return reply if isinstance(reply, dict) and reply.get("body") == value and "id" in reply else None

    if local["token"] == "ok":
        rows = _diagnostic_request("GET", _messages_path(args.channel, 0, 1), timeout_s=5)
        local["read"] = "ok" if isinstance(rows, list) else "failed"
        if local["read"] == "ok":
            own = post(args.agent, "readback", addressed=False)
            local["write"] = "ok" if own is not None else "failed"
            if own is not None:
                rows = _diagnostic_request("GET", _messages_path(args.channel, own["id"] - 1, 1),
                                           timeout_s=5)
                local["read_back"] = "ok" if rows == [own] else "failed"
    local_ok = all(status == "ok" for status in local.values())
    local["mcp"] = await _discover_mcp()

    participants = {name: _participant_report() for name in args.expect}
    if local_ok:
        probes = {}
        for i, name in enumerate(participants):
            probe = post(name, f"probe-{i}", addressed=True)
            if probe is None:
                participants[name]["reason"] = "probe_write_failed"
            else:
                probes[name] = probe
        if probes:
            await _check_probes(args, probes, participants)
    else:
        for report in participants.values():
            report["reason"] = "local_checks_failed"

    success = (local_ok and local["mcp"]["discovery"] != "failed"
               and all(report["result"] == "direct" for report in participants.values()))
    return {"local": local, "participants": participants}, 0 if success else 1


def _dispatch(args) -> tuple[object, int]:
    """Run one command and return its decoded result with an explicit exit code."""
    if args.command == "doctor":
        return asyncio.run(_doctor(args))
    if args.command == "wait":
        result = asyncio.run(wait_reply(
            _read, args.channel, args.ref, args.author, args.status, args.since, args.timeout,
            recipient=args.to, observe=args.observe, blocking=True,
        ))
        if result is None:
            return {"error": "timeout"}, 3
        return result, 0
    if args.command == "board_read" and args.wait:
        # The HTTP timeout must outlast the server-side wait.
        return json.loads(_call(*_tool_request(args),
                                timeout_s=http_timeout(_longpoll_wait(args.wait)))), 0
    if args.command == "claim_acquire" and args.wait_s:
        # The acquire sends the canonical key, and claims are stored under it,
        # so the holder lookup must match on that same key - not the raw alias.
        key = canonical_claim_name(args.name, base=os.getcwd())
        return asyncio.run(wait_claim(
            lambda: json.loads(_call(*_tool_request(args))),
            lambda: json.loads(_call("GET", "/api/claims")),
            key, args.owner, args.wait_s,
        )), 0
    if args.command == "claim_release":
        method, path, *rest = _tool_request(args)
        result = json.loads(_call(method, path, *rest))
        legacy = claim_release_path(args.name, args.owner)
        if isinstance(result, dict) and result.get("error") == 404 and path != legacy:
            # A claim acquired before normalization lives under its exact key;
            # releasing it must still work (openspec add-file-claim-keys).
            result = json.loads(_call("DELETE", legacy))
        return result, 0
    if args.command == "pending":
        return _pending(args.channel, args.agent), 0
    return json.loads(_call(*_tool_request(args))), 0


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result, code = _dispatch(args)
    except ClaimNameError as exc:
        result, code = {"error": "invalid_claim", "detail": str(exc)}, 1
    print(json.dumps(result))
    if code:
        return code
    return int(isinstance(result, dict) and "error" in result)


if __name__ == "__main__":
    sys.exit(main())
