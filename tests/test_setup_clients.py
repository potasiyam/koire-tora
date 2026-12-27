from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHARED_SKILL = ".agents/skills/koire-tora/SKILL.md"


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    assert importlib.util.find_spec("setup_clients") is not None, "client setup is not implemented"
    import setup_clients

    return setup_clients


def invoke(setup, home, action, client=None, *, apply=True, extra=()):
    return setup.main([
        action, "--home", str(home), *(["--client", client] if client else []),
        *(["--apply"] if apply else []), *extra,
    ])


def test_detection_with_no_client_never_writes(setup, tmp_path, capsys):
    (tmp_path / ".cursor").mkdir()
    (tmp_path / ".codex").mkdir()
    assert invoke(setup, tmp_path, "install") == 0
    assert set(capsys.readouterr().out.split()).issuperset({"cursor", "codex"})
    assert {path.name for path in tmp_path.iterdir()} == {".cursor", ".codex"}
    assert not list((tmp_path / ".cursor").iterdir())
    assert not list((tmp_path / ".codex").iterdir())


@pytest.mark.parametrize(("client", "config", "skill"), [
    ("claude", ".claude.json", ".claude/skills/koire-tora/SKILL.md"),
    ("cursor", ".cursor/mcp.json", SHARED_SKILL),
])
def test_preview_install_repeat_and_remove_json(setup, tmp_path, capsys, monkeypatch,
                                               client, config, skill):
    path = tmp_path / config
    path.parent.mkdir(parents=True, exist_ok=True)
    before = {"keep": True, "mcpServers": {"other": {
        "command": r"C:\Program Files\Other\python.exe", "args": [], "env": {"TOKEN": "other-secret"},
    }}}
    original = json.dumps(before).encode()
    path.write_bytes(original)
    installed = tmp_path / skill
    monkeypatch.setenv("MSGBOARD_TOKEN", "board-secret")

    assert invoke(setup, tmp_path, "install", client, apply=False) == 0
    preview = capsys.readouterr().out
    assert "koire-tora" in preview and "mcp_server.py" in preview
    assert "other-secret" not in preview and "board-secret" not in preview
    assert path.read_bytes() == original and not installed.exists()

    assert invoke(setup, tmp_path, "install", client) == 0
    applied_bytes, applied_skill = path.read_bytes(), installed.read_bytes()
    assert b"board-secret" not in applied_bytes
    parsed = json.loads(applied_bytes)
    entry = parsed["mcpServers"].pop("koire-tora")
    assert parsed == before
    assert entry["command"] == os.path.abspath(sys.executable)
    assert entry["args"] == [str(ROOT / "mcp_server.py")]
    assert b"{{KOIRE_TORA_CLI}}" not in applied_skill and b"cli.py" in applied_skill
    assert invoke(setup, tmp_path, "install", client) == 0
    assert path.read_bytes() == applied_bytes and installed.read_bytes() == applied_skill

    assert invoke(setup, tmp_path, "remove", client, apply=False) == 0
    assert path.read_bytes() == applied_bytes and installed.read_bytes() == applied_skill
    assert invoke(setup, tmp_path, "remove", client) == 0
    assert json.loads(path.read_bytes()) == before and not installed.parent.exists()


@pytest.mark.parametrize("before", [{"other_setting": True}, {"mcpServers": {}}])
def test_json_remove_restores_presence_of_the_servers_registry(setup, tmp_path, before):
    cfg = tmp_path / ".claude.json"
    cfg.write_text(json.dumps(before), encoding="utf-8")
    assert invoke(setup, tmp_path, "install", "claude") == 0
    assert invoke(setup, tmp_path, "remove", "claude") == 0
    assert json.loads(cfg.read_bytes()) == before


def test_toml_round_trip_preserves_original_text_and_shared_skill(setup, tmp_path):
    path = tmp_path / ".codex/config.toml"
    path.parent.mkdir()
    original = (
        "# keep this comment\r\nmodel = 'something'\r\n"
        "[mcp_servers.other]\r\ncommand = 'C:\\Program Files\\Other\\runner.exe'\r\n"
        "# keep the final line without a newline"
    ).encode()
    path.write_bytes(original)
    assert invoke(setup, tmp_path, "install", "codex") == 0
    applied = path.read_bytes()
    assert applied.startswith(original)
    settings = tomllib.loads(applied.decode())
    entry = settings["mcp_servers"].pop("koire-tora")
    assert settings == tomllib.loads(original.decode())
    assert entry["command"] == os.path.abspath(sys.executable)
    assert entry["args"] == [str(ROOT / "mcp_server.py")]
    assert invoke(setup, tmp_path, "install", "codex") == 0
    assert path.read_bytes() == applied

    assert invoke(setup, tmp_path, "install", "cursor") == 0
    skill = tmp_path / SHARED_SKILL
    sibling = skill.with_name("keep.txt")
    sibling.write_text("not ours", encoding="utf-8")
    assert invoke(setup, tmp_path, "remove", "cursor") == 0
    assert skill.is_file()
    assert invoke(setup, tmp_path, "remove", "codex") == 0
    assert path.read_bytes() == original
    assert not skill.exists() and sibling.read_text(encoding="utf-8") == "not ours"


def test_config_target_mode_and_executable_path_survive(setup, tmp_path, monkeypatch):
    target = tmp_path / "real config.json"
    target.write_text("{}", encoding="utf-8")
    target.chmod(0o640)
    mode = stat.S_IMODE(target.stat().st_mode)
    link = tmp_path / ".claude.json"
    try:
        link.symlink_to(target)
    except OSError as exc:
        if sys.platform != "win32" or exc.winerror != 1314:
            raise
        # Windows can deny the symlink privilege; still verify writes go to the resolved target.
        resolve = Path.resolve
        monkeypatch.setattr(Path, "resolve", lambda path, *a, **k: (
            target if path == link else resolve(path, *a, **k)
        ))

    launcher = tmp_path / "venv with spaces" / ("python.exe" if os.name == "nt" else r"python\link")
    launcher.parent.mkdir()
    if os.name != "nt":
        launcher.symlink_to(tmp_path / "other-python")
    monkeypatch.setattr(sys, "executable", str(launcher))
    assert invoke(setup, tmp_path, "install", "claude") == 0
    assert stat.S_IMODE(target.stat().st_mode) == mode
    assert not link.exists() or link.is_symlink()
    assert json.loads(target.read_bytes())["mcpServers"]["koire-tora"]["command"] == str(launcher)


@pytest.mark.parametrize(("client", "config", "contents"), [
    ("claude", ".claude.json", b'{"other":"private-setting",'),
    ("codex", ".codex/config.toml", b"[broken\nsecret = 'private-setting'"),
    ("codex", ".codex/config.toml", b"mcp_servers = {other = {command = 'private-setting'}}"),
])
def test_invalid_or_uneditable_config_only_prints_manual_entry(setup, tmp_path, capsys,
                                                               client, config, contents):
    cfg = tmp_path / config
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_bytes(contents)
    assert invoke(setup, tmp_path, "install", client) == 1
    output = capsys.readouterr().out
    assert "manual" in output.lower() and "mcp_server.py" in output
    assert "private-setting" not in output
    assert cfg.read_bytes() == contents
    assert not (tmp_path / SHARED_SKILL).exists()
    assert not (tmp_path / ".claude/skills").exists()


def test_codex_removal_refuses_to_change_another_setting(setup, tmp_path):
    assert invoke(setup, tmp_path, "install", "codex") == 0
    cfg = tmp_path / ".codex/config.toml"
    existing = cfg.read_text(encoding="utf-8")
    changed = existing.replace(setup.TOML_END, "[unrelated]\nkeep = true\n" + setup.TOML_END)
    assert tomllib.loads(changed)["unrelated"]["keep"]
    cfg.write_bytes(changed.encode())
    assert invoke(setup, tmp_path, "remove", "codex") == 1
    assert cfg.read_bytes() == changed.encode()
    assert (tmp_path / SHARED_SKILL).exists()


def test_entry_for_another_checkout_is_untouched(setup, tmp_path, capsys):
    cfg = tmp_path / ".claude.json"
    text = json.dumps({"mcpServers": {"koire-tora": {
        "command": "python", "args": [str(tmp_path / "another checkout" / "mcp_server.py")],
        "env": {"TOKEN": "private-setting"},
    }}})
    cfg.write_bytes(text.encode())
    for action in ("install", "remove"):
        assert invoke(setup, tmp_path, action, "claude") == 1
        assert cfg.read_bytes() == text.encode()
    assert "another" in capsys.readouterr().out
    assert not (tmp_path / ".claude/skills").exists()


@pytest.mark.parametrize(("client", "variable"), [
    ("claude", "CLAUDE_CONFIG_DIR"), ("codex", "CODEX_HOME"),
])
def test_alternate_client_home_requires_manual_steps(setup, tmp_path, capsys, monkeypatch,
                                                      client, variable):
    monkeypatch.setenv(variable, str(tmp_path / "alternate"))
    assert invoke(setup, tmp_path, "install", client) == 1
    output = capsys.readouterr().out.lower()
    assert "manual" in output and variable.lower() in output
    assert not list(tmp_path.iterdir())


def test_preview_reports_different_existing_skill(setup, tmp_path, capsys):
    skill = tmp_path / SHARED_SKILL
    skill.parent.mkdir(parents=True)
    skill.write_bytes(b"old skill")
    assert invoke(setup, tmp_path, "install", "cursor", apply=False) == 0
    assert "keep customized" in capsys.readouterr().out.lower()
    assert skill.read_bytes() == b"old skill"
    assert not (tmp_path / ".cursor").exists()
    assert invoke(setup, tmp_path, "install", "cursor", extra=("--overwrite-skill",)) == 0
    assert skill.read_bytes() != b"old skill"
    assert b"cli.py" in skill.read_bytes()


def test_preview_matches_the_entry_install_writes(setup, tmp_path, capsys):
    cfg = tmp_path / ".claude.json"
    cfg.write_text("{}", encoding="utf-8")
    assert invoke(setup, tmp_path, "install", "claude", apply=False) == 0
    preview = capsys.readouterr().out
    shown, _ = json.JSONDecoder().raw_decode(preview[preview.index("{"):])
    assert invoke(setup, tmp_path, "install", "claude") == 0
    entry = json.loads(cfg.read_bytes())["mcpServers"]["koire-tora"]
    assert entry == shown["mcpServers"]["koire-tora"]
    assert entry["env"] == {setup.CREATED_REGISTRY: "1"}


def test_reinstall_updates_a_stale_interpreter(setup, tmp_path, capsys):
    cfg = tmp_path / ".cursor/mcp.json"
    cfg.parent.mkdir()
    secret = "FAKE-USER-SECRET"
    cfg.write_text(json.dumps({"mcpServers": {"koire-tora": {
        "command": "/gone/venv/bin/python",
        "args": [str(ROOT / "mcp_server.py")],
        "env": {"MSGBOARD_TOKEN": secret, "KEEP": "1"},
    }}}), encoding="utf-8")
    assert invoke(setup, tmp_path, "install", "cursor", apply=False) == 0
    preview = capsys.readouterr().out
    assert secret not in preview and "<kept>" in preview
    assert invoke(setup, tmp_path, "install", "cursor") == 0
    assert secret not in capsys.readouterr().out
    entry = json.loads(cfg.read_bytes())["mcpServers"]["koire-tora"]
    assert entry["command"] == os.path.abspath(sys.executable)
    assert entry["args"] == [str(ROOT / "mcp_server.py")]
    assert entry["env"] == {"MSGBOARD_TOKEN": secret, "KEEP": "1"}


def test_codex_reinstall_keeps_extra_keys(setup, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(sys, "executable", str(tmp_path / r"venv\python"))
    assert invoke(setup, tmp_path, "install", "codex") == 0
    cfg = tmp_path / ".codex/config.toml"
    text = cfg.read_text(encoding="utf-8")
    stale = text.replace(json.dumps(os.path.abspath(sys.executable), ensure_ascii=False),
                         json.dumps("/gone/python"), 1)
    stale = stale.replace(
        setup.TOML_END,
        'startup_timeout_sec = 42\nenv = {MSGBOARD_TOKEN = "SEKRET"}\n' + setup.TOML_END,
    )
    cfg.write_text(stale, encoding="utf-8")
    parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))["mcp_servers"]["koire-tora"]
    assert parsed["command"] == "/gone/python"
    assert invoke(setup, tmp_path, "install", "codex", apply=False) == 0
    preview = capsys.readouterr().out
    assert "SEKRET" not in preview
    assert "startup_timeout_sec" in preview and "env.MSGBOARD_TOKEN" in preview
    assert invoke(setup, tmp_path, "install", "codex") == 0
    parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))["mcp_servers"]["koire-tora"]
    assert parsed["command"] == os.path.abspath(sys.executable)
    assert parsed["args"] == [str(ROOT / "mcp_server.py")]
    assert parsed["startup_timeout_sec"] == 42
    assert parsed["env"] == {"MSGBOARD_TOKEN": "SEKRET"}
    assert "/gone/python" not in cfg.read_text(encoding="utf-8")


def test_remove_keeps_a_skill_it_did_not_install(setup, tmp_path, capsys):
    skill = tmp_path / SHARED_SKILL
    skill.parent.mkdir(parents=True)
    skill.write_bytes(b"user skill")
    assert invoke(setup, tmp_path, "remove", "cursor") == 0
    assert skill.read_bytes() == b"user skill"
    assert "keep unrecognized" in capsys.readouterr().out


def test_skill_path_inside_the_checkout_is_refused(setup, tmp_path, capsys):
    link = tmp_path / ".agents" / "skills" / "koire-tora"
    link.parent.mkdir(parents=True)
    source = ROOT / "skills" / "koire-tora" / "SKILL.md"
    before = source.read_bytes()
    try:
        link.symlink_to(source.parent)
    except OSError as exc:
        if sys.platform != "win32" or getattr(exc, "winerror", None) != 1314:
            raise
        pytest.skip("symlink privilege is unavailable")
    assert invoke(setup, tmp_path, "install", "cursor") == 1
    assert source.read_bytes() == before
    assert "checkout" in capsys.readouterr().out
    assert not (tmp_path / ".cursor").exists()

    alias = ROOT.parent / ROOT.name.swapcase()
    if alias == ROOT or not alias.exists():
        return
    link.unlink()
    link.symlink_to(alias / "skills" / "koire-tora")
    assert invoke(setup, tmp_path, "install", "cursor") == 1
    assert source.read_bytes() == before


def test_lone_surrogate_in_config_is_left_unchanged(setup, tmp_path, capsys):
    cfg = tmp_path / ".claude.json"
    raw = b'{"history": "\\ud83d"}'
    cfg.write_bytes(raw)
    assert invoke(setup, tmp_path, "install", "claude") == 1
    assert cfg.read_bytes() == raw
    assert "manual" in capsys.readouterr().out.lower()
    assert not (tmp_path / ".claude" / "skills").exists()


def test_setup_refuses_install_without_mcp(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-S", str(ROOT / "setup_clients.py"), "install", "--client", "cursor",
         "--home", str(tmp_path), "--apply"],
        cwd=ROOT, timeout=10, capture_output=True, text=True,
    )
    assert proc.returncode == 1
    assert "cannot import mcp" in proc.stdout
    assert not list(tmp_path.iterdir())
