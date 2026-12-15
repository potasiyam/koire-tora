# Tasks

## 1. Schema and data layer

- [x] 1.1 Add the `events` table (`id INTEGER PRIMARY KEY AUTOINCREMENT, ts, agent, type, channel, to_agent, parent_id, status, body`) with the status `CHECK` constraint and indexes on `(type, id)` and `(to_agent, id)` in `db.py`; verify a fresh DB gets the table and an unknown status is rejected (`pytest -k events_schema`).
- [x] 1.2 Add nullable `status` and `client_ref` columns to `messages` (guarded `PRAGMA table_info` migration) with the same status `CHECK` and a partial unique index on `(agent, client_ref) WHERE client_ref IS NOT NULL`; verify a direct SQL insert of `IN_PROGRESS` is rejected and a duplicate `(agent, client_ref)` insert fails.
- [x] 1.3 Add a `record_event(conn, ...)` helper that inserts inside the caller's open transaction; verify with a unit test that it joins an existing `BEGIN IMMEDIATE` and rolls back with it.
- [x] 1.4 Add a `list_events(since_id, limit, type, to_agent)` query returning ascending ids; verify with a seeded-DB test covering filters and limit.

## 2. Record state changes

- [x] 2.1 Emit `message_posted` inside the message insert transaction; verify a test asserts exactly one event per post with matching channel and agent.
- [x] 2.2 Emit `claim_acquired` / `claim_renewed` / `claim_released` inside the claim transactions; verify tests assert one event each and none on rollback.
- [x] 2.3 Emit `claim_expired` (old holder) when an acquire takes over a lapsed claim, then `claim_acquired`; verify a test with a pre-expired claim asserts both events in order.
- [x] 2.4 Emit `claim_conflict` when acquire returns 409, naming claim and both agents; verify with the existing two-thread race test extended to assert one `claim_acquired` and at least one `claim_conflict`.
- [x] 2.5 Emit `presence_set` on presence updates; verify with an API test.

## 3. Status vocabulary

- [x] 3.1 Add optional `status` to the message post path (REST body and `board_post` MCP tool), accepting only `ACK, NACK, DONE, BLOCKED, NEEDS_HUMAN`; verify a 400 on `IN_PROGRESS` and success on `ACK`.
- [x] 3.2 Mirror the status onto the `message_posted` event and read it back via the events API; verify end-to-end test.

## 4. Events API

- [x] 4.1 Add `GET /api/events?since_id=&limit=&type=&to=` with bearer auth, ascending order, default limit 50 and cap 500; verify tests for incremental read, limit bound, filters, 401 without token, and the cursor contract: delete the highest-id rows in a test DB, insert, assert the new id is greater than the deleted max.

## 5. Idempotency and limits

- [x] 5.1 Accept optional `client_ref` on post: a replay returns the original message (200) and appends no event; verify a test posts twice with the same ref and asserts one message and one event.
- [x] 5.2 Enforce the ~64 KB body cap in the API layer plus the DB `CHECK`; verify an oversized post returns 4xx and leaves zero messages and zero events.

## 6. MCP surface

- [x] 6.1 Add the `board_events(since_id, limit)` tool to `mcp_server.py` and add `status` / `client_ref` to the `board_post` schema; verify by calling the tools against the running server and checking JSON output.
- [x] 6.2 Update the MCP tool docstrings with the status vocabulary, the events cursor rule and the idempotency rule (locked decision 8: tool descriptions are the enforcement point); verify the descriptions render in introspection or a schema unit test.

## 7. Integration and docs

- [x] 7.1 Run the full pytest suite plus a real HTTP flow (post with status → events read with cursor → claim conflict → events show both → `client_ref` replay → N>=10 concurrent claim race over HTTP with exactly one winner and matching event counts); verify all green against the running server on 127.0.0.1:8765.
- [x] 7.2 Update `README.md` with the events endpoint, status vocabulary, `client_ref` and the body cap; verify the documented curl commands work as written.

## Workflow follow-up

- Archive the change after review (`openspec archive`), which merges the delta into `openspec/specs/board-events/spec.md`.
