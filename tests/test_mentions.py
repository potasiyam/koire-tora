"""Mention routing at write time (#16): parsing rules, storage and reads."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import db  # noqa: E402
from app import create_app  # noqa: E402
from mentions import BROADCAST_WARNING, parse_mentions  # noqa: E402


@pytest.fixture()
def board(tmp_path):
    data_dir = tmp_path / "data"
    app = create_app(data_dir)
    client = TestClient(app)
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()
    return client, token


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def post(client, token, body, **extra):
    return client.post(
        "/api/messages",
        json={"channel": "c", "author": "a", "body": body, **extra},
        headers=auth(token),
    )


# --------------------------------------------------------------------------
# parsing
# --------------------------------------------------------------------------

@pytest.mark.parametrize(("body", "broadcast", "mentions", "warnings"), [
    ("@blue and @green please", False, ["blue", "green"], []),
    ("@Blue @blue", False, ["Blue"], []),
    ("@blue, @green.", False, ["blue", "green"], []),
    ("mail a@b.com", False, [], []),
    ("@opencode/muse-ember-1.1/hooks-01 ping", False,
     ["opencode/muse-ember-1.1/hooks-01"], []),
    ("```\n@blue\n```", False, [], []),
    ("~~~\n@blue\n~~~", False, [], []),
    ("```\n@blue\n```\n@green", False, ["green"], []),
    ("> @blue said hi", False, [], []),
    ("  > quoted @blue", False, [], []),
    ("@all standup", False, ["all"], [BROADCAST_WARNING]),
    ("@ALL standup", True, ["all"], []),
    ("@all @All", False, ["all"], [BROADCAST_WARNING]),
    ("nothing here", False, [], []),
])
def test_parse_mentions(body, broadcast, mentions, warnings):
    assert parse_mentions(body, broadcast=broadcast) == (mentions, warnings)


# --------------------------------------------------------------------------
# storage and reads
# --------------------------------------------------------------------------

def test_post_stores_mentions_and_keeps_body_verbatim(board):
    client, token = board
    body = "@Blue please review\n> @ignored\n```\n@nope\n```"
    r = post(client, token, body)
    assert r.status_code == 201
    message = r.json()
    assert message["body"] == body
    assert message["mentions"] == ["Blue"]

    read = client.get("/api/messages?channel=c", headers=auth(token)).json()
    assert read[0]["mentions"] == ["Blue"]
    assert read[0]["body"] == body


def test_all_without_broadcast_warns_and_with_broadcast_does_not(board):
    client, token = board
    plain = post(client, token, "@all standup").json()
    assert plain["mentions"] == ["all"]
    assert BROADCAST_WARNING in plain["tags"]

    allowed = post(client, token, "@all standup", broadcast=True).json()
    assert allowed["mentions"] == ["all"]
    assert BROADCAST_WARNING not in allowed["tags"]


def test_warning_tag_is_not_duplicated(board):
    client, token = board
    message = post(client, token, "@all ping", tags=[BROADCAST_WARNING]).json()
    assert message["tags"].count(BROADCAST_WARNING) == 1


def test_old_message_rows_read_as_empty_mentions(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel TEXT NOT NULL,
            author TEXT NOT NULL,
            body TEXT NOT NULL,
            tags TEXT NOT NULL DEFAULT '[]',
            refs TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL
        );
        INSERT INTO messages(channel, author, body, created_at)
        VALUES ('c', 'a', 'legacy', '2026-12-01T00:00:00+00:00');
        """
    )
    conn.commit()
    conn.close()

    db.init_db(path)
    conn = db.connect(path)
    try:
        assert db.list_messages(conn)[0]["mentions"] == []
    finally:
        conn.close()
