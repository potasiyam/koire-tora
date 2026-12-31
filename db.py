"""SQLite storage for koire-tora.

One file, WAL mode, no daemons. All timestamps for expiries are epoch seconds
(REAL); message timestamps are ISO-8601 UTC strings.
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


class ClaimConflict(Exception):
    """A live claim is held by another owner."""

    def __init__(
        self, message: str, claim: str | None = None, holder: str | None = None,
        remaining_ttl: float | None = None,
    ) -> None:
        super().__init__(message)
        self.claim = claim
        self.holder = holder
        self.remaining_ttl = remaining_ttl


class ClaimNotFound(Exception):
    """No claim with that name exists."""


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# Message/event body cap (design decision 7). The API layer rejects oversized
# bodies before opening a transaction; the triggers installed in _migrate are
# the storage-level backstop for every other writer.
MAX_BODY_BYTES = 65536

# Fixed status vocabulary for agent replies, enforced by CHECK constraints on
# both events and messages (design decision 4).
STATUS_VALUES = ("ACK", "NACK", "DONE", "BLOCKED", "NEEDS_HUMAN")
STATUS_CHECK = "status IS NULL OR status IN ({})".format(
    ", ".join(f"'{value}'" for value in STATUS_VALUES)
)

# Presence TTL used when a row predates the stored ttl_s column.
DEFAULT_PRESENCE_TTL_S = 120.0

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS channels (
    name TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL,
    author TEXT NOT NULL,
    body TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '[]',
    refs TEXT NOT NULL DEFAULT '[]',
    mentions TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_channel_id ON messages(channel, id);
CREATE TABLE IF NOT EXISTS claims (
    name TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    note TEXT,
    acquired_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS presence (
    agent TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    expires_at REAL NOT NULL,
    ttl_s REAL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    agent TEXT NOT NULL,
    type TEXT NOT NULL,
    channel TEXT,
    to_agent TEXT,
    parent_id INTEGER,
    status TEXT CHECK ({STATUS_CHECK}),
    body TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_type_id ON events(type, id);
CREATE INDEX IF NOT EXISTS idx_events_to_agent_id ON events(to_agent, id);
"""


def _migrate(conn: sqlite3.Connection) -> None:
    """Additive migrations, guarded so each runs exactly once.

    Existing boards predate the event log: messages gain nullable ``status``
    and ``client_ref`` columns and a partial unique index. ``messages.author``
    is the agent column, so the idempotency index is on (author, client_ref).
    """
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(messages)")}
    if "status" not in columns:
        conn.execute(
            f"ALTER TABLE messages ADD COLUMN status TEXT CHECK ({STATUS_CHECK})"
        )
    if "client_ref" not in columns:
        conn.execute("ALTER TABLE messages ADD COLUMN client_ref TEXT")
    if "mentions" not in columns:
        # Recipients parsed from the body at write time (#16). Old rows have
        # no recipients, so the default is the correct backfill.
        conn.execute(
            "ALTER TABLE messages ADD COLUMN mentions TEXT NOT NULL DEFAULT '[]'"
        )
    presence_columns = {row["name"] for row in conn.execute("PRAGMA table_info(presence)")}
    if "ttl_s" not in presence_columns:
        # Nullable and unbackfilled: a row from an older board keeps the
        # default TTL for renewal and last-seen math.
        conn.execute("ALTER TABLE presence ADD COLUMN ttl_s REAL")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_author_client_ref"
        " ON messages(author, client_ref) WHERE client_ref IS NOT NULL"
    )
    # Body-cap backstop (design decision 7): a CHECK cannot be added to an
    # existing table by ALTER, so use BEFORE INSERT triggers instead. The cap is
    # measured in UTF-8 bytes - length(CAST(NEW.body AS BLOB)) - exactly like the
    # API layer: plain length() counts characters, which would let a multibyte
    # body through at up to 4x the byte cap. The triggers are dropped and
    # recreated so a database migrated by an older build picks up the
    # byte-based definition (CREATE TRIGGER IF NOT EXISTS would keep the old one).
    for table, noun in (("messages", "message"), ("events", "event")):
        guard = "NEW.body IS NOT NULL AND " if table == "events" else ""
        conn.execute(f"DROP TRIGGER IF EXISTS trg_{table}_body_cap")
        conn.execute(
            f"""
            CREATE TRIGGER trg_{table}_body_cap
            BEFORE INSERT ON {table}
            WHEN {guard}length(CAST(NEW.body AS BLOB)) > {MAX_BODY_BYTES}
            BEGIN
                SELECT RAISE(ABORT, '{noun} body exceeds {MAX_BODY_BYTES} bytes');
            END
            """
        )


def init_db(db_path: str | Path) -> Path:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        _migrate(conn)
    finally:
        conn.close()
    return db_path


# --------------------------------------------------------------------------
# messages / channels
# --------------------------------------------------------------------------

def _message_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "channel": row["channel"],
        "author": row["author"],
        "body": row["body"],
        "tags": json.loads(row["tags"] or "[]"),
        "refs": json.loads(row["refs"] or "[]"),
        "mentions": json.loads(row["mentions"] or "[]"),
        "created_at": row["created_at"],
        "status": row["status"],
        "client_ref": row["client_ref"],
    }


def add_message(
    conn: sqlite3.Connection,
    channel: str,
    author: str,
    body: str,
    tags: list[str] | None = None,
    refs: list[str] | None = None,
    status: str | None = None,
    client_ref: str | None = None,
    mentions: list[str] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Store a message and its ``message_posted`` event in one transaction.

    Returns ``(message, created)``. When ``client_ref`` is given and this agent
    already used it, the stored message is returned unchanged with
    ``created=False`` and no second event is written (design decision 6).
    ``BEGIN IMMEDIATE`` serializes the check-and-insert, so a replay racing the
    original cannot duplicate either row.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        if client_ref is not None:
            row = conn.execute(
                "SELECT * FROM messages WHERE author = ? AND client_ref = ?",
                (author, client_ref),
            ).fetchone()
            if row is not None:
                conn.execute("ROLLBACK")
                return _message_row(row), False
        conn.execute(
            "INSERT OR IGNORE INTO channels(name, created_at) VALUES (?, ?)",
            (channel, utcnow_iso()),
        )
        cur = conn.execute(
            "INSERT INTO messages(channel, author, body, tags, refs, mentions, created_at, status, client_ref)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                channel,
                author,
                body,
                json.dumps(tags or []),
                json.dumps(refs or []),
                json.dumps(mentions or []),
                utcnow_iso(),
                status,
                client_ref,
            ),
        )
        msg_id = cur.lastrowid
        record_event(
            conn,
            type="message_posted",
            agent=author,
            channel=channel,
            status=status,
            body=json.dumps({"message_id": msg_id}),
        )
        _renew_presence(conn, author)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
    return _message_row(row), True


def list_messages(
    conn: sqlite3.Connection,
    channel: str | None = None,
    since: int = 0,
    limit: int = 100,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM messages WHERE id > ?"
    params: list[Any] = [since]
    if channel:
        sql += " AND channel = ?"
        params.append(channel)
    sql += " ORDER BY id ASC LIMIT ?"
    params.append(limit)
    return [_message_row(r) for r in conn.execute(sql, params)]


def list_history(
    conn: sqlite3.Connection, channel: str | None = None,
    before: int | None = None, limit: int = 50, archive: bool = False,
) -> dict[str, Any]:
    channel_clause = " WHERE channel = ?" if channel else ""
    channel_args: list[Any] = [channel] if channel else []
    head = conn.execute(
        "SELECT COALESCE(MAX(id), 0) FROM messages" + channel_clause, channel_args
    ).fetchone()[0]
    upper = min(head, before - 1) if before is not None else head
    where = " WHERE id <= ?"
    if channel:
        where += " AND channel = ?"
    args = [upper, *channel_args]
    order = " ORDER BY id DESC LIMIT ?"
    if archive:
        rows = conn.execute(
            "SELECT * FROM messages" + where + order, [*args, limit + 1]
        ).fetchall()
        page = rows[:limit]
        has_more = len(rows) > limit
    else:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        page = conn.execute(
            "SELECT * FROM messages" + where + " AND created_at >= ?" + order,
            [*args, cutoff, limit],
        ).fetchall()
        ids = conn.execute(
            "SELECT id FROM messages" + where + order, [*args, len(page) + 1]
        ).fetchall()
        has_more = len(ids) > len(page)
    result = {
        "messages": [_message_row(r) for r in reversed(page)],
        "has_more": has_more,
        "latest_id": head,
    }
    if not archive and page and ids[len(page) - 1]["id"] != page[-1]["id"]:
        result["archive_from_head"] = True
    return result


def list_channels(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT c.name, c.created_at, COUNT(m.id) AS message_count,
               COALESCE(MAX(m.id), 0) AS last_id
        FROM channels c LEFT JOIN messages m ON m.channel = c.name
        GROUP BY c.name ORDER BY c.name
        """
    )
    return [dict(r) for r in rows]


def list_channel_names(conn: sqlite3.Connection) -> list[dict[str, str]]:
    return [dict(r) for r in conn.execute("SELECT name FROM channels ORDER BY name")]


# --------------------------------------------------------------------------
# events
# --------------------------------------------------------------------------

def record_event(
    conn: sqlite3.Connection,
    type: str,
    agent: str,
    channel: str | None = None,
    to_agent: str | None = None,
    parent_id: int | None = None,
    status: str | None = None,
    body: str | None = None,
) -> int:
    """Append one event inside the caller's transaction.

    Deliberately does not open or commit a transaction: the event must commit
    or roll back together with the state change it describes (design
    decision 1).
    """
    cur = conn.execute(
        "INSERT INTO events(ts, agent, type, channel, to_agent, parent_id, status, body)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (utcnow_iso(), agent, type, channel, to_agent, parent_id, status, body),
    )
    return int(cur.lastrowid)


def list_events(
    conn: sqlite3.Connection,
    since_id: int = 0,
    limit: int = 50,
    type: str | None = None,
    to_agent: str | None = None,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM events WHERE id > ?"
    params: list[Any] = [since_id]
    if type:
        sql += " AND type = ?"
        params.append(type)
    if to_agent:
        sql += " AND to_agent = ?"
        params.append(to_agent)
    sql += " ORDER BY id ASC LIMIT ?"
    params.append(limit)
    return [dict(r) for r in conn.execute(sql, params)]


# --------------------------------------------------------------------------
# claims
# --------------------------------------------------------------------------

def _claim_view(
    name: str,
    owner: str,
    note: str | None,
    acquired_at: float,
    expires_at: float,
    now: float,
) -> dict[str, Any]:
    return {
        "name": name,
        "owner": owner,
        "note": note,
        "acquired_at": acquired_at,
        "expires_at": expires_at,
        "expires_in": max(0.0, round(expires_at - now, 3)),
        "live": expires_at > now,
    }


def _claim_row(row: sqlite3.Row, now: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    return _claim_view(
        row["name"], row["owner"], row["note"], row["acquired_at"], row["expires_at"], now
    )


def acquire_claim(
    conn: sqlite3.Connection,
    name: str,
    owner: str,
    ttl_s: float,
    note: str | None = None,
) -> dict[str, Any]:
    """Atomically acquire (or renew) a claim.

    Raises ClaimConflict when a *live* claim is held by a different owner.
    Expired claims are fair game. The same owner may renew, keeping the
    original acquired_at; a re-acquire by the holder is a renewal even after
    its TTL lapsed (there is nobody else to notify, so no claim_expired).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Read the clock *after* the write lock is held: a busy wait before
        # BEGIN could otherwise make every expiry decision below stale.
        now = time.time()
        row = conn.execute("SELECT * FROM claims WHERE name = ?", (name,)).fetchone()
        if row is not None and row["expires_at"] > now and row["owner"] != owner:
            # A 409 is itself a coordination event. No claim state changes, so
            # commit only the trace and then raise.
            record_event(
                conn,
                type="claim_conflict",
                agent=owner,
                to_agent=row["owner"],
                body=json.dumps({"claim": name, "holder": row["owner"]}),
            )
            # A refused claim is still activity: renew the asking agent's
            # presence in the same transaction, then commit the trace.
            _renew_presence(conn, owner)
            conn.execute("COMMIT")
            raise ClaimConflict(
                f"claim {name!r} is held by {row['owner']!r} until {row['expires_at']:.0f}",
                claim=name,
                holder=row["owner"],
                remaining_ttl=max(0.0, round(row["expires_at"] - now, 3)),
            )
        same_owner = row is not None and row["owner"] == owner
        if row is not None and row["expires_at"] <= now and not same_owner:
            # Expiry is lazy: takeover is the only moment a lapsed claim is
            # observed, so record it here for the old holder. A lapsed claim
            # re-acquired by its own holder is a renewal, not an expiry.
            record_event(
                conn,
                type="claim_expired",
                agent=row["owner"],
                to_agent=owner,
                body=json.dumps({"claim": name, "holder": row["owner"]}),
            )
        renewed = same_owner
        acquired = row["acquired_at"] if renewed else now
        expires = now + ttl_s
        conn.execute(
            """
            INSERT INTO claims(name, owner, note, acquired_at, expires_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                owner = excluded.owner,
                note = excluded.note,
                acquired_at = excluded.acquired_at,
                expires_at = excluded.expires_at
            """,
            (name, owner, note, acquired, expires),
        )
        record_event(
            conn,
            type="claim_renewed" if renewed else "claim_acquired",
            agent=owner,
            body=json.dumps({"claim": name, "ttl_s": ttl_s}),
        )
        _renew_presence(conn, owner)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    # Answer from the values just committed, not a re-read: between COMMIT and
    # a SELECT another request may have released or taken the claim over, and
    # reporting that row (or None) would be wrong or a 500.
    return _claim_view(name, owner, note, acquired, expires, time.time())


def release_claim(
    conn: sqlite3.Connection, name: str, owner: str | None = None
) -> dict[str, Any]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        # After the lock: a busy wait must not make the returned view stale.
        now = time.time()
        row = conn.execute("SELECT * FROM claims WHERE name = ?", (name,)).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            raise ClaimNotFound(f"no claim named {name!r}")
        if owner is not None and row["owner"] != owner:
            conn.execute("ROLLBACK")
            raise ClaimConflict(f"claim {name!r} is owned by {row['owner']!r}, not {owner!r}")
        record_event(
            conn,
            type="claim_released",
            agent=row["owner"],
            body=json.dumps({"claim": name}),
        )
        conn.execute("DELETE FROM claims WHERE name = ?", (name,))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return _claim_row(row, now)


def list_claims(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    now = time.time()
    rows = conn.execute("SELECT * FROM claims ORDER BY expires_at ASC")
    return [_claim_row(r, now) for r in rows]


# --------------------------------------------------------------------------
# presence
# --------------------------------------------------------------------------

def _renew_presence(conn: sqlite3.Connection, agent: str) -> None:
    """Extend an existing presence row as part of the caller's transaction.

    Board activity keeps working agents visible (#17): a post or claim call
    refreshes the agent's own TTL. Existing rows only - activity never
    announces an agent that has not set presence, because there is no status
    text to show. An expired row is restored with its previous status.
    Writes no event: the caller already records one for its own action.
    """
    conn.execute(
        "UPDATE presence SET expires_at = ? + COALESCE(ttl_s, ?) WHERE agent = ?",
        (time.time(), DEFAULT_PRESENCE_TTL_S, agent),
    )


def set_presence(
    conn: sqlite3.Connection, agent: str, status: str, ttl_s: float
) -> dict[str, Any]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        # After the lock: the expiry must not be shortened by a busy wait.
        expires = time.time() + ttl_s
        conn.execute(
            """
            INSERT INTO presence(agent, status, expires_at, ttl_s) VALUES (?, ?, ?, ?)
            ON CONFLICT(agent) DO UPDATE SET status = excluded.status,
                expires_at = excluded.expires_at, ttl_s = excluded.ttl_s
            """,
            (agent, status, expires, ttl_s),
        )
        record_event(
            conn,
            type="presence_set",
            agent=agent,
            body=json.dumps({"status": status, "ttl_s": ttl_s}),
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {"agent": agent, "status": status, "expires_at": expires}


def list_presence(conn: sqlite3.Connection, recent_s: float = 0) -> list[dict[str, Any]]:
    """Live agents, plus agents expired within the last ``recent_s`` seconds.

    ``last_seen`` is derived as ``expires_at - ttl_s``: every write sets both
    from the same clock, so no second column is needed. A row from a board
    that predates the stored TTL falls back to the default.
    """
    now = time.time()
    horizon = now - recent_s if recent_s > 0 else now
    rows = conn.execute(
        "SELECT * FROM presence WHERE expires_at > ? ORDER BY agent", (horizon,)
    )
    entries = []
    for row in rows:
        ttl = row["ttl_s"] if row["ttl_s"] is not None else DEFAULT_PRESENCE_TTL_S
        last_seen = row["expires_at"] - ttl
        entries.append({
            "agent": row["agent"],
            "status": row["status"],
            "expires_at": row["expires_at"],
            "expires_in": round(row["expires_at"] - now, 3),
            "live": row["expires_at"] > now,
            "last_seen": last_seen,
            # Server-computed age, so a dashboard never mixes its own clock
            # with these epochs (skew would show "last seen expired ago").
            "last_seen_in": round(now - last_seen, 3),
        })
    return entries
