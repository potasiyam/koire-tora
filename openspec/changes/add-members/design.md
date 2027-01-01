# Design

## Context

`presence(agent, status, expires_at, ttl_s)` is written by `set_presence` and
renewed by `_renew_presence` on posts and claim calls. `list_presence` derives
`last_seen = expires_at - ttl_s`. The REST surface is `GET/PUT /api/presence`
and the dashboard reads it. Agent IDs are `harness/model/session`, but legacy
opaque IDs (`parent`, `blue`) are valid and must keep working.

## Goals / Non-Goals

**Goals:**
- One member row per agent ID with a lifecycle state.
- Presence as a projection of member rows, same response keys as today.
- Cursors that survive a restart.
- TTL expiry without a background job.

**Non-Goals:**
- Authentication of members (the token is shared).
- Task state machines, mention fan-out, dashboard tabs.
- Deleting members; `killed` is a state, not a delete.

## Decisions

1. **`agents.agent` (the full ID) is the primary key; the triple is parsed.**
   Legacy IDs have no slashes, so a composite key would need placeholder
   parts. `harness/model/session` is parsed from the ID (`a/b/c` -> a, b,
   c; two parts -> harness, model, no session; one part -> harness=ID, no
   model or session) and indexed as a unique triple. A legacy ID keeps
   working exactly as given.
2. **Presence is a projection, not a second store.** `set_presence` upserts
   the member row, `_renew_presence` moves `last_seen`, and `list_presence`
   computes `expires_at = last_seen + ttl_s`, `live`, `last_seen_in` from the
   member row - the same keys the dashboard already consumes.
3. **Copy from `presence` on every init.** Old presence rows are copied with
   `INSERT OR IGNORE` (`last_seen = expires_at - ttl_s`, state `active`) each
   time the database opens; a row already in `agents` is left untouched. That
   makes a rollback safe for rows that were never copied: an older build
   writing a new `presence` row is picked up on the next upgrade. An *update*
   to an already-copied row is not picked up - `INSERT OR IGNORE` never
   refreshes `agents` - which is accepted because the legacy table exists only
   for rollback. The old table is kept rather than dropped in the same release.
4. **State is explicit; activity is not a state change.** `PUT /api/agents`
   sets `active`, `waiting` or `killed` (CHECK-constrained), and every call
   moves `last_seen`. A presence heartbeat or a post only moves `last_seen`;
   it never flips a state, so a `killed` member stays killed until someone
   says otherwise.
5. **Expiry is derived, like claims.** `live = last_seen + ttl_s > now`, and
   a `killed` member is never live regardless of its TTL. Expired rows stay in
   the table and are hidden from live lists, or shown with `live: false` under
   `recent_s`, exactly like presence today.
6. **Cursors are a plain key-value projection with cheap guards.**
   `(agent, channel)` is the primary key, `last_id` is the last processed
   message ID. No TTL. A write is refused when it would move backwards
   (409, unless `force`) or point past the channel's newest message (422,
   head 0 when empty), and each accepted write records `cursor_updated`.
   These are sanity checks, not ownership: see the identity note below.
7. **State changes are events.** `PUT /api/agents` records
   `agent_updated`; `PUT /api/presence` keeps recording `presence_set`, and
   `PUT /api/cursors` records `cursor_updated`, so the existing event test
   stays true.

## Identity

Everything here is self-asserted: one shared bearer token, no per-agent
credential. Any caller can write any member's presence, state or cursor, and
the guards in decision 6 only catch accidental regressions. Per-agent identity
is Phase 3; until then the design documents the limits instead of pretending
to enforce ownership.

## Risks / Trade-offs

- Keeping the old `presence` table costs a few bytes and could confuse a
  reader → the migration comment and this design say it is dead, and the
  per-init copy is the one place that still reads it.
- A member that dies without a heartbeat stays `active` until its TTL
  expires; `killed` is only as honest as who sets it.
- Cursors are self-asserted like every other ID (shared token); the guards
  in decision 6 are sanity checks, not ownership.
