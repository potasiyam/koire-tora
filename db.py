"""SQLite storage for koire-tora.

One file, WAL mode, no daemons. All timestamps for expiries are epoch seconds
(REAL); message timestamps are ISO-8601 UTC strings.
"""
from __future__ import annotations

import json
import secrets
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


class ApprovalNotFound(Exception):
    """No approval (or attempt) with that id exists."""


class ApprovalConflict(Exception):
    """The approval is not in a state where the request may proceed."""


class ApprovalExpired(Exception):
    """The approval's validity window has passed."""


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
CREATE TABLE IF NOT EXISTS approval_credentials (
    credential_id TEXT PRIMARY KEY,
    label TEXT,
    public_key TEXT NOT NULL,
    sign_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_used_at TEXT
);
CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    instance TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    revision TEXT,
    params TEXT NOT NULL DEFAULT '{{}}',
    executor TEXT,
    channel TEXT,
    requested_by TEXT NOT NULL,
    challenge TEXT NOT NULL UNIQUE,
    rp_id TEXT NOT NULL,
    origin TEXT NOT NULL,
    expires_at REAL NOT NULL,
    created_at TEXT NOT NULL,
    approved_at TEXT,
    credential_id TEXT,
    signature TEXT,
    sign_count INTEGER,
    used_at TEXT,
    attempt_id TEXT,
    revoked_at TEXT,
    revoke_reason TEXT,
    revoke_requested_by TEXT
);
CREATE INDEX IF NOT EXISTS idx_approvals_expires ON approvals(expires_at);
-- The single-use guarantee lives here, not in worker code: one attempt row per
-- approval, whatever the caller does.
CREATE TABLE IF NOT EXISTS approval_attempts (
    id TEXT PRIMARY KEY,
    approval_id TEXT NOT NULL REFERENCES approvals(id),
    worker TEXT NOT NULL,
    claim_name TEXT,
    revision TEXT,
    state TEXT NOT NULL CHECK (state IN ('started', 'done', 'failed', 'unknown')),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    note TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_approval_attempts_one
    ON approval_attempts(approval_id);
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
# approvals (#28)
# --------------------------------------------------------------------------
#
# The approval ledger is deliberately separate from claims. A claim says who
# may act *now*; an approval says a human authorized *this* action once, and
# consumption is permanent: claim expiry or a worker crash never restores it.
# Everything below is advisory until the approval surface is isolated from
# the agent-writable workspace - the board performs no side effects itself.

APPROVAL_ATTEMPT_STATES = ("started", "done", "failed", "unknown")

# A revoke is a credential act too: its assertion is signed over this prefix
# plus the approval's own challenge.
REVOKE_CHALLENGE_PREFIX = "revoke."


def revoke_challenge(challenge: str) -> str:
    """The challenge a revoke assertion must be signed over.

    Derived, not stored: the approval challenge already carries a random
    nonce and the board instance id, so the prefixed value is unique per
    approval, is bound to this board, and cannot be replayed as an approve
    (approve expects the bare challenge) or the other way round. Replay of a
    revoke assertion is bounded by the state transition: once revoked, the
    row is revoked and a second revoke is a 409.
    """
    return REVOKE_CHALLENGE_PREFIX + challenge


def _credential_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "credential_id": row["credential_id"],
        "label": row["label"],
        "alg": "ES256",
        "sign_count": row["sign_count"],
        "created_at": row["created_at"],
        "last_used_at": row["last_used_at"],
    }


def _approval_state(row: sqlite3.Row, now: float) -> str:
    if row["revoked_at"] is not None:
        return "revoked"
    if row["used_at"] is not None:
        return "consumed"
    if row["approved_at"] is not None:
        return "expired" if row["expires_at"] <= now else "approved"
    return "expired" if row["expires_at"] <= now else "pending"


def _attempt_view(conn: sqlite3.Connection, row: sqlite3.Row, now: float) -> dict[str, Any]:
    """One attempt, with the derived outcome the stored state cannot know.

    ``started`` plus a claim that is gone or expired reads as ``unknown``:
    nobody can prove the action did or did not run, so it is never retried
    automatically - only a fresh approval allows another attempt.
    """
    display = row["state"]
    if row["state"] == "started" and row["claim_name"]:
        claim = conn.execute(
            "SELECT expires_at FROM claims WHERE name = ?", (row["claim_name"],)
        ).fetchone()
        if claim is None or claim["expires_at"] <= now:
            display = "unknown"
    return {
        "id": row["id"],
        "approval_id": row["approval_id"],
        "worker": row["worker"],
        "claim_name": row["claim_name"],
        "revision": row["revision"],
        "state": row["state"],
        "display_state": display,
        "derived_unknown": display != row["state"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "note": row["note"],
    }


def _approval_view(
    conn: sqlite3.Connection, row: sqlite3.Row, now: float | None = None
) -> dict[str, Any]:
    now = time.time() if now is None else now
    attempts = [
        _attempt_view(conn, attempt, now)
        for attempt in conn.execute(
            "SELECT * FROM approval_attempts WHERE approval_id = ? ORDER BY started_at",
            (row["id"],),
        )
    ]
    return {
        "id": row["id"],
        "state": _approval_state(row, now),
        "instance": row["instance"],
        "action": row["action"],
        "target": row["target"],
        "revision": row["revision"],
        "params": json.loads(row["params"]),
        "executor": row["executor"],
        "channel": row["channel"],
        "requested_by": row["requested_by"],
        "challenge": row["challenge"],
        "revoke_challenge": revoke_challenge(row["challenge"]),
        "rp_id": row["rp_id"],
        "origin": row["origin"],
        "expires_at": row["expires_at"],
        "expires_in": max(0.0, round(row["expires_at"] - now, 3)),
        "created_at": row["created_at"],
        "approved_at": row["approved_at"],
        "credential_id": row["credential_id"],
        "used_at": row["used_at"],
        "attempt_id": row["attempt_id"],
        "revoked_at": row["revoked_at"],
        "revoke_reason": row["revoke_reason"],
        "attempts": attempts,
    }


def enroll_credential(
    conn: sqlite3.Connection,
    credential_id: str,
    public_key: dict[str, str],
    label: str | None = None,
) -> dict[str, Any]:
    """Register an authenticator's public key. Ids are immutable once stored."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM approval_credentials WHERE credential_id = ?", (credential_id,)
        ).fetchone()
        if row is not None:
            raise ApprovalConflict(f"credential {credential_id!r} is already enrolled")
        created = utcnow_iso()
        conn.execute(
            "INSERT INTO approval_credentials(credential_id, label, public_key, sign_count,"
            " created_at) VALUES (?, ?, ?, 0, ?)",
            (credential_id, label, json.dumps(public_key), created),
        )
        record_event(
            conn,
            type="approval_credential_enrolled",
            agent="board",
            body=json.dumps({"credential_id": credential_id, "label": label}),
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    row = conn.execute(
        "SELECT * FROM approval_credentials WHERE credential_id = ?", (credential_id,)
    ).fetchone()
    return _credential_row(row)


def get_credential(conn: sqlite3.Connection, credential_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM approval_credentials WHERE credential_id = ?", (credential_id,)
    ).fetchone()
    if row is None:
        return None
    return {**_credential_row(row), "public_key": json.loads(row["public_key"])}


def list_credentials(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        _credential_row(row)
        for row in conn.execute("SELECT * FROM approval_credentials ORDER BY created_at")
    ]


def create_approval(
    conn: sqlite3.Connection,
    *,
    instance: str,
    action: str,
    target: str,
    revision: str | None,
    params: dict[str, Any],
    executor: str | None,
    channel: str | None,
    requested_by: str,
    challenge: str,
    rp_id: str,
    origin: str,
    ttl_s: float,
) -> dict[str, Any]:
    """Record one immutable approval request and return its preview.

    Every material field is write-once: there is no update path, so an edit
    necessarily means a new approval with a new challenge.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = time.time()
        approval_id = secrets.token_hex(12)
        conn.execute(
            "INSERT INTO approvals(id, instance, action, target, revision, params, executor,"
            " channel, requested_by, challenge, rp_id, origin, expires_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                approval_id, instance, action, target, revision,
                json.dumps(params), executor, channel, requested_by, challenge,
                rp_id, origin, now + ttl_s, utcnow_iso(),
            ),
        )
        record_event(
            conn,
            type="approval_requested",
            agent=requested_by,
            channel=channel,
            body=json.dumps({"approval_id": approval_id, "action": action, "target": target}),
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return get_approval(conn, approval_id)


def get_approval_raw(conn: sqlite3.Connection, approval_id: str) -> sqlite3.Row | None:
    """The stored row, for verification (challenge, origin, RP ID)."""
    return conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()


def get_approval(conn: sqlite3.Connection, approval_id: str) -> dict[str, Any]:
    row = get_approval_raw(conn, approval_id)
    if row is None:
        raise ApprovalNotFound(f"no approval named {approval_id!r}")
    return _approval_view(conn, row)


def list_approvals(
    conn: sqlite3.Connection, state: str | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    """Newest approvals first; ``state`` filters on the derived state."""
    now = time.time()
    views = []
    for row in conn.execute("SELECT * FROM approvals ORDER BY created_at DESC, id"):
        view = _approval_view(conn, row, now)
        if state is None or view["state"] == state:
            views.append(view)
        if len(views) >= limit:
            break
    return views


def approve_approval(
    conn: sqlite3.Connection,
    approval_id: str,
    credential_id: str,
    signature: str,
    sign_count: int,
) -> dict[str, Any]:
    """Record a verified assertion. The caller verifies it first; this is the
    atomic state check that makes a replay a 409, not a second approval."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = time.time()
        row = get_approval_raw(conn, approval_id)
        if row is None:
            raise ApprovalNotFound(f"no approval named {approval_id!r}")
        if row["revoked_at"] is not None:
            raise ApprovalConflict("approval was revoked")
        if row["used_at"] is not None:
            raise ApprovalConflict("approval is already consumed")
        if row["approved_at"] is not None:
            raise ApprovalConflict("approval is already approved")
        if row["expires_at"] <= now:
            raise ApprovalExpired("approval has expired")
        cur = conn.execute(
            "UPDATE approvals SET approved_at = ?, credential_id = ?, signature = ?,"
            " sign_count = ? WHERE id = ? AND approved_at IS NULL AND revoked_at IS NULL",
            (utcnow_iso(), credential_id, signature, sign_count, approval_id),
        )
        if cur.rowcount != 1:
            raise ApprovalConflict("approval is no longer pending")
        # A counter of 0 from a passkey must not erase a stored one.
        conn.execute(
            "UPDATE approval_credentials SET sign_count = MAX(sign_count, ?),"
            " last_used_at = ? WHERE credential_id = ?",
            (sign_count, utcnow_iso(), credential_id),
        )
        record_event(
            conn,
            type="approval_approved",
            agent=credential_id,
            channel=row["channel"],
            body=json.dumps({"approval_id": approval_id}),
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return get_approval(conn, approval_id)


def revoke_approval(
    conn: sqlite3.Connection,
    approval_id: str,
    credential_id: str,
    signature: str,
    sign_count: int,
    reason: str | None = None,
) -> dict[str, Any]:
    """Revoke an unconsumed approval after the caller verified an assertion.

    The caller proves first that ``credential_id`` signed
    ``revoke_challenge(row["challenge"])``; this function is the atomic state
    check, so a revoke and a consume still have exactly one winner.

    An approved approval may only be revoked by the credential that approved
    it. A consumed approval is never revoked: the caller is told execution may
    already have started, and the record stays as it is.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = get_approval_raw(conn, approval_id)
        if row is None:
            raise ApprovalNotFound(f"no approval named {approval_id!r}")
        if row["revoked_at"] is not None:
            raise ApprovalConflict("approval is already revoked")
        if row["used_at"] is not None:
            raise ApprovalConflict(
                "approval was already consumed; execution may have started"
            )
        credential = conn.execute(
            "SELECT * FROM approval_credentials WHERE credential_id = ?", (credential_id,)
        ).fetchone()
        if credential is None:
            raise ApprovalConflict(f"credential {credential_id!r} is not enrolled")
        if row["approved_at"] is not None and row["credential_id"] != credential_id:
            raise ApprovalConflict("only the approving credential may revoke")
        cur = conn.execute(
            "UPDATE approvals SET revoked_at = ?, revoke_reason = ?, revoke_requested_by = ?"
            " WHERE id = ? AND revoked_at IS NULL AND used_at IS NULL",
            (utcnow_iso(), reason, credential_id, approval_id),
        )
        if cur.rowcount != 1:
            raise ApprovalConflict("approval changed state during revoke")
        # Same rule as approve: a passkey that reports 0 never erases a stored
        # counter.
        conn.execute(
            "UPDATE approval_credentials SET sign_count = MAX(sign_count, ?),"
            " last_used_at = ? WHERE credential_id = ?",
            (sign_count, utcnow_iso(), credential_id),
        )
        record_event(
            conn,
            type="approval_revoked",
            agent=credential_id,
            channel=row["channel"],
            body=json.dumps(
                {
                    "approval_id": approval_id,
                    "reason": reason,
                    "sign_count": sign_count,
                    "signature": signature,
                }
            ),
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return get_approval(conn, approval_id)


def consume_approval(
    conn: sqlite3.Connection,
    approval_id: str,
    *,
    worker: str,
    claim_name: str | None = None,
    revision: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Atomically spend an approval: insert its one attempt and mark it used.

    Both rows commit together, so a crash cannot leave a spent approval
    without an attempt row (or the reverse). The worker's claim is recorded
    only - a live claim is never required, and its expiry never restores the
    approval.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = time.time()
        row = get_approval_raw(conn, approval_id)
        if row is None:
            raise ApprovalNotFound(f"no approval named {approval_id!r}")
        if row["revoked_at"] is not None:
            raise ApprovalConflict("approval was revoked")
        if row["approved_at"] is None:
            raise ApprovalConflict("approval is not approved")
        if row["used_at"] is not None:
            raise ApprovalConflict(
                f"approval is already consumed by attempt {row['attempt_id']}"
            )
        if row["expires_at"] <= now:
            raise ApprovalExpired("approval has expired")
        if row["executor"] is not None and worker != row["executor"]:
            raise ApprovalConflict(
                f"approval is bound to executor {row['executor']!r}, not {worker!r}"
            )
        if row["revision"] is not None and revision != row["revision"]:
            raise ApprovalConflict(
                f"revision {revision!r} does not match the approved revision"
            )
        attempt_id = secrets.token_hex(12)
        conn.execute(
            "INSERT INTO approval_attempts(id, approval_id, worker, claim_name, revision,"
            " state, started_at, note) VALUES (?, ?, ?, ?, ?, 'started', ?, ?)",
            (attempt_id, approval_id, worker, claim_name, revision, utcnow_iso(), note),
        )
        cur = conn.execute(
            "UPDATE approvals SET used_at = ?, attempt_id = ? WHERE id = ? AND used_at IS NULL",
            (utcnow_iso(), attempt_id, approval_id),
        )
        if cur.rowcount != 1:
            raise ApprovalConflict("approval was consumed by another worker")
        record_event(
            conn,
            type="approval_attempt_started",
            agent=worker,
            channel=row["channel"],
            body=json.dumps(
                {"approval_id": approval_id, "attempt_id": attempt_id, "claim": claim_name}
            ),
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return get_approval(conn, approval_id)


def finish_attempt(
    conn: sqlite3.Connection,
    approval_id: str,
    attempt_id: str,
    state: str,
    note: str | None = None,
) -> dict[str, Any]:
    """Record the outcome of a started attempt. One way only: no reopen."""
    if state not in APPROVAL_ATTEMPT_STATES or state == "started":
        raise ValueError(f"state must be one of done, failed, unknown")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM approval_attempts WHERE id = ? AND approval_id = ?",
            (attempt_id, approval_id),
        ).fetchone()
        if row is None:
            raise ApprovalNotFound(f"no attempt {attempt_id!r} for approval {approval_id!r}")
        if row["state"] != "started":
            raise ApprovalConflict(f"attempt is already {row['state']!r}")
        conn.execute(
            "UPDATE approval_attempts SET state = ?, finished_at = ?,"
            " note = COALESCE(?, note) WHERE id = ? AND state = 'started'",
            (state, utcnow_iso(), note, attempt_id),
        )
        record_event(
            conn,
            type="approval_attempt_finished",
            agent=row["worker"],
            body=json.dumps(
                {"approval_id": approval_id, "attempt_id": attempt_id, "state": state}
            ),
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return get_approval(conn, approval_id)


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
