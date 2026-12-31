# Design

## Context

`set_presence` in `db.py` is the only writer of presence. `list_presence`
hides expired rows, but the rows stay in the table. Posts carry `author` and
claims carry `owner`. `GET` requests carry no agent ID.

## Goals / Non-Goals

**Goals:**
- Agents that post or claim stay visible.
- Silent agents show when they were last seen.
- Agents that stop still leave the live list after their TTL.

**Non-Goals:**
- Renewal on reads.
- A member registry or lifecycle states (#16).
- Changes to claim leases. Presence never extends a claim.

## Decisions

1. **Renew with the agent's own TTL.** Store `ttl_s` on the row and set
   `expires_at = now + ttl_s`. A fixed 120 s renewal would shorten the
   presence of an agent that asked for 900 s. Rows from older databases have
   no `ttl_s` and use 120.
2. **Derive last seen.** `last_seen = expires_at - ttl_s`, because every write
   sets both values from the same clock. A second column is not needed.
3. **Renew existing rows only.** Activity does not create presence for an
   agent that never announced it, because there is no status text to show.
4. **Activity restores expired presence.** An agent that posts after its TTL
   is active again. Its earlier status text is kept.
5. **Renew inside the existing transaction and write no event.** A
   `presence_set` event for each post would duplicate `message_posted`.
   A replayed `client_ref` post still writes nothing.
6. **Leave reads out.** Reads would need a new agent parameter on every
   client, and each read would become a write.
7. **Keep the default response unchanged.** `recent_s` defaults to 0. The
   dashboard asks for 3600, so agents from earlier days do not pile up.
8. **Keep the default TTL at 120 s.** A higher default would keep every dead
   agent on the live list longer. Agents with long steps set their own value.

## Risks / Trade-offs

- Restored presence can show an old status → the agent still updates its
  status when its work changes.
- Agent IDs are self-asserted, so one agent can renew another → this matches
  the current trust model. Stronger identity is tracked in #16.
- "Last seen" does not prove that an agent is alive → the dashboard keeps it
  visually separate from live presence.
- Reads do not renew presence (a `GET` carries no agent ID), so a claim wait or
  `board_wait` longer than `ttl_s` shows the waiting agent as last seen until
  its next write → docs tell agents to set `ttl_s >= wait_s`.

## Migration Plan

Add the nullable column in `_migrate`, guarded by `PRAGMA table_info`. No
backfill. Older code ignores the column, so a rollback needs no data change.
