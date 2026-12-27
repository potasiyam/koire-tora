import runpy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import mcp_server
from app import create_app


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
