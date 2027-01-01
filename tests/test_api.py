"""pytest suite for koire-tora: CRUD, cursors, claims, TTL, race, auth, UI."""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import db  # noqa: E402
import board_client  # noqa: E402
from app import TOKEN_PLACEHOLDER, create_app  # noqa: E402


@pytest.fixture()
def board(tmp_path):
    data_dir = tmp_path / "data"
    app = create_app(data_dir)
    client = TestClient(app)
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()
    return client, token


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# --------------------------------------------------------------------------
# messages / channels
# --------------------------------------------------------------------------

def test_message_crud_and_channels(board):
    client, token = board
    r = client.post(
        "/api/messages",
        json={"channel": "general", "author": "alice", "body": "hello", "tags": ["t1"]},
        headers=auth(token),
    )
    assert r.status_code == 201
    msg = r.json()
    assert msg["id"] >= 1 and msg["body"] == "hello" and msg["tags"] == ["t1"]
    assert msg["refs"] == [] and msg["created_at"]

    r = client.get("/api/messages?channel=general", headers=auth(token))
    assert r.status_code == 200
    assert [m["id"] for m in r.json()] == [msg["id"]]

    r = client.get("/api/channels", headers=auth(token))
    assert r.status_code == 200
    channels = {c["name"]: c for c in r.json()}
    assert channels["general"]["message_count"] == 1

    # second channel is independent
    client.post(
        "/api/messages",
        json={"channel": "ops", "author": "bob", "body": "ping"},
        headers=auth(token),
    )
    assert len(client.get("/api/messages?channel=ops", headers=auth(token)).json()) == 1
    assert len(client.get("/api/messages?channel=general", headers=auth(token)).json()) == 1


def test_since_cursor_and_limit(board):
    client, token = board
    ids = []
    for i in range(5):
        r = client.post(
            "/api/messages",
            json={"channel": "c", "author": "a", "body": f"m{i}"},
            headers=auth(token),
        )
        ids.append(r.json()["id"])

    r = client.get(f"/api/messages?channel=c&since={ids[1]}", headers=auth(token))
    got = [m["id"] for m in r.json()]
    assert got == ids[2:]

    r = client.get(f"/api/messages?channel=c&since={ids[1]}&limit=2", headers=auth(token))
    assert [m["id"] for m in r.json()] == ids[2:4]

    # since = last id -> empty (cursor is exclusive)
    r = client.get(f"/api/messages?channel=c&since={ids[-1]}", headers=auth(token))
    assert r.json() == []


# --------------------------------------------------------------------------
# claims
# --------------------------------------------------------------------------

def test_claim_conflict_409_and_renew(board):
    client, token = board
    r = client.post("/api/claims", json={"name": "gpu", "owner": "alice", "ttl_s": 60}, headers=auth(token))
    assert r.status_code == 201
    first = r.json()

    r = client.post("/api/claims", json={"name": "gpu", "owner": "bob", "ttl_s": 60}, headers=auth(token))
    assert r.status_code == 409
    assert "alice" in r.json()["detail"]

    # same owner renews, keeps acquired_at
    r = client.post("/api/claims", json={"name": "gpu", "owner": "alice", "ttl_s": 120}, headers=auth(token))
    assert r.status_code == 201
    assert r.json()["acquired_at"] == first["acquired_at"]
    assert r.json()["expires_at"] > first["expires_at"]

    claims = client.get("/api/claims", headers=auth(token)).json()
    assert [c["name"] for c in claims] == ["gpu"]
    assert claims[0]["owner"] == "alice"


def test_claim_ttl_expiry(board):
    client, token = board
    r = client.post("/api/claims", json={"name": "job", "owner": "alice", "ttl_s": 1}, headers=auth(token))
    assert r.status_code == 201

    r = client.post("/api/claims", json={"name": "job", "owner": "bob", "ttl_s": 60}, headers=auth(token))
    assert r.status_code == 409

    time.sleep(1.2)
    r = client.post("/api/claims", json={"name": "job", "owner": "bob", "ttl_s": 60}, headers=auth(token))
    assert r.status_code == 201
    assert r.json()["owner"] == "bob"


def test_claim_release_permissions(board):
    client, token = board
    client.post("/api/claims", json={"name": "deploy", "owner": "alice", "ttl_s": 60}, headers=auth(token))

    r = client.delete("/api/claims/deploy?owner=bob", headers=auth(token))
    assert r.status_code == 409

    r = client.delete("/api/claims/deploy?owner=alice", headers=auth(token))
    assert r.status_code == 200
    assert r.json()["owner"] == "alice"

    r = client.delete("/api/claims/deploy?owner=alice", headers=auth(token))
    assert r.status_code == 404


@pytest.mark.parametrize("name", ["/abs/path/doc.md", "file:~/notes/doc.md", "a//b"])
def test_claim_with_slashes_can_be_released(board, name):
    client, token = board
    acquired = client.post("/api/claims", json={"name": name, "owner": "alice", "ttl_s": 60}, headers=auth(token))
    assert acquired.status_code == 201

    r = client.delete(f"/api/claims/{quote(name, safe='')}?owner=alice", headers=auth(token))
    assert r.status_code == 200
    assert r.json()["name"] == name
    assert client.get("/api/claims", headers=auth(token)).json() == []


def test_slash_claim_owner_mismatch_is_409(board):
    client, token = board
    name = "file:/abs/path/doc.md"
    client.post("/api/claims", json={"name": name, "owner": "alice", "ttl_s": 60}, headers=auth(token))

    r = client.delete(f"/api/claims/{quote(name, safe='')}?owner=bob", headers=auth(token))
    assert r.status_code == 409
    assert client.get("/api/claims", headers=auth(token)).json()[0]["owner"] == "alice"


def test_release_response_does_not_look_like_a_held_claim(board):
    client, token = board
    held = client.post("/api/claims", json={"name": "deploy", "owner": "alice", "ttl_s": 60},
                       headers=auth(token)).json()
    assert held["live"] is True

    released = client.delete("/api/claims/deploy?owner=alice", headers=auth(token)).json()
    assert released["released"] is True
    assert released["live"] is False
    assert released["expires_in"] == 0


def test_two_thread_claim_race_exactly_one_winner(tmp_path):
    db_path = tmp_path / "race.db"
    db.init_db(db_path)
    barrier = threading.Barrier(2)
    results: list[tuple[str, str]] = []
    lock = threading.Lock()

    def worker(owner: str) -> None:
        conn = db.connect(db_path)
        try:
            barrier.wait(timeout=5)
            try:
                db.acquire_claim(conn, "shared", owner, ttl_s=60)
                outcome = "won"
            except db.ClaimConflict:
                outcome = "lost"
        finally:
            conn.close()
        with lock:
            results.append((owner, outcome))

    threads = [threading.Thread(target=worker, args=(o,)) for o in ("alice", "bob")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert len(results) == 2
    winners = [owner for owner, outcome in results if outcome == "won"]
    assert len(winners) == 1
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT owner FROM claims WHERE name = 'shared'").fetchone()
        assert row is not None and row["owner"] == winners[0]
        event_counts = dict(
            conn.execute("SELECT type, COUNT(*) FROM events GROUP BY type").fetchall()
        )
    finally:
        conn.close()

    # 2.4: the winner leaves one acquire event, the loser at least one conflict.
    assert event_counts.get("claim_acquired") == 1
    assert event_counts.get("claim_conflict", 0) >= 1


# --------------------------------------------------------------------------
# presence / auth / UI
# --------------------------------------------------------------------------

def test_presence(board):
    client, token = board
    r = client.put("/api/presence", json={"agent": "hermes", "status": "building", "ttl_s": 60}, headers=auth(token))
    assert r.status_code == 200
    r = client.get("/api/presence", headers=auth(token))
    assert [p["agent"] for p in r.json()] == ["hermes"]
    assert r.json()[0]["status"] == "building"
    assert r.json()[0]["live"] is True and r.json()[0]["last_seen"] <= r.json()[0]["expires_at"]


def presence_row(client, token, agent="worker"):
    rows = [p for p in client.get("/api/presence", headers=auth(token)).json() if p["agent"] == agent]
    return rows[0] if rows else None


def test_post_renews_presence_with_chosen_ttl(board):
    client, token = board
    headers = auth(token)
    client.put("/api/presence", json={"agent": "worker", "status": "building", "ttl_s": 900}, headers=headers)
    before = presence_row(client, token)["expires_at"]
    time.sleep(0.05)
    client.post("/api/messages", json={"channel": "c", "author": "worker", "body": "still here"}, headers=headers)
    after = presence_row(client, token)
    assert after["expires_at"] > before
    assert after["status"] == "building"
    assert after["expires_in"] > 800  # the chosen TTL, not a fixed 120 s
    # Renewal writes no presence_set event: only the initial PUT is recorded.
    events = client.get("/api/events?type=presence_set", headers=headers).json()
    assert [e["agent"] for e in events] == ["worker"] and len(events) == 1


def test_failed_post_rolls_back_presence_renewal(tmp_path):
    path = db.init_db(tmp_path / "board.db")
    conn = db.connect(path)
    try:
        db.set_presence(conn, "worker", "building", 120)
        before = db.list_presence(conn)[0]["expires_at"]
        time.sleep(0.05)
        with pytest.raises(Exception):
            db.add_message(conn, "c", "worker", "x" * (db.MAX_BODY_BYTES + 1))
        assert db.list_presence(conn)[0]["expires_at"] == before
    finally:
        conn.close()


def test_claim_calls_renew_presence(board):
    client, token = board
    headers = auth(token)
    client.put("/api/presence", json={"agent": "worker", "status": "building", "ttl_s": 120}, headers=headers)
    before = presence_row(client, token)["expires_at"]
    time.sleep(0.05)
    client.post("/api/claims", json={"name": "gpu", "owner": "worker", "ttl_s": 60}, headers=headers)
    acquired = presence_row(client, token)["expires_at"]
    assert acquired > before
    time.sleep(0.05)
    client.delete("/api/claims/gpu?owner=worker", headers=headers)
    assert presence_row(client, token)["expires_at"] == acquired  # a release is not activity


def test_human_release_does_not_revive_an_expired_agent(board):
    client, token = board
    headers = auth(token)
    client.post("/api/claims", json={"name": "gpu", "owner": "worker", "ttl_s": 60}, headers=headers)
    client.put("/api/presence", json={"agent": "worker", "status": "building", "ttl_s": 1}, headers=headers)
    time.sleep(1.1)
    assert presence_row(client, token) is None
    assert client.delete("/api/claims/gpu?owner=worker", headers=headers).status_code == 200
    assert presence_row(client, token) is None


def test_recent_presence_rejects_an_unbounded_window(board):
    client, token = board
    assert client.get("/api/presence?recent_s=86401", headers=auth(token)).status_code == 422
    assert client.get("/api/presence?recent_s=86400", headers=auth(token)).status_code == 200


def test_reply_statuses_match_the_board_constraint():
    assert set(board_client.REPLY_STATUSES) == set(db.STATUS_VALUES)


def test_refused_claim_renews_presence(board):
    client, token = board
    headers = auth(token)
    client.post("/api/claims", json={"name": "gpu", "owner": "holder", "ttl_s": 60}, headers=headers)
    client.put("/api/presence", json={"agent": "worker", "status": "waiting", "ttl_s": 120}, headers=headers)
    before = presence_row(client, token)["expires_at"]
    time.sleep(0.05)
    assert client.post("/api/claims", json={"name": "gpu", "owner": "worker", "ttl_s": 60}, headers=headers).status_code == 409
    assert presence_row(client, token)["expires_at"] > before


def test_activity_restores_expired_presence(board):
    client, token = board
    headers = auth(token)
    client.put("/api/presence", json={"agent": "worker", "status": "napping", "ttl_s": 1}, headers=headers)
    time.sleep(1.1)
    assert presence_row(client, token) is None
    client.post("/api/messages", json={"channel": "c", "author": "worker", "body": "back"}, headers=headers)
    row = presence_row(client, token)
    assert row["status"] == "napping" and row["live"] is True


def test_activity_does_not_create_presence(board):
    client, token = board
    client.post("/api/messages", json={"channel": "c", "author": "ghost", "body": "hi"}, headers=auth(token))
    assert presence_row(client, token, "ghost") is None


def test_replayed_post_does_not_renew_presence(board):
    client, token = board
    headers = auth(token)
    client.put("/api/presence", json={"agent": "worker", "status": "building", "ttl_s": 120}, headers=headers)
    client.post("/api/messages", json={"channel": "c", "author": "worker", "body": "one",
                                       "client_ref": "step-1"}, headers=headers)
    before = presence_row(client, token)["expires_at"]
    time.sleep(0.05)
    client.post("/api/messages", json={"channel": "c", "author": "worker", "body": "one",
                                       "client_ref": "step-1"}, headers=headers)
    assert presence_row(client, token)["expires_at"] == before


def test_recent_presence_window(board):
    client, token = board
    headers = auth(token)
    client.put("/api/presence", json={"agent": "worker", "status": "napping", "ttl_s": 1}, headers=headers)
    time.sleep(1.1)
    assert client.get("/api/presence", headers=headers).json() == []
    recent = client.get("/api/presence?recent_s=3600", headers=headers).json()
    assert [p["agent"] for p in recent] == ["worker"]
    assert recent[0]["live"] is False
    assert recent[0]["last_seen"] == recent[0]["expires_at"] - 1
    assert 1 <= recent[0]["last_seen_in"] <= 5  # server-computed age, no browser clock


def test_presence_migration_from_old_board(tmp_path):
    path = tmp_path / "old.db"
    conn = db.connect(path)
    conn.executescript(
        "CREATE TABLE presence (agent TEXT PRIMARY KEY, status TEXT NOT NULL, expires_at REAL NOT NULL);"
        "INSERT INTO presence VALUES ('old', 'still here', 1e12);"
    )
    conn.close()
    db.init_db(path)
    conn = db.connect(path)
    try:
        entries = db.list_presence(conn)
    finally:
        conn.close()
    assert entries[0]["agent"] == "old" and entries[0]["live"] is True
    assert entries[0]["last_seen"] == 1e12 - db.DEFAULT_PRESENCE_TTL_S


def test_token_required_for_api(board):
    client, token = board
    assert client.get("/api/channels").status_code == 401
    assert client.post("/api/messages", json={"channel": "c", "author": "a", "body": "x"}).status_code == 401
    assert client.get("/api/channels", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/api/channels", headers=auth(token)).status_code == 200
    # health endpoint is public
    assert client.get("/healthz").status_code == 200


def test_web_ui_served_with_injected_token(board):
    client, token = board
    r = client.get("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    html = r.text
    for element_id in ("channels", "feed", "claims", "presence", "post-form"):
        assert f'id="{element_id}"' in html
    assert "recent_s=3600" in html
    assert TOKEN_PLACEHOLDER not in html
    assert token in html


def test_mcp_tools_registered():
    import mcp_server

    for name in ("board_post", "board_read", "claim_acquire", "claim_release", "claim_list", "presence_set"):
        assert callable(getattr(mcp_server, name))


# --------------------------------------------------------------------------
# instrumentation
# --------------------------------------------------------------------------

def test_metrics_flush_and_no_db_writes(tmp_path):
    from app import create_app

    data_dir = tmp_path / "data"
    client = TestClient(create_app(data_dir, metrics_window_s=0))
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()

    assert client.get("/api/channels", headers=auth(token)).status_code == 200
    assert client.get("/healthz").status_code == 200

    log = (data_dir / "metrics.log").read_text(encoding="utf-8")
    assert "endpoint=GET /api/channels" in log
    assert "endpoint=GET /healthz" in log
    for field in ("count=", "p50=", "p95="):
        assert field in log

    # Instrumentation must not write to the board database.
    conn = db.connect(data_dir / "board.db")
    try:
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "metrics" not in tables
        for table in ("messages", "claims", "presence", "channels"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    finally:
        conn.close()


def test_claim_conflict_logged(tmp_path):
    from app import create_app

    data_dir = tmp_path / "data"
    client = TestClient(create_app(data_dir))
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()

    client.post("/api/claims", json={"name": "gpu", "owner": "alice", "ttl_s": 60}, headers=auth(token))
    r = client.post("/api/claims", json={"name": "gpu", "owner": "bob", "ttl_s": 60}, headers=auth(token))
    assert r.status_code == 409

    line = (data_dir / "conflicts.log").read_text(encoding="utf-8").strip()
    assert "agent=bob" in line and "claim=gpu" in line and "holder=alice" in line


def test_claim_conflict_log_escapes_control_characters(tmp_path):
    from app import create_app

    data_dir = tmp_path / "data"
    client = TestClient(create_app(data_dir))
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()

    client.post("/api/claims", json={"name": "gpu", "owner": "alice", "ttl_s": 60}, headers=auth(token))
    r = client.post(
        "/api/claims",
        json={"name": "gpu", "owner": "bob\nendpoint=forged", "ttl_s": 60},
        headers=auth(token),
    )
    assert r.status_code == 409

    log = (data_dir / "conflicts.log").read_text(encoding="utf-8")
    assert len(log.splitlines()) == 1  # the newline was escaped, not written
    assert "agent=bob\\x0aendpoint=forged" in log


def test_metrics_log_does_not_echo_unmatched_paths(tmp_path):
    from app import create_app

    data_dir = tmp_path / "data"
    client = TestClient(create_app(data_dir, metrics_window_s=0))
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()

    r = client.get("/api/no-such-route%0Aendpoint=GET%20/forged", headers=auth(token))
    assert r.status_code == 404

    log = (data_dir / "metrics.log").read_text(encoding="utf-8")
    assert "endpoint=GET <unmatched>" in log
    assert "forged" not in log


def test_mcp_board_events_registered_and_board_post_forwards_status(monkeypatch):
    import asyncio

    import mcp_server

    tool_names = {tool.name for tool in asyncio.run(mcp_server.mcp.list_tools())}
    assert {"board_events", "board_post"} <= tool_names

    calls: list[tuple[str, str, dict | None]] = []

    def fake_call(method, path, body=None):
        calls.append((method, path, body))
        return "ok"

    monkeypatch.setattr(mcp_server, "_call", fake_call)

    assert mcp_server.board_post(
        channel="general",
        author="alice",
        body="blocked on review",
        status="BLOCKED",
        client_ref="run-7-step-2",
    ) == "ok"
    method, path, body = calls[-1]
    assert (method, path) == ("POST", "/api/messages")
    assert body["status"] == "BLOCKED" and body["client_ref"] == "run-7-step-2"

    assert mcp_server.board_events(since_id=7, limit=5) == "ok"
    method, path, body = calls[-1]
    assert (method, path) == ("GET", "/api/events?since_id=7&limit=5")


def test_acquire_decides_expiry_with_the_clock_after_the_lock_wait(tmp_path, monkeypatch):
    """A claim that lapses while acquire waits for the write lock is taken over.

    The waiter blocks in BEGIN IMMEDIATE for longer than the holder's TTL; the
    expiry decision must use the time *after* the lock is granted.
    """
    db_path = tmp_path / "clock.db"
    db.init_db(db_path)
    holder = db.connect(db_path)
    clock = [1000.0]
    monkeypatch.setattr(db.time, "time", lambda: clock[0])
    try:
        db.acquire_claim(holder, "job", "alice", ttl_s=5)  # expires at 1005
        holder.execute("BEGIN IMMEDIATE")  # simulate a competing writer

        outcome: list = []

        def worker() -> None:
            conn = db.connect(db_path)  # sqlite connections are thread-bound
            try:
                outcome.append(db.acquire_claim(conn, "job", "bob", ttl_s=60))
            except db.ClaimConflict as exc:  # what a stale clock would produce
                outcome.append(exc)
            finally:
                conn.close()

        thread = threading.Thread(target=worker)
        thread.start()
        time.sleep(0.2)  # let the worker block on the lock
        clock[0] = 1010.0  # the claim lapses while the worker waits
        holder.execute("COMMIT")
        thread.join(timeout=15)
    finally:
        holder.close()

    assert isinstance(outcome[0], dict), outcome
    assert outcome[0]["owner"] == "bob"
