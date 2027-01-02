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


class CursorRegression(Exception):
    """A cursor update would move a member's read position backwards."""


class CursorOutOfRange(Exception):
    """A cursor update points past the newest message in its channel."""


# Largest value SQLite's INTEGER (and a Python int binding) accepts. The API
# bounds every id-shaped parameter with it: a larger value raises OverflowError
# deep in the driver, which would surface as a 500.
MAX_INT64 = 2**63 - 1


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

# Member lifecycle (#16). CHECK-constrained in the agents table.
AGENT_STATES = ("active", "waiting", "killed")
AGENT_STATE_CHECK = "state IN ({})".format(", ".join(f"'{s}'" for s in AGENT_STATES))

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
-- Legacy presence store, kept so an older build can still start on this file.
-- Since the members wave, agents is the source of truth and presence is a
-- view over it; _migrate copies these rows into agents once.
CREATE TABLE IF NOT EXISTS presence (
    agent TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    expires_at REAL NOT NULL,
    ttl_s REAL
);
CREATE TABLE IF NOT EXISTS agents (
    agent TEXT PRIMARY KEY,
    harness TEXT NOT NULL,
    model TEXT,
    session TEXT,
    last_seen REAL NOT NULL,
    ttl_s REAL NOT NULL,
    state TEXT NOT NULL CHECK ({AGENT_STATE_CHECK}),
    status TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_agents_identity ON agents(harness, model, session);
CREATE INDEX IF NOT EXISTS idx_agents_last_seen ON agents(last_seen);
CREATE TABLE IF NOT EXISTS cursors (
    agent TEXT NOT NULL,
    channel TEXT NOT NULL,
    last_id INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (agent, channel)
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
-- One current state row per channel (#37): the short summary agents resume
-- from after a long discussion. Revision is the compare-and-swap counter.
CREATE TABLE IF NOT EXISTS channel_pins (
    channel TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    owner TEXT NOT NULL,
    state TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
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
    # Members wave (#16): presence becomes a view over agents. Copy old rows on
    # every init with INSERT OR IGNORE: agents is never deleted from, so a row
    # already copied is untouched, while a row written by an older build after
    # a rollback is picked up again on the next upgrade. The legacy table stays
    # (kept for rollback, never read or written by this build).
    for row in conn.execute("SELECT * FROM presence").fetchall():
        ttl = row["ttl_s"] if row["ttl_s"] is not None else DEFAULT_PRESENCE_TTL_S
        harness, model, session = parse_agent_id(row["agent"])
        conn.execute(
            "INSERT OR IGNORE INTO agents(agent, harness, model, session,"
            " last_seen, ttl_s, state, status) VALUES (?, ?, ?, ?, ?, ?, 'active', ?)",
            (row["agent"], harness, model, session,
             row["expires_at"] - ttl, ttl, row["status"]),
        )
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
    return {**_claim_row(row), "expires_in": 0.0, "live": False, "released": True}


def list_claims(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    now = time.time()
    rows = conn.execute("SELECT * FROM claims ORDER BY expires_at ASC")
    return [_claim_row(r, now) for r in rows]


# --------------------------------------------------------------------------
# members (agents) and presence
# --------------------------------------------------------------------------

def parse_agent_id(agent: str) -> tuple[str, str | None, str | None]:
    """Split ``harness/model/session``; legacy opaque IDs stay whole.

    Three or more parts keep the remainder as the session (a session may
    itself contain ``/``). Two parts give harness and model. One part is a
    legacy opaque ID: the whole value is the harness, with no model or
    session, and it stays valid exactly as given.
    """
    parts = agent.split("/")
    if len(parts) >= 3:
        return parts[0], parts[1], "/".join(parts[2:])
    if len(parts) == 2:
        return parts[0], parts[1], None
    return agent, None, None


def _agent_view(row: sqlite3.Row, now: float) -> dict[str, Any]:
    """One member row with derived expiry, from a single clock reading.

    A ``killed`` member is never live, even before its TTL lapses: the state
    is an explicit statement, not a timeout.
    """
    ttl = row["ttl_s"] if row["ttl_s"] is not None else DEFAULT_PRESENCE_TTL_S
    expires_at = row["last_seen"] + ttl
    return {
        "agent": row["agent"],
        "harness": row["harness"],
        "model": row["model"],
        "session": row["session"],
        "state": row["state"],
        "status": row["status"],
        "last_seen": row["last_seen"],
        "last_seen_in": round(now - row["last_seen"], 3),
        "ttl_s": ttl,
        "expires_at": expires_at,
        "expires_in": round(expires_at - now, 3),
        "live": row["state"] != "killed" and expires_at > now,
    }


def _renew_presence(conn: sqlite3.Connection, agent: str) -> None:
    """Move a member's last-seen time as part of the caller's transaction.

    Board activity keeps working agents visible (#17): a post or claim call
    refreshes the member's own clock. Existing rows only - activity never
    registers an agent that was never seen, because there is no status or
    state to show. The TTL and state are kept: activity is not a lifecycle
    change. Writes no event: the caller already records one for its action.
    """
    conn.execute("UPDATE agents SET last_seen = ? WHERE agent = ?", (time.time(), agent))


def set_presence(
    conn: sqlite3.Connection, agent: str, status: str, ttl_s: float
) -> dict[str, Any]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        # After the lock: the expiry must not be shortened by a busy wait.
        now = time.time()
        harness, model, session = parse_agent_id(agent)
        conn.execute(
            """
            INSERT INTO agents(agent, harness, model, session, last_seen, ttl_s, state, status)
            VALUES (?, ?, ?, ?, ?, ?, 'active', ?)
            ON CONFLICT(agent) DO UPDATE SET last_seen = excluded.last_seen,
                ttl_s = excluded.ttl_s, status = excluded.status
            """,
            (agent, harness, model, session, now, ttl_s, status),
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
    return {"agent": agent, "status": status, "expires_at": now + ttl_s}


def list_agents(conn: sqlite3.Connection, recent_s: float = 0) -> list[dict[str, Any]]:
    """Live members, plus members expired (or killed) within ``recent_s`` seconds.

    Expiry is derived, never stored: ``last_seen + ttl_s > now``. A row from
    a board that predates the stored TTL falls back to the default. A killed
    member is reported only under ``recent_s``, with ``live: false``.
    """
    now = time.time()
    horizon = now - recent_s if recent_s > 0 else now
    rows = conn.execute(
        "SELECT * FROM agents WHERE last_seen + ttl_s > ? ORDER BY agent", (horizon,)
    )
    views = [_agent_view(row, now) for row in rows]
    return views if recent_s > 0 else [view for view in views if view["live"]]


def list_presence(conn: sqlite3.Connection, recent_s: float = 0) -> list[dict[str, Any]]:
    """Presence as a view over members, with the fields the dashboard reads.

    ``last_seen`` is stored by every write, so no second column is needed.
    The free-text status falls back to the lifecycle state when a member was
    registered without one.
    """
    return [
        {
            "agent": member["agent"],
            "status": member["status"] if member["status"] is not None else member["state"],
            "expires_at": member["expires_at"],
            "expires_in": member["expires_in"],
            "live": member["live"],
            "last_seen": member["last_seen"],
            "last_seen_in": member["last_seen_in"],
        }
        for member in list_agents(conn, recent_s)
    ]


def set_agent(
    conn: sqlite3.Connection,
    agent: str,
    state: str | None = None,
    ttl_s: float | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    """Register a member or update the fields that were sent.

    Omitted fields keep their stored value (a new member defaults to state
    ``active``, the default TTL and no status). Every call moves
    ``last_seen`` and records an ``agent_updated`` event.
    """
    if state is not None and state not in AGENT_STATES:
        raise ValueError(f"state must be one of {', '.join(AGENT_STATES)}")
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = time.time()
        harness, model, session = parse_agent_id(agent)
        row = conn.execute("SELECT * FROM agents WHERE agent = ?", (agent,)).fetchone()
        new_state = state if state is not None else (row["state"] if row else "active")
        new_ttl = ttl_s if ttl_s is not None else (
            row["ttl_s"] if row else DEFAULT_PRESENCE_TTL_S
        )
        new_status = status if status is not None else (row["status"] if row else None)
        conn.execute(
            """
            INSERT INTO agents(agent, harness, model, session, last_seen, ttl_s, state, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(agent) DO UPDATE SET harness = excluded.harness,
                model = excluded.model, session = excluded.session,
                last_seen = excluded.last_seen, ttl_s = excluded.ttl_s,
                state = excluded.state, status = excluded.status
            """,
            (agent, harness, model, session, now, new_ttl, new_state, new_status),
        )
        record_event(
            conn,
            type="agent_updated",
            agent=agent,
            body=json.dumps({"state": new_state}),
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    row = conn.execute("SELECT * FROM agents WHERE agent = ?", (agent,)).fetchone()
    return _agent_view(row, time.time())


# --------------------------------------------------------------------------
# read cursors
# --------------------------------------------------------------------------

def _cursor_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "agent": row["agent"],
        "channel": row["channel"],
        "last_id": row["last_id"],
        "updated_at": row["updated_at"],
    }


def get_cursor(conn: sqlite3.Connection, agent: str, channel: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM cursors WHERE agent = ? AND channel = ?", (agent, channel)
    ).fetchone()
    return _cursor_row(row) if row is not None else None


def list_cursors(
    conn: sqlite3.Connection, agent: str | None = None, channel: str | None = None
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM cursors"
    clauses: list[str] = []
    params: list[Any] = []
    if agent is not None:
        clauses.append("agent = ?")
        params.append(agent)
    if channel is not None:
        clauses.append("channel = ?")
        params.append(channel)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY agent, channel"
    return [_cursor_row(row) for row in conn.execute(sql, params)]


def set_cursor(
    conn: sqlite3.Connection, agent: str, channel: str, last_id: int,
    force: bool = False,
) -> dict[str, Any]:
    """Create or move one member's cursor for a channel.

    There is no per-agent identity yet (the token is shared), so the board can
    only guard the cursor against obviously wrong writes: it refuses to move a
    cursor backwards unless ``force`` is set, and refuses an id beyond the
    newest message in the channel (0 when the channel is empty). Each accepted
    write records a ``cursor_updated`` event with the previous value.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM cursors WHERE agent = ? AND channel = ?", (agent, channel)
        ).fetchone()
        head = conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM messages WHERE channel = ?", (channel,)
        ).fetchone()[0]
        if last_id > head:
            conn.execute("ROLLBACK")
            raise CursorOutOfRange(
                f"last_id {last_id} is beyond the newest message ({head}) in channel {channel!r}"
            )
        previous = row["last_id"] if row is not None else None
        if previous is not None and last_id < previous and not force:
            conn.execute("ROLLBACK")
            raise CursorRegression(
                f"last_id would move backwards from {previous} to {last_id}; pass force=true to override"
            )
        conn.execute(
            """
            INSERT INTO cursors(agent, channel, last_id, updated_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(agent, channel) DO UPDATE SET last_id = excluded.last_id,
                updated_at = excluded.updated_at
            """,
            (agent, channel, last_id, utcnow_iso()),
        )
        record_event(
            conn,
            type="cursor_updated",
            agent=agent,
            channel=channel,
            body=json.dumps({"last_id": last_id, "previous": previous}),
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return get_cursor(conn, agent, channel)


# --------------------------------------------------------------------------
# channel pins
# --------------------------------------------------------------------------

# Cap on the encoded pin state (#37). The pin is the short summary an agent
# resumes from, so it is measured in UTF-8 bytes of the stored JSON.
MAX_PIN_BYTES = 8192
MAX_PIN_CHANNEL_LEN = 100


class PinConflict(Exception):
    """A pin write lost the compare-and-swap or declared the wrong owner.

    Carries the current revision and owner so a stale writer can reread
    without a second round-trip. ``revision`` is None when no pin exists.
    """

    def __init__(
        self, message: str, revision: int | None = None, owner: str | None = None
    ) -> None:
        super().__init__(message)
        self.revision = revision
        self.owner = owner


class PinInvalid(ValueError):
    """A pin payload is malformed, references a bad message or is too large."""


def _pin_view(row: sqlite3.Row) -> dict[str, Any]:
    state = json.loads(row["state"])
    return {
        "channel": row["channel"],
        "revision": row["revision"],
        "owner": row["owner"],
        "decisions": state.get("decisions", []),
        "open_items": state.get("open_items", []),
        "file_owners": state.get("file_owners", {}),
        "updated_at": row["updated_at"],
    }


def get_pin(conn: sqlite3.Connection, channel: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM channel_pins WHERE channel = ?", (channel,)
    ).fetchone()
    return _pin_view(row) if row is not None else None


def list_pins(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [_pin_view(row) for row in conn.execute(
        "SELECT * FROM channel_pins ORDER BY channel"
    )]


def _validate_pin_state(
    conn: sqlite3.Connection,
    channel: str,
    decisions: list[dict[str, Any]],
    open_items: list[str],
    file_owners: dict[str, str],
) -> str:
    """Check decision references and the byte cap; return the encoded state.

    Every ``source_message_ids`` entry must name an existing message in this
    same channel: a summary that points at another channel's traffic is
    worse than no summary.
    """
    for decision in decisions:
        for message_id in decision.get("source_message_ids", []):
            row = conn.execute(
                "SELECT channel FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
            if row is None:
                raise PinInvalid(f"decision references missing message {message_id}")
            if row["channel"] != channel:
                raise PinInvalid(
                    f"decision references message {message_id} from channel "
                    f"{row['channel']!r}, not {channel!r}"
                )
    encoded = json.dumps(
        {"decisions": decisions, "open_items": open_items, "file_owners": file_owners},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    size = len(encoded.encode("utf-8"))
    if size > MAX_PIN_BYTES:
        raise PinInvalid(f"pin state is {size} bytes; the cap is {MAX_PIN_BYTES}")
    return encoded


def update_pin(
    conn: sqlite3.Connection,
    channel: str,
    revision: int,
    owner: str,
    decisions: list[dict[str, Any]] | None = None,
    open_items: list[str] | None = None,
    file_owners: dict[str, str] | None = None,
    new_owner: str | None = None,
) -> dict[str, Any]:
    """Create (revision 0) or replace a channel pin with compare-and-swap.

    ``revision`` is the revision the writer read; the write succeeds only if
    the row is still at it (0 also creates the first row). ``owner`` must be
    the row's declared owner: with the shared token this is advisory
    coordination, not authentication. ``new_owner`` transfers ownership to
    another agent in the same accepted write. One ``pin_updated`` event is
    recorded per accepted update; a rejected write changes neither the pin
    nor the event log.
    """
    if not channel or len(channel) > MAX_PIN_CHANNEL_LEN:
        raise PinInvalid(f"channel must be 1-{MAX_PIN_CHANNEL_LEN} characters")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM channel_pins WHERE channel = ?", (channel,)
        ).fetchone()
        if row is None and revision != 0:
            conn.execute("ROLLBACK")
            raise PinConflict(
                f"no pin exists for channel {channel!r} at revision {revision}",
                revision=None,
                owner=None,
            )
        if row is not None and revision != row["revision"]:
            conn.execute("ROLLBACK")
            raise PinConflict(
                f"revision {revision} is stale: channel {channel!r} is at "
                f"revision {row['revision']}",
                revision=row["revision"],
                owner=row["owner"],
            )
        if row is not None and owner != row["owner"]:
            conn.execute("ROLLBACK")
            raise PinConflict(
                f"{owner!r} does not hold channel {channel!r}; its owner is "
                f"{row['owner']!r}",
                revision=row["revision"],
                owner=row["owner"],
            )
        state = _validate_pin_state(
            conn, channel, decisions or [], open_items or [], file_owners or {}
        )
        previous_owner = row["owner"] if row is not None else None
        final_owner = new_owner or owner
        # Stored revisions start at 1: revision 0 is the "expect nothing"
        # sentinel, so two racing creates cannot both win (the loser sees 1).
        new_revision = revision + 1
        conn.execute(
            """
            INSERT INTO channel_pins(channel, revision, owner, state, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(channel) DO UPDATE SET revision = excluded.revision,
                owner = excluded.owner, state = excluded.state,
                updated_at = excluded.updated_at
            """,
            (channel, new_revision, final_owner, state, utcnow_iso()),
        )
        record_event(
            conn,
            type="pin_updated",
            agent=owner,
            channel=channel,
            body=json.dumps({
                "revision": new_revision,
                "previous_revision": None if row is None else revision,
                "owner": final_owner,
                "previous_owner": previous_owner,
            }),
        )
        # Read the accepted row back INSIDE the transaction: after COMMIT a
        # concurrent writer can replace it, and returning their revision and
        # state would hand the caller a CAS token it never wrote.
        result = _pin_view(conn.execute(
            "SELECT * FROM channel_pins WHERE channel = ?", (channel,)
        ).fetchone())
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return result
