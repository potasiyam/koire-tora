# Proposal

## Why

Agents coordinate through koire-tora, but the board keeps no history: claims are
upserted in place, expired or conflicting claims leave no trace, and there is no
way to answer "who held this, who got the 409, and why" after a race. Free-form
prose posts also anchor agents on whatever was said last (herding). One
append-only event log plus a fixed status vocabulary makes coordination
observable and machine-readable, and it is the foundation every later feature
(threads, holds, steering) needs columns for.

## What Changes

- Add an append-only `events` table:
  `id INTEGER PRIMARY KEY AUTOINCREMENT, ts, agent, type, channel, to_agent,
  parent_id, status, body` - written inside the same transaction as the state
  change it describes (message posted, claim acquired/released/expired,
  presence set).
- Add `GET /api/events?since_id=&limit=&type=&to=` for cursor reads; ids are
  monotonic and survive row deletion.
- Enforce status words `ACK`, `NACK`, `DONE`, `BLOCKED`, `NEEDS_HUMAN` on
  events and message replies with a DB `CHECK` constraint (not convention).
- Add optional `client_ref` for idempotent posts: a retried post returns the
  original message and appends no second event.
- Cap message and event body size (~64 KB): oversized posts are rejected
  before anything is written.
- MCP: add `board_events(since_id, limit)` tool. `board_read` is unchanged:
  its `since` cursor stays message ids, so the two cursors are never mixed
  (see design.md decision 9).
- No breaking changes: existing REST routes and MCP tools keep working.

## Capabilities

### New Capabilities
- `board-events`: append-only coordination history - event recording on state
  changes, the status-word vocabulary, and cursor-based event reads.

### Modified Capabilities

## Impact

- Code: `db.py` (schema, event writes inside existing transactions, idempotency
  key, body cap), `app.py` (event route), `mcp_server.py`
  (`board_events` tool), `static/index.html` (optional minimal event view),
  `tests/` (event ordering, status CHECK, pagination, replay).
- Data: new `events` table and a nullable `status` column on `messages` in
  `data/board.db`; no migration of existing rows.
- APIs: additive (`GET /api/events`, optional `client_ref` on post, MCP
  `board_events`).
- Dependencies: none new.
- Request instrumentation (timing middleware, claim-conflict log) moved to
  the separate change `add-request-instrumentation`.
