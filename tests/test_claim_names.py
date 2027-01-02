"""One canonical key for explicit file claims (#33)."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import board_client
import cli
import mcp_server
from app import create_app
from board_client import ClaimNameError, canonical_claim_name, claim_release_path


def run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def board(tmp_path):
    data_dir = tmp_path / "data"
    client = TestClient(create_app(data_dir))
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()
    return client, token


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def no_request(*args, **kwargs):
    raise AssertionError("a request reached the board")


# --------------------------------------------------------------------------
# canonical_claim_name
# --------------------------------------------------------------------------

@pytest.mark.parametrize("key", ["gpu", "build", "file", "files:x", "filex:y", "a/b", "msg:1"])
def test_ordinary_keys_are_unchanged(key):
    assert canonical_claim_name(key, base=Path.cwd()) == key


def test_absolute_aliases_share_one_key(tmp_path):
    target = tmp_path / "docs" / "note.md"
    target.parent.mkdir()
    variants = [
        f"file:{target}",
        f"file:{tmp_path}/docs/../docs/note.md",
        f"file:{str(target).replace(os.sep, '/')}",
        f"file:{target}{os.sep}",
    ]
    assert len({canonical_claim_name(v) for v in variants}) == 1


def test_home_alias_matches_the_absolute_key():
    home = Path.home().resolve()
    assert canonical_claim_name("file:~/a b.md") == canonical_claim_name(f"file:{home / 'a b.md'}")


def test_missing_final_component_is_normalized(tmp_path):
    missing_dir = tmp_path / "not-yet"
    key = canonical_claim_name(f"file:{missing_dir}{os.sep}x{os.sep}..{os.sep}report.md")
    assert key == canonical_claim_name(f"file:{missing_dir / 'report.md'}")
    assert key.endswith("report.md")


def test_relative_path_needs_an_absolute_base(tmp_path):
    with pytest.raises(ClaimNameError):
        canonical_claim_name("file:a/b.md")
    with pytest.raises(ClaimNameError):
        canonical_claim_name("file:a/b.md", base="relative/dir")
    assert (canonical_claim_name("file:a/b.md", base=tmp_path)
            == canonical_claim_name(f"file:{tmp_path / 'a/b.md'}"))


def test_empty_path_is_refused():
    with pytest.raises(ClaimNameError):
        canonical_claim_name("file:")


def test_symlink_alias_resolves_to_the_same_key(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need a privilege this host does not grant")
    assert (canonical_claim_name(f"file:{link}/a.md")
            == canonical_claim_name(f"file:{real}/a.md"))


def test_case_is_preserved(tmp_path):
    assert canonical_claim_name(f"file:{tmp_path}/MixedCase.md").endswith("MixedCase.md")


def test_overlong_key_is_refused_not_truncated(tmp_path):
    with pytest.raises(ClaimNameError) as exc:
        canonical_claim_name(f"file:{tmp_path}/{'x' * 199}.md")
    assert "200" in str(exc.value)
    short = canonical_claim_name(f"file:{tmp_path}/a.md")
    assert len(short) <= board_client.CLAIM_NAME_MAX


# --------------------------------------------------------------------------
# Two clients, one claim
# --------------------------------------------------------------------------

def test_aliases_contend_for_one_claim_with_conflict_and_expiry(board, tmp_path):
    client, token = board
    headers = auth(token)
    target = tmp_path / "shared file.md"
    first = canonical_claim_name(f"file:{target}")
    second = canonical_claim_name(f"file:{tmp_path}{os.sep}.{os.sep}shared file.md")
    assert first == second

    acquired = client.post("/api/claims", headers=headers,
                           json={"name": first, "owner": "A", "ttl_s": 60})
    assert acquired.status_code == 201
    refused = client.post("/api/claims", headers=headers,
                          json={"name": second, "owner": "B", "ttl_s": 60})
    assert refused.status_code == 409
    assert refused.json()["holder"] == "A"
    assert refused.json()["remaining_ttl"] > 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def test_cli_acquire_and_renew_send_the_canonical_key(monkeypatch, capsys, tmp_path):
    sent = []

    def fake_call(method, path, body=None, **kwargs):
        sent.append((method, path, body))
        return '{"ok": true}'

    monkeypatch.setattr(cli, "_call", fake_call)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["claim_acquire", "--name", "file:./a b.md", "--owner", "A"]) == 0
    assert cli.main(["claim_acquire", "--name", f"file:{tmp_path / 'a b.md'}", "--owner", "A"]) == 0
    expected = canonical_claim_name(f"file:{tmp_path / 'a b.md'}")
    assert [call[2]["name"] for call in sent] == [expected, expected]


def test_cli_wait_polls_with_the_canonical_key(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    key = canonical_claim_name("file:x.md", base=tmp_path)
    calls = []

    def fake_call(method, path, body=None, **kwargs):
        calls.append((method, body))
        if method == "GET":
            return json.dumps([{"name": key, "owner": "other", "live": True}])
        return json.dumps({"error": 409, "holder": "other"})

    monkeypatch.setattr(cli, "_call", fake_call)
    assert cli.main(["claim_acquire", "--name", "file:x.md", "--owner", "me", "--wait-s", "1"]) == 1
    assert calls[0] == ("GET", None)
    # Another owner holds the canonical key: poll only, and acquire exactly
    # once, at the deadline - a POST per poll would spam conflict history.
    posts = [call for call in calls if call[0] == "POST"]
    assert posts == [("POST", {"name": key, "owner": "me", "ttl_s": 120, "note": None})]
    assert calls[-1] == posts[0]


def test_cli_release_uses_the_canonical_key_then_the_legacy_key(monkeypatch, capsys):
    calls = []

    def fake_call(method, path, body=None, **kwargs):
        calls.append((method, path))
        return json.dumps({"error": 404, "detail": "no claim named"}) if len(calls) == 1 else '{"released": true}'

    monkeypatch.setattr(cli, "_call", fake_call)
    legacy = "file:./a b.md"
    assert cli.main(["claim_release", "--name", legacy, "--owner", "A"]) == 0
    canonical = canonical_claim_name(legacy, base=os.getcwd())
    assert calls == [("DELETE", claim_release_path(canonical, "A")),
                     ("DELETE", claim_release_path(legacy, "A"))]


def test_cli_release_stops_when_the_canonical_claim_exists(monkeypatch, capsys):
    calls = []

    def fake_call(method, path, body=None, **kwargs):
        calls.append((method, path))
        return '{"released": true}'

    monkeypatch.setattr(cli, "_call", fake_call)
    assert cli.main(["claim_release", "--name", "file:a.md", "--owner", "A"]) == 0
    assert len(calls) == 1


def test_cli_reports_an_unresolvable_file_key(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cli, "_call", lambda *args, **kwargs: '{"ok": true}')
    monkeypatch.chdir(tmp_path)
    assert cli.main(["claim_acquire", "--name", "file:.", "--owner", "A"]) == 0  # cwd makes it absolute
    capsys.readouterr()
    assert cli.main(["claim_acquire", "--name", "file:", "--owner", "A"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["error"] == "invalid_claim"


# --------------------------------------------------------------------------
# MCP
# --------------------------------------------------------------------------

def test_mcp_requires_an_explicit_absolute_base(monkeypatch):
    monkeypatch.setattr(mcp_server, "_call", no_request)
    assert json.loads(run(mcp_server.claim_acquire("file:a.md", "me")))["error"] == "invalid_claim"
    assert json.loads(run(mcp_server.claim_acquire("file:a.md", "me", base="rel")))["error"] == "invalid_claim"
    assert json.loads(mcp_server.claim_release("file:a.md", "me"))["error"] == "invalid_claim"
    assert json.loads(mcp_server.claim_release("file:a.md", "me", base="rel"))["error"] == "invalid_claim"


def test_mcp_sends_the_canonical_key_with_a_base(monkeypatch, tmp_path):
    sent = []

    def fake_call(method, path, body=None, **kwargs):
        sent.append((method, path, body))
        return '{"ok": true}'

    monkeypatch.setattr(mcp_server, "_call", fake_call)
    run(mcp_server.claim_acquire("file:./a b.md", "me", base=str(tmp_path)))
    expected = canonical_claim_name(f"file:{tmp_path / 'a b.md'}")
    assert sent[0][2]["name"] == expected
