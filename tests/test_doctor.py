from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from test_coordination import ROOT, await_condition, routes

CHANNEL = "doctor-check"


def command(routes, agent, *args, no_site=False):
    flags = ["-S"] if no_site else []
    return (
        [sys.executable, *flags, str(ROOT / "cli.py"), *args],
        {"cwd": ROOT, "text": True, "encoding": "utf-8",
         "env": dict(os.environ, MSGBOARD_URL=routes.url(agent), MSGBOARD_TOKEN=routes.token)},
    )


def run(routes, agent, *args, **kwargs):
    cmd, options = command(routes, agent, *args, **kwargs)
    return subprocess.run(cmd, **options, capture_output=True, timeout=10)


@pytest.mark.parametrize(("scenario", "exit_code", "label", "reason"), [
    ("direct", 0, "direct", "acknowledged"),
    ("relay", 1, "relay", "relayed"),
    ("missing", 1, "missing", "no_reply"),
    ("wrong_value", 1, "missing", "wrong_value"),
    ("wrong_refs", 1, "missing", "wrong_refs"),
    ("no_recipient", 1, "missing", "missing_recipient"),
])
def test_doctor_checks_actual_participant_routes(routes, scenario, exit_code, label, reason):
    cmd, options = command(routes, "parent", "doctor", "--channel", CHANNEL, "--agent", "parent",
                           "--expect", "A", "--timeout", "3")
    proc = subprocess.Popen(cmd, **options, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        if scenario != "missing":
            def probe_posted():
                assert proc.poll() is None, proc.communicate(timeout=1)
                return any("to:A" in row["tags"] for row in routes.request("/api/messages"))

            await_condition(probe_posted)
            actor = "relay" if scenario == "relay" else "A"
            read = run(routes, actor, "board_read", "--channel", CHANNEL)
            assert read.returncode == 0, read.stderr
            probe = next(row for row in json.loads(read.stdout) if "to:A" in row["tags"])
            value = "incorrect" if scenario == "wrong_value" else probe["body"]
            ref = probe["id"] - 1 if scenario == "wrong_refs" else probe["id"]
            tags = ["--tag", "via:relay", "--tag", "for:A"] if actor == "relay" else [
                "--tag", "via:cli",
            ]
            if scenario != "no_recipient":
                tags = ["--tag", "to:parent", *tags]
            reply = run(routes, actor, "board_post", "--channel", CHANNEL, "--author", actor,
                        "--body", value, "--status", "ACK", "--ref", str(ref), *tags)
            assert reply.returncode == 0, reply.stderr
            ack = json.loads(reply.stdout)
            posted = routes.log.index((actor, "POST", "/api/messages", 201, (ack["id"],)))
            assert any(row[:4] == (actor, "GET", "/api/messages", 200) and probe["id"] in row[4]
                       for row in routes.log[:posted])
        out, err = proc.communicate(timeout=12)
        assert proc.returncode == exit_code, (out, err)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=5)

    assert routes.token not in out + err
    result = json.loads(out)
    assert {key: result["local"][key] for key in ("health", "token", "read", "write", "read_back")} == {
        "health": "ok", "token": "ok", "read": "ok", "write": "ok", "read_back": "ok",
    }
    discovery = result["local"]["mcp"]
    assert discovery["source"] == "self-reported"
    assert "board_post" in discovery["tools"]

    participant = result["participants"]["A"]
    assert participant["discovery"]["source"] == "self-reported"
    assert (participant["result"], participant["reason"], participant["ack"]) == (label, reason, label)
    expected_read = "direct" if scenario == "wrong_refs" else label
    expected_write = "direct" if scenario.startswith("wrong_") else label
    assert (participant["read"], participant["write"]) == (expected_read, expected_write)


def test_doctor_probes_are_not_open_work(routes):
    cmd, options = command(routes, "parent", "doctor", "--channel", CHANNEL, "--agent", "parent",
                           "--expect", "A", "--timeout", "3")
    proc = subprocess.Popen(cmd, **options, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        def probe_posted():
            assert proc.poll() is None, proc.communicate(timeout=1)
            return any("kind:probe" in row["tags"] and "to:A" in row["tags"]
                       for row in routes.request("/api/messages"))

        await_condition(probe_posted)
        probe = next(row for row in routes.request("/api/messages")
                     if "kind:probe" in row["tags"] and "to:A" in row["tags"])
        reply = run(routes, "A", "board_post", "--channel", CHANNEL, "--author", "A",
                    "--body", probe["body"], "--tag", "to:parent", "--tag", "via:cli",
                    "--status", "ACK", "--ref", str(probe["id"]))
        assert reply.returncode == 0, reply.stderr
        out, err = proc.communicate(timeout=12)
        assert proc.returncode == 0, (out, err)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=5)

    messages = routes.request("/api/messages")
    assert all("to:parent" not in row["tags"] or row["status"] == "ACK" for row in messages)
    assert any("kind:probe" in row["tags"] and "to:parent" not in row["tags"] for row in messages)
    for agent in ("parent", "A"):
        pending = run(routes, agent, "pending", "--channel", CHANNEL, "--agent", agent)
        assert pending.returncode == 0, pending.stderr
        assert json.loads(pending.stdout) == []


def test_doctor_hides_a_malformed_token(routes):
    secret = "SECRET-TOKEN\rSECRET"
    cmd, options = command(routes, "parent", "doctor", "--channel", CHANNEL, "--agent", "parent",
                           no_site=True)
    options["env"]["MSGBOARD_TOKEN"] = secret
    proc = subprocess.run(cmd, **options, capture_output=True, timeout=10)
    assert proc.returncode == 1
    assert "SECRET" not in proc.stdout + proc.stderr
    assert json.loads(proc.stdout)["local"]["token"] == "failed"


def test_doctor_can_check_the_board_without_mcp(routes):
    proc = run(routes, "parent", "doctor", "--channel", CHANNEL, "--agent", "parent", no_site=True)
    assert proc.returncode == 0, proc.stderr
    assert routes.token not in proc.stdout + proc.stderr
    assert json.loads(proc.stdout)["local"]["mcp"]["discovery"] == "not checked"


def test_doctor_reports_authenticated_failure_without_printing_token(routes):
    cmd, options = command(routes, "parent", "doctor", "--channel", CHANNEL, "--agent", "parent",
                           no_site=True)
    wrong_token = "test-token-that-must-not-be-printed"
    options["env"]["MSGBOARD_TOKEN"] = wrong_token
    proc = subprocess.run(cmd, **options, capture_output=True, timeout=10)
    assert proc.returncode == 1
    assert wrong_token not in proc.stdout + proc.stderr
    local = json.loads(proc.stdout)["local"]
    assert local["health"] == "ok" and local["read"] == "failed"
    assert local["write"] == "not checked"
