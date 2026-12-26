"""A process exit must leave the board and its audit log in sync."""
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import db


def test_exit_during_event_write_preserves_only_committed_post(tmp_path):
    path = db.init_db(tmp_path / "board.db")
    writer = """
import os
import sys
import db

conn = db.connect(sys.argv[1])
db.add_message(conn, "general", "alice", "committed", client_ref="first")
record = db.record_event

def crash(*args, **kwargs):
    record(*args, **kwargs)
    assert conn.in_transaction
    os._exit(23)

db.record_event = crash
db.add_message(conn, "general", "alice", "interrupted", client_ref="second")
"""
    child = subprocess.run(
        [sys.executable, "-c", writer, str(path)],
        cwd=Path(__file__).resolve().parents[1],
        timeout=20,
    )
    assert child.returncode == 23
    with closing(db.connect(path)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert [m["body"] for m in db.list_messages(conn)] == ["committed"]
        assert len(db.list_events(conn)) == 1
        for key, created in [("first", False), ("second", True)]:
            _, inserted = db.add_message(conn, "general", "alice", "retry", client_ref=key)
            assert inserted is created
        assert len(db.list_messages(conn)) == len(db.list_events(conn)) == 2
