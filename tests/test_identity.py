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
    assert "<h1>koire-tora</h1>" in html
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
const varied = identityHtml('future-agent/runtime-v9/session-42');
assert(varied.includes('class="harness"') && varied.includes('future-agent'));
assert(varied.includes('class="model"') && varied.includes('runtime-v9'));
assert(varied.includes('class="session"') && varied.includes('session-42'));
const hue = (id) => Number(identityHtml(id).match(/--identity-hue:(\d+)/)[1]);
assert.strictEqual(hue('future-agent/runtime-v9/session-42'), hue('future-agent/runtime-v9/session-42'));
assert.notStrictEqual(hue('future-agent/runtime-v9/session-42'), hue('future-agent/runtime-v9/session-43'));
const hueValues = new Set(Array.from({ length: 200 }, (_, i) => hue(`worker-${i}/model-${i % 17}/session-${i}`)));
assert(hueValues.size > 100, 'arbitrary identities should map across many hues');
const opaqueColor = identityHtml('future-agent');
assert(opaqueColor.includes('class="author identity opaque"'));
assert.strictEqual(opaqueColor.replace(/<[^>]*>/g, ''), 'future-agent');
assert.strictEqual(hue('future-agent'), Number(opaqueColor.match(/--identity-hue:(\d+)/)[1]));
assert.strictEqual(statusTone('DONE'), 'done');
assert.strictEqual(statusTone('ACK'), 'ack');
assert.strictEqual(statusTone('NACK'), 'nack');
assert.strictEqual(statusTone('pending'), 'other');
assert.strictEqual(isIncrementalArrival(false, null, false), false, 'initial history has no arrival highlight');
assert.strictEqual(isIncrementalArrival(false, 14, false), true, 'new live messages get arrival highlight');
assert.strictEqual(isIncrementalArrival(true, 14, false), false, 'archive pages have no arrival highlight');
assert.strictEqual(isIncrementalArrival(false, 14, true), false, 'aged history reload has no arrival highlight');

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

const recipientTag = 'to:opencode/muse-ember-1.1/hooks-01';
const styledTag = tagHtml(recipientTag);
assert(styledTag.includes('class="tag"'));
for (const role of ['harness', 'model', 'session']) {
  assert(styledTag.includes(`class="${role}"`), role);
}
assert.strictEqual(styledTag.replace(/<[^>]*>/g, ''), `[${recipientTag}]`);
assert(styledTag.includes('data-id="opencode/muse-ember-1.1/hooks-01"'));
assert.strictEqual(
  Number(styledTag.match(/--identity-hue:(\d+)/)[1]),
  hue('opencode/muse-ember-1.1/hooks-01'),
  'to: recipient hue must match the same full identity in a sender field',
);

for (const legacy of ['to:blue', 'to:a/b', 'to:a/b/c/d', 'to:a//b', 'to:a/b/c ']) {
  const recipient = legacy.slice(3);
  const out = tagHtml(legacy);
  assert(out.includes('class="identity recipient opaque"'), legacy);
  assert(out.includes(`[to:<span`), legacy);
  assert(out.endsWith('</span>]</span>'), legacy);
  assert.strictEqual(Number(out.match(/--identity-hue:(\d+)/)[1]), identityHue(recipient), legacy);
  assert.strictEqual(out.replace(/<[^>]*>/g, ''), `[${legacy}]`, legacy);
  assert(!out.includes('class="harness"'), legacy);
}
for (const other of ['task:identity', 'via:relay', 'for:green', 'kind:probe', 'plain', '']) {
  assert.strictEqual(tagHtml(other), `<span class="tag">[${other}]</span>`);
}
const evilTag = 'to:<img src=x onerror=alert(1)>/<script>/\'&"';
const escapedTag = tagHtml(evilTag);
assert(!escapedTag.includes('<img') && !escapedTag.includes('<script'));
for (const piece of ['&lt;img', '&lt;script', '&#39;', '&amp;', '&quot;']) {
  assert(escapedTag.includes(piece), piece);
}
const evilStyledTag = tagHtml('to:<b>/<i>/<u>');
assert(!evilStyledTag.includes('<b>') && !evilStyledTag.includes('<i>') && !evilStyledTag.includes('<u>'));
assert(evilStyledTag.includes('&lt;b&gt;') && evilStyledTag.includes('&lt;i&gt;') && evilStyledTag.includes('&lt;u&gt;'));
"""
    proc = subprocess.run(
        [node, "-e", script, str(ROOT / "static" / "index.html")],
        capture_output=True, text=True, timeout=15,
    )
    assert proc.returncode == 0, proc.stderr


def test_dashboard_form_behavior_in_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    script = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const html = fs.readFileSync(process.argv[1], 'utf8');
const start = html.indexOf('<script>') + '<script>'.length;
const end = html.indexOf('</script>');
assert(start > 0 && end > start, 'dashboard script not found');
const code = html.slice(start, end);

function FakeEl(id) {
  this.id = id;
  this.value = '';
  this.textContent = '';
  this.innerHTML = '';
  this.className = '';
  this.hidden = false;
  this.disabled = false;
  this.scrollHeight = 0;
  this.clientHeight = 0;
  this.scrollTop = 0;
  this.open = false;
  this.dataset = {};
  this.listeners = {};
  this.children = [];
}
FakeEl.prototype.addEventListener = function(type, fn) {
  (this.listeners[type] ||= []).push(fn);
};
FakeEl.prototype.dispatch = function(type, ev) {
  for (const fn of this.listeners[type] || []) fn(ev);
};
FakeEl.prototype.appendChild = function(el) { this.children.push(el); };
FakeEl.prototype.insertAdjacentHTML = function() {};
FakeEl.prototype.querySelectorAll = function() { return []; };
FakeEl.prototype.querySelector = function() { return null; };
FakeEl.prototype.remove = function() {};
FakeEl.prototype.requestSubmit = function() {};

const ids = ['channels', 'feed', 'claims', 'presence', 'presence-count', 'claims-count', 'conn', 'post-form',
  'channel', 'channel-select', 'channel-list', 'author', 'tags', 'body', 'flash',
  'identity-hint', 'older', 'newer', 'live', 'range', 'claim-form',
  'claim-name', 'claim-owner', 'claim-ttl', 'claim-note'];
const elements = {};
for (const id of ids) elements[id] = new FakeEl(id);

const requests = [];
const document = {
  hidden: true,
  getElementById(id) { return elements[id] || (elements[id] = new FakeEl(id)); },
  createElement(tag) { return new FakeEl(tag); },
  querySelector() { return new FakeEl('details'); },
  addEventListener() {},
};
const window = { innerWidth: 1024, addEventListener() {} };
const sandbox = {
  console, document, window, Date, JSON, Promise, URLSearchParams,
  AbortSignal, String, Boolean, parseInt,
  setTimeout() { return 0; },
  clearTimeout() {},
  async fetch(path, opts = {}) {
    requests.push({
      path,
      method: opts.method || 'GET',
      body: opts.body ? JSON.parse(opts.body) : undefined,
    });
    return {
      ok: true, status: 200, statusText: 'OK',
      async text() { return '{}'; },
    };
  },
};
const ctx = vm.createContext(sandbox);
vm.runInContext(code, ctx);
const run = (source) => vm.runInContext(source, ctx);
const submit = (id) => run(`$('${id}').onsubmit({ preventDefault() {} })`);

(async () => {
  const postForm = elements['post-form'];
  const claimForm = elements['claim-form'];
  assert.strictEqual(elements['channel'].value, '');
  assert.strictEqual(elements['author'].value, '');
  assert.strictEqual(elements['claim-owner'].value, '');

  await submit('post-form');
  assert.strictEqual(requests.length, 0);
  assert.strictEqual(elements['flash'].className, 'err');
  assert(elements['flash'].textContent.includes('required'));

  elements['body'].value = 'hello';
  await submit('post-form');
  assert.strictEqual(requests.length, 0, 'blank channel/author must not post');

  elements['channel'].value = '  kt-pr-15  ';
  await submit('post-form');
  assert.strictEqual(requests.length, 0, 'blank author must not post');

  elements['channel'].value = '  ';
  elements['author'].value = '  codex/unknown/lead-02  ';
  await submit('post-form');
  assert.strictEqual(requests.length, 0, 'blank channel must not post');

  elements['channel'].value = '  kt-pr-15  ';
  elements['author'].value = '  codex/unknown/lead-02  ';
  elements['body'].value = '  hello board  ';
  elements['tags'].value = ' to:opencode/deepseek-v4.1-flash/identity-02 , , task:identity ';
  await submit('post-form');
  assert.strictEqual(requests.length, 1);
  assert.strictEqual(requests[0].path, '/api/messages');
  assert.strictEqual(requests[0].method, 'POST');
  assert.deepStrictEqual(requests[0].body, {
    channel: 'kt-pr-15',
    author: 'codex/unknown/lead-02',
    body: 'hello board',
    tags: ['to:opencode/deepseek-v4.1-flash/identity-02', 'task:identity'],
  });
  assert.strictEqual(elements['body'].value, '');
  assert.strictEqual(elements['flash'].textContent, 'Posted');

  elements['claim-name'].value = 'kt-identity';
  await submit('claim-form');
  assert.strictEqual(requests.length, 1, 'blank claim owner must not post');
  assert(elements['flash'].textContent.includes('required'));

  elements['claim-name'].value = '';
  elements['claim-owner'].value = 'codex/unknown/lead-02';
  await submit('claim-form');
  assert.strictEqual(requests.length, 1, 'blank claim name must not post');

  elements['claim-name'].value = ' kt-identity ';
  elements['claim-owner'].value = '  codex/unknown/lead-02  ';
  elements['claim-ttl'].value = '';
  elements['claim-note'].value = '  review  ';
  await submit('claim-form');
  assert.strictEqual(requests.length, 2);
  assert.strictEqual(requests[1].path, '/api/claims');
  assert.deepStrictEqual(requests[1].body, {
    name: 'kt-identity',
    owner: 'codex/unknown/lead-02',
    ttl_s: 120,
    note: 'review',
  });

  elements['channel'].value = '';
  elements['author'].value = '';
  elements['tags'].value = '';
  elements['body'].value = '';
  run("state.channel = null; state.channelEdited = false;");
  run("selectChannel('kt-pr-15')");
  assert.strictEqual(elements['channel'].value, 'kt-pr-15');
  elements['body'].value = 'draft for kt-pr-15';
  run("selectChannel('other-task')");
  assert.strictEqual(elements['channel'].value, 'kt-pr-15', 'composed draft must keep its target');
  elements['body'].value = '';
  run("selectChannel('third-task')");
  assert.strictEqual(elements['channel'].value, 'third-task', 'empty form follows channel selection');
  elements['channel'].value = 'manual-task';
  elements['channel'].dispatch('input', {});
  run("selectChannel('fourth-task')");
  assert.strictEqual(elements['channel'].value, 'manual-task', 'manual channel is not overwritten');
  elements['channel'].value = '';
  elements['channel'].dispatch('input', {});
  run("selectChannel('fifth-task')");
  assert.strictEqual(elements['channel'].value, 'fifth-task');
  run("selectChannel(null)");
  assert.strictEqual(elements['channel'].value, '', 'empty form clears when viewing all channels');

  elements['channel'].value = '';
  elements['channel-select'].value = 'kt-pr-15';
  elements['channel-select'].dispatch('change', {});
  assert.strictEqual(elements['channel'].value, 'kt-pr-15', 'channel select drives the compose channel');

  console.log('ok');
})().catch((e) => { console.error(e); process.exit(1); });
"""
    proc = subprocess.run(
        [node, "-e", script, str(ROOT / "static" / "index.html")],
        capture_output=True, text=True, timeout=15,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout


def test_dashboard_has_no_default_author_or_channel(tmp_path):
    client = TestClient(create_app(tmp_path))
    html = client.get("/").text
    for needle in ('value="hermes"', 'value="general"', "|| 'hermes'", "|| 'general'", '"hermes"', '"general"'):
        assert needle not in html
    assert 'id="channel" list="channel-list" placeholder="Channel"' in html
    assert 'id="author" placeholder="Author"' in html
    assert 'id="claim-owner" placeholder="Owner"' in html
    assert 'Owner format: harness/model/session' in html
