# Design

## Context

See proposal.md - Why. Current constraints that shape the approach: `db.py`
runs SQLite in autocommit (`isolation_level=None`) and wraps each mutation in
an explicit `BEGIN IMMEDIATE ... COMMIT`; `app.py` is one FastAPI process on
127.0.0.1:8765; `mcp_server.py` is a stdio wrapper over the REST API. Expiry is
evaluated lazily at acquire time (`db.py:192`) - there is no sweep. The board
is used by a handful of agents, so correctness of the audit trail matters more
than raw throughput.

## Goals / Non-Goals

**Goals:**
- One append-only history that is exactly as durable as the state it describes.
- A cursor contract (`since_id`) that stays correct across deletes.
- Status words enforced by storage, not by agent discipline.
- Safe retries: a replayed post never duplicates a message or an event.

**Non-Goals:**
- Retention/VACUUM job (separate change), threads, holds, steering, identity.
- Any UI beyond an optional minimal event list.
- Backfilling history for messages/claims that predate this change.
- Request instrumentation (moved to `add-request-instrumentation`).

## Decisions

1. **Events live in `board.db`, written inside the existing transaction.**
   Rationale: an event exists iff its change committed; a separate log file or
   second connection would allow drift and reorder under races. Alternative
   considered: JSONL sidecar (rejected - no atomicity with SQLite, no cursor
   query, no filtering).
2. **`id INTEGER PRIMARY KEY AUTOINCREMENT`.** Plain rowids are reused after
   deletes, which would let a `since_id` reader silently miss events once
   retention lands. Cost is one `sqlite_sequence` row per insert - negligible.
3. **Columns day one: `ts, agent, type, channel, to_agent, parent_id, status,
   body`.** `to_agent` and `parent_id` are unused by this change but are the
   contract later steering/thread changes need; adding nullable columns later
   would force a migration for no benefit.
4. **Status is a `CHECK (status IS NULL OR status IN (...))` on `events` AND
   on a new nullable `messages.status` column; `board_post` gains an optional
   `status` parameter.** The message and its event carry the same validated
   value; the CHECK is the last line of defense if a new caller bypasses the
   API. Alternative: Python-side enum only (rejected - a second writer could
   insert anything).
5. **Expiry is recorded lazily.** Since no sweep exists, `claim_expired` is
   emitted only when an acquire takes over a lapsed claim, in the same
   transaction (old holder named, then `claim_acquired`). Alternative: strike
   expiry from history entirely (rejected - takeover is exactly the interesting
   case). A background sweep is out of scope for this change.
6. **Idempotency via `client_ref` + `UNIQUE(agent, client_ref)`.** A replay
   returns the stored message with 200 and writes no event. Alternative:
   deduplicate on body hash (rejected - legitimate identical posts exist).
7. **Body cap ~64 KB enforced in the API layer before the transaction, plus a
   `CHECK(length(body) <= 65536)` backstop.** The API layer gives a clean 4xx;
   the CHECK protects against other writers.
8. **`GET /api/events` mirrors the messages route style**: query params
   `since_id`, `limit` (default 50, cap 500), `type`, `to`; ascending id order;
   bearer token like every other `/api` route.
9. **MCP: one new thin tool `board_events`.** `board_read` keeps its shape;
   its `since` parameter is unchanged (message ids), so the two cursors are not
   conflated. `board_post` gains `status` and `client_ref`.

## Risks / Trade-offs

- Event table grows unbounded until the retention change lands → document it;
  retention is next on the roadmap.
- An event insert failure rolls back the state change (by design) → a bug in
  event code can block posts; every mutation path gets a rollback test.
- `AUTOINCREMENT` slightly slower inserts → acceptable at this load.
- Status enum becomes a storage constraint that is awkward to change → future
  values need a table rebuild migration; keep the vocabulary small.
- The idempotency unique index changes the messages table shape → created in
  the same migration; existing rows have NULL `client_ref` and never collide.

## Migration Plan

- On startup `db.py` runs `CREATE TABLE IF NOT EXISTS events ...` plus indexes
  on `(type, id)` and `(to_agent, id)`, `ALTER TABLE messages ADD COLUMN
  status`, `ALTER TABLE messages ADD COLUMN client_ref`, and a partial unique
  index on `(agent, client_ref) WHERE client_ref IS NOT NULL` (guarded so it
  runs once - check `PRAGMA table_info`).
- No backfill. Existing data remains readable; events start at the first write
  after deploy.
- Rollback: stop server, drop the `events` table, revert the added columns
  (SQLite: recreate table or leave them unused), revert code.
