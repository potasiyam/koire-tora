"""Preview or apply the local koire-tora MCP entry and skill."""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import stat
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
NAME = "koire-tora"
SERVER = ROOT / "mcp_server.py"
CLIENTS = {
    "claude": (".claude.json", ".claude/skills", "CLAUDE_CONFIG_DIR"),
    "cursor": (".cursor/mcp.json", ".agents/skills", None),
    "codex": (".codex/config.toml", ".agents/skills", "CODEX_HOME"),
}
TOML_START = "# BEGIN koire-tora (setup_clients.py)"
TOML_END = "# END koire-tora (setup_clients.py)"
CREATED_REGISTRY = "KOIRE_TORA_SETUP_CREATED_MCP_SERVERS"


def _entry(client):
    entry = {"command": os.path.abspath(sys.executable), "args": [str(SERVER)]}
    if client == "claude":
        entry["type"] = "stdio"
    return entry


def _toml_block(entry, newline):
    dump = lambda value: json.dumps(value, ensure_ascii=False)
    return newline.join(("", TOML_START, f"[mcp_servers.{NAME}]",
                         "command = " + dump(entry["command"]), "args = " + dump(entry["args"]),
                         TOML_END, ""))


def _manual(client, entry, reason):
    print(f"{client}: {reason}. Use the manual MCP entry and copy the skill as described in README.md.")
    if client == "codex":
        print(_toml_block(entry, "\n").strip())
    else:
        print(json.dumps({"mcpServers": {NAME: entry}}, indent=2))
    return 1


def _registry(client, settings):
    key = "mcp_servers" if client == "codex" else "mcpServers"
    servers = settings.get(key, {}) if isinstance(settings, dict) else None
    if not isinstance(servers, dict):
        raise ValueError("the MCP server registry is not an object")
    return servers


def _read(client, path):
    try:
        text = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return "", {}
    settings = tomllib.loads(text) if client == "codex" else json.loads(text)
    _registry(client, settings)
    return text, settings


def _ours(entry):
    args = entry.get("args") if isinstance(entry, dict) else None
    if not isinstance(args, list) or len(args) != 1 or not isinstance(args[0], str):
        return False
    try:
        path = Path(args[0])
        return path.is_absolute() and path.resolve() == SERVER
    except (OSError, ValueError, RuntimeError):
        return False


def _without_toml_entry(settings):
    settings = dict(settings)
    servers = dict(_registry("codex", settings))
    servers.pop(NAME, None)
    if servers:
        settings["mcp_servers"] = servers
    else:
        settings.pop("mcp_servers", None)
    return settings


def _change_toml(text, settings, entry, install):
    if install:
        if TOML_START in text or TOML_END in text:
            raise ValueError("an existing marker needs manual review")
        updated = text + _toml_block(entry, "\r\n" if "\r\n" in text else "\n")
    else:
        lines = text.splitlines()
        pattern = rf"\r?\n{re.escape(TOML_START)}\r?\n.*?\r?\n{re.escape(TOML_END)}\r?\n"
        if lines.count(TOML_START) != 1 or lines.count(TOML_END) != 1:
            raise ValueError("the entry is not in one setup_clients.py block")
        updated, count = re.subn(pattern, "", text, flags=re.DOTALL)
        if count != 1:
            raise ValueError("the setup_clients.py block could not be removed")
    try:
        parsed = tomllib.loads(updated)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError("the proposed TOML does not parse") from exc
    target_ok = (_registry("codex", parsed).get(NAME) == entry if install
                 else NAME not in _registry("codex", parsed))
    if not target_ok or _without_toml_entry(settings) != _without_toml_entry(parsed):
        raise ValueError("the proposed TOML would change another setting")
    return updated


def _change_config(client, text, settings, entry, install):
    servers = _registry(client, settings)
    if NAME in servers and not _ours(servers[NAME]):
        raise ValueError("a koire-tora entry for another checkout is already present")
    current = servers.get(NAME)
    if install and isinstance(current, dict):
        same = current.get("command") == entry["command"] and current.get("args") == entry["args"]
        if same:
            return text
        if client == "codex":
            return _refresh_toml_paths(text, settings, entry)
        refreshed = dict(current)
        refreshed["command"] = entry["command"]
        refreshed["args"] = list(entry["args"])
        servers[NAME] = refreshed
        return json.dumps(settings, indent=2, ensure_ascii=False) + "\n"
    if install == (current is not None):
        return text
    if client == "codex":
        return _change_toml(text, settings, entry, install)
    if install:
        if "mcpServers" not in settings:
            settings["mcpServers"] = servers
            entry = dict(entry, env={CREATED_REGISTRY: "1"})
        servers[NAME] = entry
    else:
        previous = servers.pop(NAME)
        env = previous.get("env")
        if not servers and isinstance(env, dict) and env.get(CREATED_REGISTRY) == "1":
            del settings["mcpServers"]
    return json.dumps(settings, indent=2, ensure_ascii=False) + "\n"


def _replace(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temp = Path(handle.name)
            handle.write(content)
        temp.chmod(mode)
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _shared_needed(home, client):
    other = "codex" if client == "cursor" else "cursor"
    config, _, override = CLIENTS[other]
    if override and override in os.environ:
        return True
    try:
        _, settings = _read(other, home / config)
        return NAME in _registry(other, settings)
    except (OSError, ValueError):
        return True


def _points_into_checkout(path):
    try:
        resolved = path.resolve()
        root = ROOT.resolve()
    except (OSError, RuntimeError):
        return True
    for candidate in (resolved, *resolved.parents):
        try:
            if candidate.exists() and os.path.samefile(candidate, root):
                return True
        except (OSError, RuntimeError):
            return True
    return False


def _refresh_toml_paths(text, settings, entry):
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    if lines.count(TOML_START) != 1 or lines.count(TOML_END) != 1:
        raise ValueError("the entry is not in one setup_clients.py block")
    start, end = lines.index(TOML_START), lines.index(TOML_END)
    if end < start:
        raise ValueError("the entry is not in one setup_clients.py block")
    command = "command = " + json.dumps(entry["command"], ensure_ascii=False)
    args = "args = " + json.dumps(entry["args"], ensure_ascii=False)
    saw_command = saw_args = False
    for index in range(start + 1, end):
        stripped = lines[index].strip()
        if stripped.startswith("command=") or stripped.startswith("command "):
            lines[index] = command
            saw_command = True
        elif stripped.startswith("args=") or stripped.startswith("args "):
            lines[index] = args
            saw_args = True
    if not (saw_command and saw_args):
        raise ValueError("the setup_clients.py block has no command and args to update")
    updated = newline.join(lines)
    if text.endswith(("\n", "\r\n")):
        updated += newline
    try:
        parsed = tomllib.loads(updated)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError("the proposed TOML does not parse") from exc
    expected = dict(_registry("codex", settings)[NAME])
    expected["command"] = entry["command"]
    expected["args"] = list(entry["args"])
    if (_registry("codex", parsed).get(NAME) != expected
            or _without_toml_entry(settings) != _without_toml_entry(parsed)):
        raise ValueError("the proposed TOML would change another setting")
    return updated


def _visible_entry(entry):
    shown = {key: entry[key] for key in ("command", "args", "type") if key in entry}
    env = entry.get("env")
    if isinstance(env, dict) and env:
        visible = {}
        if env.get(CREATED_REGISTRY) == "1":
            visible[CREATED_REGISTRY] = "1"
        for key in env:
            if key != CREATED_REGISTRY:
                visible[key] = "<kept>"
        shown["env"] = visible
    kept = [key for key in entry if key not in {"command", "args", "type", "env"}]
    if kept:
        shown["<kept>"] = kept
    return shown


def _skill_content(entry):
    command = entry["command"]
    script = str(ROOT / "cli.py")
    if os.name == "nt":
        command = command.replace("\\", "/")
        script = script.replace("\\", "/")
    rendered = shlex.join([command, script]).encode("utf-8")
    source = ROOT / "skills" / NAME / "SKILL.md"
    return source.read_bytes().replace(b"{{KOIRE_TORA_CLI}}", rendered)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "remove"))
    parser.add_argument("--client", choices=CLIENTS)
    parser.add_argument("--home", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--overwrite-skill", action="store_true")
    args = parser.parse_args(argv)
    home = args.home if args.home is not None else Path.home()
    if args.client is None:
        detected = [name for name, (path, _, _) in CLIENTS.items()
                    if (home / path).exists() or (home / f".{name}").is_dir()]
        print("Detected clients:", " ".join(detected) if detected else "none")
        return 0

    client = args.client
    config, skills, override = CLIENTS[client]
    entry = _entry(client)
    if override and override in os.environ:
        return _manual(client, entry, f"{override} is set")
    install = args.action == "install"
    if install:
        try:
            import mcp
        except ImportError:
            return _manual(client, entry, "this Python cannot import mcp")

    try:
        path = (home / config).resolve()
        text, settings = _read(client, path)
    except (OSError, ValueError, RuntimeError):
        return _manual(client, entry, f"cannot read or parse {home / config}")
    try:
        updated = _change_config(client, text, settings, entry, install)
    except ValueError as exc:
        return _manual(client, entry, str(exc))

    skill = home / skills / NAME / "SKILL.md"
    if _points_into_checkout(skill):
        return _manual(client, entry, "the skill path points at this checkout")
    try:
        payload = updated.encode("utf-8")
    except UnicodeError:
        return _manual(client, entry, "the config cannot be written as UTF-8")
    try:
        if updated != text:
            print(f"{args.action} {NAME} in {path}")
            if install:
                if client == "codex":
                    print(_toml_block(entry, "\n").strip())
                    server = _registry("codex", tomllib.loads(updated))[NAME]
                    kept = [key for key in server if key not in {"command", "args"}]
                    env = server.get("env")
                    if isinstance(env, dict):
                        kept.extend(f"env.{key}" for key in env)
                    if kept:
                        print("kept keys: " + ", ".join(kept))
                else:
                    shown = _visible_entry(json.loads(updated)["mcpServers"][NAME])
                    print(json.dumps({"mcpServers": {NAME: shown}}, indent=2))
        else:
            print(f"no config change in {path}")

        content = _skill_content(entry)
        skill_exists = skill.exists() or skill.is_symlink()
        if install:
            customized = skill_exists and skill.read_bytes() != content
            change_skill = not skill_exists or (customized and args.overwrite_skill)
            if not skill_exists:
                print(f"install skill at {skill}")
            elif customized and args.overwrite_skill:
                print(f"replace differing skill at {skill}")
            elif customized:
                print(f"keep customized skill at {skill}; pass --overwrite-skill to replace it")
        else:
            owned = skill_exists and skill.read_bytes() == content
            change_skill = owned and (client == "claude" or not _shared_needed(home, client))
            if skill_exists and not owned:
                print(f"keep unrecognized skill at {skill}")
            elif skill_exists:
                print(f"{'remove' if change_skill else 'keep shared'} skill at {skill}")

        if not args.apply:
            print("Preview only; use --apply to make these changes.")
            return 0
        if updated != text:
            _replace(path, payload)
        if change_skill:
            if install:
                _replace(skill, content)
            else:
                skill.unlink()
                if not any(skill.parent.iterdir()):
                    skill.parent.rmdir()
    except OSError:
        print("Could not complete the filesystem changes. Check permissions and rerun.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
