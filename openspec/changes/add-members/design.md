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
3. **One-time copy from `presence`.** On init, if `agents` is empty, old
   presence rows are copied (`last_seen = expires_at - ttl_s`, state
   `active`) and the old table is then neither read nor written. It is kept
   for rollback rather than dropped in the same release.
4. **State is explicit; activity is not a state change.** `PUT /api/agents`
   sets `active`, `waiting` or `killed` (CHECK-constrained). A presence
   heartbeat or a post only moves `last_seen`; it never flips a state, so a
   `killed` member stays killed until someone says otherwise.
5. **Expiry is derived, like claims.** `live = last_seen + ttl_s > now`.
   Expired rows stay in the table and are hidden from live lists, or shown
   with `live: false` under `recent_s`, exactly like presence today.
6. **Cursors are a plain key-value projection.** `(agent, channel)` is the
   primary key, `last_id` is the last processed message ID. No TTL and no
   event: it is a convenience that can be rebuilt by rereading, and the
   event log already records the messages.
7. **State changes are events.** `PUT /api/agents` records
   `agent_updated`; `PUT /api/presence` keeps recording `presence_set`, so
   the existing event test stays true.

## Risks / Trade-offs

- Keeping the old `presence` table costs a few bytes and could confuse a
  reader → the migration comment and this design say it is dead.
- A member that dies without a heartbeat stays `active` until its TTL
  expires; `killed` is only as honest as who sets it.
- Cursors are self-asserted like every other ID (shared token).
