"""One independent participant in the board round-trip tests."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from board_client import wait_reply


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Participant:
    def __init__(self, call, agent, channel, timeout):
        self.call = call
        self.agent = agent
        self.channel = channel
        self.timeout = timeout

    async def read(self, channel, since, limit, timeout_s):
        # The last read of a wait gets a zero budget; the client still needs
        # a moment to answer, so never hand a subprocess a zero timeout.
        return await self.call("board_read", {"channel": channel, "since": since, "limit": limit},
                               max(1.0, timeout_s))

    async def assignment(self):
        deadline = time.monotonic() + self.timeout
        since = 0
        while (remaining := deadline - time.monotonic()) > 0:
            page = await self.read(self.channel, since, 50, remaining)
            if isinstance(page, dict) and "error" in page:
                raise RuntimeError(page)
            for row in page:
                if row["status"] is None and f"to:{self.agent}" in row["tags"]:
                    return row
                since = row["id"]
            if len(page) < 50:
                await asyncio.sleep(min(0.1, remaining))
        raise RuntimeError(f"no assignment to {self.agent}")

    async def reply(self, target, author, status, *, observe=False):
        row = await wait_reply(self.read, self.channel, str(target), author, {status},
                               target, self.timeout, recipient=None if observe else self.agent,
                               observe=observe)
        if row is None:
            raise RuntimeError(f"missing {status} from {author} for {target}")
        if "error" in row:
            raise RuntimeError(row)
        return row

    async def post(self, recipient, step, body, status=None, refs=()):
        row = await self.call("board_post", {
            "channel": self.channel, "author": self.agent, "body": body,
            "tags": [f"to:{recipient}", "task:round-trip"],
            "refs": [str(ref) for ref in refs], "status": status,
            "client_ref": f"{self.channel}:round-trip:{step}:{refs[0] if refs else recipient}",
        }, self.timeout)
        if "error" in row:
            raise RuntimeError(row)
        return row["id"]

    async def parent(self):
        value = secrets.token_hex(16)
        original = await self.post("A", "assign-a", json.dumps({"value": value, "next": "B"}))
        await self.reply(original, "A", "ACK")
        result = await self.reply(original, "B", "DONE")
        if result["body"] != digest(digest(value)):
            raise RuntimeError("incorrect round-trip value")
        await self.post("B", "receive-b", "result received", "ACK", [result["id"]])
        done = await self.reply(original, "A", "DONE")
        await self.post("A", "receive-a", "result received", "ACK", [done["id"]])

    async def a(self):
        assignment = await self.assignment()
        original, parent = assignment["id"], assignment["author"]
        await self.post(parent, "accept-a", "accepted", "ACK", [original])
        if os.environ["TEST_BOARD_PAUSE_AFTER_ACK"] == "1":
            await self.read(self.channel, original, 50, self.timeout)
            await asyncio.sleep(self.timeout)
        data = json.loads(assignment["body"])
        recipient = data["next"]
        forwarded = await self.post(
            recipient, "assign-b",
            json.dumps({"value": digest(data["value"]), "reply_to": parent}), refs=[original],
        )
        await self.reply(forwarded, recipient, "ACK")
        result = await self.reply(forwarded, recipient, "DONE", observe=True)
        await self.reply(result["id"], parent, "ACK", observe=True)
        done = await self.post(parent, "done-a", "delegated work complete", "DONE", [original])
        await self.reply(done, parent, "ACK")

    async def b(self):
        assignment = await self.assignment()
        await self.post(assignment["author"], "accept-b", "accepted", "ACK", [assignment["id"]])
        data = json.loads(assignment["body"])
        done = await self.post(data["reply_to"], "done-b", digest(data["value"]), "DONE",
                               [assignment["id"], *assignment["refs"]])
        await self.reply(done, data["reply_to"], "ACK")

    async def acquire(self, ttl_s):
        result = await self.call("claim_acquire", {"name": "build", "owner": self.agent,
                                                  "ttl_s": ttl_s}, self.timeout)
        if result.get("error") == 409:
            print(json.dumps({"error": 409, "holder": json.loads(result["detail"])["holder"]}))
            raise SystemExit(1)
        if "error" in result:
            raise RuntimeError(result)
        return result

    async def claim(self):
        acquired = await self.acquire(30)
        await self.post("A", "work", "worked")
        print(json.dumps({"owner": acquired["owner"]}))

    async def lease(self):
        await self.acquire(1)
        await self.assignment()
        claims = await self.call("claim_list", {}, self.timeout)
        if isinstance(claims, dict) and "error" in claims:
            raise RuntimeError(claims)
        owner = next((claim["owner"] for claim in claims if claim["name"] == "build"
                      and claim["live"]), None)
        if owner != self.agent:
            print(json.dumps({"error": "lost_claim", "holder": owner}))
            raise SystemExit(1)
        await self.post("parent", "work", "worked")


async def cli_call(name, arguments, timeout):
    command = [sys.executable, "-X", "utf8", str(ROOT / "cli.py"), name]
    stdin = {"stdin": subprocess.DEVNULL}
    for key, value in arguments.items():
        if key == "body":
            command.extend(["--body", "-"])
            stdin = {"input": value}
        elif key in ("tags", "refs"):
            command.extend(f"--{key[:-1]}={item}" for item in value)
        elif value is not None:
            command.append(f"--{key.replace('_', '-')}={value}")
    proc = subprocess.run(command, cwd=ROOT, timeout=timeout, capture_output=True,
                          text=True, encoding="utf-8", **stdin)
    if proc.returncode not in (0, 1):
        raise RuntimeError(proc.stderr or proc.stdout)
    result = json.loads(proc.stdout)
    if proc.returncode == 1 and not (isinstance(result, dict) and "error" in result):
        raise RuntimeError("CLI failed without a board error")
    return result


async def run_role(call, agent, channel, role):
    participant = Participant(call, agent, channel, float(os.environ["TEST_BOARD_TIMEOUT"]))
    await getattr(participant, role.lower())()


async def main(agent, channel, role):
    if os.environ["TEST_BOARD_TRANSPORT"] == "cli":
        await run_role(cli_call, agent, channel, role)
        return

    from mcp import Client, StdioServerParameters

    params = StdioServerParameters(
        command=sys.executable, args=[str(ROOT / "mcp_server.py")], cwd=ROOT,
        env={name: os.environ[name] for name in ("MSGBOARD_URL", "MSGBOARD_TOKEN")},
    )
    async with Client(params, read_timeout_seconds=12) as client:
        async def call(name, arguments, timeout):
            result = await client.call_tool(name, arguments, read_timeout_seconds=timeout)
            if result.is_error:
                raise RuntimeError(result.content)
            return json.loads(result.content[0].text)

        await run_role(call, agent, channel, role)


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
