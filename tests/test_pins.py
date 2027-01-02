"""Channel pins (#37): compare-and-swap, ownership, validation, audit events."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import db  # noqa: E402
from app import create_app  # noqa: E402


def board_at(data_dir):
    app = create_app(data_dir)
    client = TestClient(app)
    token = (Path(data_dir) / "token.txt").read_text(encoding="utf-8").strip()
    return client, token


@pytest.fixture()
def board(tmp_path):
    return board_at(tmp_path / "data")


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def post_message(client, token, channel="demo", author="a", body="m"):
    response = client.post(
        "/api/messages",
        json={"channel": channel, "author": author, "body": body},
        headers=auth(token),
    )
    assert response.status_code == 201
    return response.json()


def put_pin(client, token, channel="demo", **body):
    return client.put(f"/api/pins/{channel}", json=body, headers=auth(token))


def pin_events(client, token):
    return client.get("/api/events?type=pin_updated", headers=auth(token)).json()


def test_create_read_and_missing_state(board):
    client, token = board
    missing = client.get("/api/pins/demo", headers=auth(token))
    assert missing.status_code == 404
    assert client.get("/api/pins", headers=auth(token)).json() == []

    created = put_pin(
        client, token, revision=0, owner="alice",
        decisions=[{"text": "use SQLite", "source_message_ids": []}],
        open_items=["pick a retry policy"],
        file_owners={"db.py": "alice"},
    )
    assert created.status_code == 200
    pin = created.json()
    assert pin["revision"] == 1 and pin["owner"] == "alice"
    assert pin["decisions"] == [{"text": "use SQLite", "source_message_ids": []}]
    assert pin["open_items"] == ["pick a retry policy"]
    assert pin["file_owners"] == {"db.py": "alice"}
    assert pin["updated_at"]

    assert client.get("/api/pins/demo", headers=auth(token)).json() == pin
    assert [p["channel"] for p in client.get("/api/pins", headers=auth(token)).json()] == ["demo"]

    # A second create (revision 0) against the existing row loses: the stored
    # revision is already 1, so it gets the fresh revision back.
    stale_create = put_pin(client, token, revision=0, owner="alice")
    assert stale_create.status_code == 409
    assert stale_create.json()["revision"] == 1
    assert stale_create.json()["owner"] == "alice"


def test_compare_and_swap_one_wins_one_409(board):
    client, token = board
    assert put_pin(client, token, revision=0, owner="alice", open_items=["a"]).status_code == 200
    # Two writers read revision 1 and both write against it.
    first = put_pin(client, token, revision=1, owner="alice", open_items=["b"])
    second = put_pin(client, token, revision=1, owner="alice", open_items=["c"])
    assert first.status_code == 200 and first.json()["revision"] == 2
    assert second.status_code == 409
    assert second.json()["revision"] == 2 and second.json()["owner"] == "alice"
    # The stale writer must reread: the pin was not silently overwritten.
    assert client.get("/api/pins/demo", headers=auth(token)).json()["open_items"] == ["b"]
    retried = put_pin(client, token, revision=2, owner="alice", open_items=["c"])
    assert retried.status_code == 200 and retried.json()["revision"] == 3


class _InterleavingConnection:
    """Connection proxy that runs a hook right after the next COMMIT."""

    def __init__(self, conn, after_commit):
        self._conn = conn
        self._after_commit = after_commit

    def execute(self, sql, *args):
        result = self._conn.execute(sql, *args)
        if sql.strip().upper() == "COMMIT" and self._after_commit is not None:
            hook, self._after_commit = self._after_commit, None
            hook()
        return result

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_accepted_update_returns_its_own_revision_not_a_later_writers(tmp_path):
    data_dir = tmp_path / "data"
    board_at(data_dir)  # creates and initialises board.db
    first = db.connect(data_dir / "board.db")
    second = db.connect(data_dir / "board.db")
    try:
        assert db.update_pin(first, "demo", 0, "alice", open_items=["a"])["revision"] == 1
        seen_by_other = []

        def other_writer():
            # A second connection commits between the first write's COMMIT
            # and the point where the first write builds its response.
            pin = db.update_pin(second, "demo", 2, "alice", open_items=["theirs"])
            seen_by_other.append(pin["revision"])

        response = db.update_pin(
            _InterleavingConnection(first, other_writer),
            "demo", 1, "alice", open_items=["mine"],
        )
        # The accepted write reports what it wrote, not the later writer's row.
        assert seen_by_other == [3]
        assert response["revision"] == 2
        assert response["open_items"] == ["mine"]
        # A fresh read does see the later writer.
        assert db.get_pin(second, "demo")["revision"] == 3
        assert db.get_pin(second, "demo")["open_items"] == ["theirs"]
    finally:
        first.close()
        second.close()


def test_writing_without_a_pin_conflicts(board):
    client, token = board
    response = put_pin(client, token, revision=3, owner="alice")
    assert response.status_code == 409
    assert response.json()["revision"] is None


def test_owner_is_required_and_transfer_moves_it(board):
    client, token = board
    put_pin(client, token, revision=0, owner="alice")
    wrong = put_pin(client, token, revision=1, owner="bob")
    assert wrong.status_code == 409
    assert wrong.json()["owner"] == "alice" and wrong.json()["revision"] == 1

    transferred = put_pin(client, token, revision=1, owner="alice", new_owner="bob")
    assert transferred.status_code == 200
    assert transferred.json()["owner"] == "bob" and transferred.json()["revision"] == 2
    # The old owner no longer holds it.
    assert put_pin(client, token, revision=2, owner="alice").status_code == 409
    assert put_pin(client, token, revision=2, owner="bob").status_code == 200


def test_decision_references_must_exist_in_the_same_channel(board):
    client, token = board
    own = post_message(client, token, channel="demo")
    other = post_message(client, token, channel="other")

    ok = put_pin(
        client, token, revision=0, owner="alice",
        decisions=[{"text": "keep it", "source_message_ids": [own["id"]]}],
    )
    assert ok.status_code == 200

    cross = put_pin(
        client, token, revision=1, owner="alice",
        decisions=[{"text": "wrong channel", "source_message_ids": [other["id"]]}],
    )
    assert cross.status_code == 422
    missing = put_pin(
        client, token, revision=1, owner="alice",
        decisions=[{"text": "ghost", "source_message_ids": [9999]}],
    )
    assert missing.status_code == 422


def _state_bytes(open_items):
    return len(json.dumps(
        {"decisions": [], "open_items": open_items, "file_owners": {}},
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8"))


def test_encoded_state_is_capped_at_8_kib(board):
    client, token = board
    # 16 items of the maximum length fit under the 8 KiB cap; one more does not.
    items = ["z" * 500] * 16
    assert _state_bytes(items) <= db.MAX_PIN_BYTES
    assert _state_bytes([*items, "z" * 500]) > db.MAX_PIN_BYTES
    assert put_pin(client, token, revision=0, owner="alice", open_items=items).status_code == 200
    over = put_pin(client, token, revision=1, owner="alice", open_items=[*items, "z" * 500])
    assert over.status_code == 422
    assert "8192" in over.json()["detail"]


def test_channel_length_is_bounded(board):
    client, token = board
    response = put_pin(client, token, channel="x" * 101, revision=0, owner="alice")
    assert response.status_code == 422


def test_restart_persistence(tmp_path):
    data_dir = tmp_path / "data"
    client, token = board_at(data_dir)
    put_pin(client, token, revision=0, owner="alice", open_items=["still open"])
    # A fresh app over the same SQLite file sees the pin.
    restarted, token2 = board_at(data_dir)
    pin = restarted.get("/api/pins/demo", headers=auth(token2)).json()
    assert pin["revision"] == 1 and pin["open_items"] == ["still open"]


def test_channels_are_isolated(board):
    client, token = board
    put_pin(client, token, channel="demo", revision=0, owner="alice", open_items=["d"])
    put_pin(client, token, channel="ops", revision=0, owner="bob", open_items=["o"])
    demo = client.get("/api/pins/demo", headers=auth(token)).json()
    ops = client.get("/api/pins/ops", headers=auth(token)).json()
    assert demo["owner"] == "alice" and demo["revision"] == 1
    assert ops["owner"] == "bob" and ops["open_items"] == ["o"]
    # A write to one channel cannot touch the other.
    put_pin(client, token, channel="demo", revision=1, owner="alice", open_items=["d2"])
    assert client.get("/api/pins/ops", headers=auth(token)).json()["open_items"] == ["o"]


def test_audit_event_per_accepted_update_only(board):
    client, token = board
    put_pin(client, token, revision=0, owner="alice")
    put_pin(client, token, revision=1, owner="alice")
    refused = put_pin(client, token, revision=1, owner="alice")  # stale
    assert refused.status_code == 409

    events = pin_events(client, token)
    assert [json.loads(e["body"])["revision"] for e in events] == [1, 2]
    assert all(e["channel"] == "demo" and e["agent"] == "alice" for e in events)
    assert json.loads(events[1]["body"])["previous_revision"] == 1
    # The rejected write left the pin where it was.
    assert client.get("/api/pins/demo", headers=auth(token)).json()["revision"] == 2


def test_pins_stay_out_of_message_reads(board):
    client, token = board
    put_pin(client, token, revision=0, owner="alice", open_items=["x"])
    assert client.get("/api/messages", headers=auth(token)).json() == []
    assert client.get("/api/history", headers=auth(token)).json()["messages"] == []
