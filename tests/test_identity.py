import runpy
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import mcp_server
from app import create_app

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "koire-tora" / "SKILL.md"
README = ROOT / "README.md"


def _delegation_prompt(text: str, marker: str) -> str:
    section = text.split(marker, 1)[1].lstrip("\n")
    lines = []
    for line in section.splitlines():
        if not line.startswith(">"):
            break
        lines.append(line[1:].strip())
    return " ".join(" ".join(lines).split())


def test_dashboard_api_and_mcp_share_the_project_name(tmp_path):
    client = TestClient(create_app(tmp_path))
    html = client.get("/").text
    assert "<title>koire-tora</title>" in html
    assert "<h1>koire-tora " in html
    assert client.get("/openapi.json").json()["info"]["title"] == "koire-tora"
    assert mcp_server.mcp.name == "koire-tora"


@pytest.mark.parametrize("prefix", ["MSGBOARD", "KOIRE_TORA"])
def test_new_settings_take_precedence_without_breaking_existing_clients(tmp_path, monkeypatch, prefix):
    for key in ("URL", "TOKEN", "DATA_DIR"):
        monkeypatch.delenv(f"KOIRE_TORA_{key}", raising=False)
    monkeypatch.setenv("MSGBOARD_URL", "http://localhost:1234")
    monkeypatch.setenv("MSGBOARD_TOKEN", "old")
    monkeypatch.setenv("MSGBOARD_DATA_DIR", str(tmp_path / "old"))
    monkeypatch.setenv(f"{prefix}_URL", "http://localhost:8766/")
    monkeypatch.setenv(f"{prefix}_TOKEN", "selected")
    monkeypatch.setenv(f"{prefix}_DATA_DIR", str(tmp_path / "selected"))
    client = runpy.run_path(str(Path(__file__).resolve().parents[1] / "board_client.py"))
    assert client["BASE_URL"] == "http://localhost:8766"
    assert client["_token"]() == "selected"
    assert create_app().state.data_dir == tmp_path / "selected"


def test_skill_and_readme_share_identity_and_channel_convention():
    skill = SKILL.read_text(encoding="utf-8")
    readme = README.read_text(encoding="utf-8")
    prompt = _delegation_prompt(skill, "## Delegation prompt\n\n")
    assert _delegation_prompt(readme, "delegation:\n\n") == prompt
    assert "harness/model/session" in prompt
    assert "<project>-<task>" in prompt


def test_dashboard_identity_renderer_behavior_in_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    script = r"""
const assert = require('assert');
const fs = require('fs');
const html = fs.readFileSync(process.argv[1], 'utf8');
const start = html.indexOf('function esc(s)');
const end = html.indexOf('async function api');
assert(start >= 0 && end > start, 'identity helpers not found');
eval(html.slice(start, end));

const id = 'opencode/muse-ember-1.1/hooks-01';
const rendered = identityHtml(id);
for (const role of ['harness', 'model', 'session']) {
  assert(rendered.includes(`class="${role}"`), role);
}
assert.strictEqual(rendered.replace(/<[^>]*>/g, ''), id);
assert(rendered.includes('data-id="opencode/muse-ember-1.1/hooks-01"'));

for (const opaque of ['blue', 'parent', 'a/b', 'a/b/c/d', 'a//b', 'a/b/c ']) {
  const out = identityHtml(opaque);
  assert(out.includes('opaque'), opaque);
  assert(!out.includes('class="harness"'), opaque);
  assert.strictEqual(out.replace(/<[^>]*>/g, ''), opaque);
}
assert(identityHtml('codex/unknown/lead-01').includes('class="model"'));

const evil = '<img src=x onerror=alert(1)>/<script>/\'&"';
const escaped = identityHtml(evil);
assert(!escaped.includes('<img') && !escaped.includes('<script'));
for (const piece of ['&lt;img', '&lt;script', '&#39;', '&amp;', '&quot;']) {
  assert(escaped.includes(piece), piece);
}
const evilParts = '<b>/<i>/<u>';
const parts = identityHtml(evilParts);
assert(!parts.includes('<b>') && !parts.includes('<i>') && !parts.includes('<u>'));
assert(parts.includes('&lt;b&gt;') && parts.includes('&lt;i&gt;') && parts.includes('&lt;u&gt;'));
"""
    proc = subprocess.run(
        [node, "-e", script, str(ROOT / "static" / "index.html")],
        capture_output=True, text=True, timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
