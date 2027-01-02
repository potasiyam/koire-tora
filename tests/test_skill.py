from __future__ import annotations

import asyncio
import re
import shlex
import subprocess
import sys
from pathlib import Path

import cli
import mcp_server

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "koire-tora" / "SKILL.md"


def test_skill_lists_exactly_the_registered_mcp_tools():
    assert SKILL.is_file(), "coordination skill is missing"
    text = SKILL.read_text(encoding="utf-8")
    registered = {tool.name for tool in asyncio.run(mcp_server.mcp.list_tools())}
    tools = set(re.findall(r"`((?:board|claim|presence|agent|cursor|task)_[a-z][a-z_]*)`", text))
    assert tools == registered


def test_each_skill_cli_example_parses():
    text = SKILL.read_text(encoding="utf-8")
    examples = re.findall(r"^\{\{KOIRE_TORA_CLI\}\} (.+)$", text, re.MULTILINE)
    assert examples
    for example in examples:
        cli.build_parser().parse_args(shlex.split(example))


def test_imports_make_no_board_request():
    code = (
        "import socket, urllib.request\n"
        "def no_request(*args, **kwargs): raise AssertionError('request on import')\n"
        "urllib.request.urlopen = socket.create_connection = no_request\n"
        "import board_client, cli, mcp_server\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT, timeout=10,
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_mcp_gives_clients_without_skills_the_no_solo_rule():
    assert "no board traffic for solo work" in (mcp_server.mcp.instructions or "").lower()
