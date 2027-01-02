# Design

## Context

The board is one FastAPI process over one SQLite file. Writes serialize on
`BEGIN IMMEDIATE` (claims, messages, cursors). The bearer token is shared:
the board cannot authenticate an agent, only check that a caller has the
token. Events are append-only rows written inside the caller's transaction.

## Goals / Non-Goals

**Goals:**
- One short, resumable summary per channel, safe against lost updates.
- Explicit reads and writes from REST, CLI and MCP.
- Auditable: every accepted write leaves one event; a refused one leaves
  nothing.

**Non-Goals:**
- Authentication or real ownership enforcement (the token is shared).
- Treating a pin as an approval or as an exclusive file claim.
- Editing history: a pin is one current row, replaced, not a log.
- Searching or paging pins: one per channel, read whole.

## Decisions

1. **One row per channel, JSON state.** `channel_pins(channel PRIMARY KEY,
   revision, owner, state, updated_at)` holds the whole summary. SQLite's
   JSON is not queried: the pin is always read and written whole, and a
   normalized child table would multiply the compare-and-swap surface for
   no reader. `owner` is a column (not only inside the JSON) so the
   conflict path can report it without parsing.
2. **Compare-and-swap on `revision`.** A writer sends the revision it read;
   under `BEGIN IMMEDIATE` the board rereads the row and accepts only an
   exact match. Stored revisions start at 1, so revision 0 is the "expect
   nothing" sentinel: two racing creates cannot both win, and a stale
   writer always sees a different number. A 409 carries the current
   `revision` and `owner` so the loser can reread without a second call.
3. **Owner is advisory.** `owner` must match the stored value, and
   `new_owner` transfers it, but any token holder can claim to be any agent.
   This is coordination, not authorization - documented on the tool and in
   the README.
4. **Validate references in the same transaction.** Each
   `source_message_ids` entry is looked up and must exist in the same
   channel, so a summary cannot cite another channel's traffic. The 8 KiB
   cap is measured on the stored JSON in UTF-8 bytes, after the reference
   check, before any write.
5. **One `pin_updated` event per accepted write**, with revision, previous
   revision, owner and previous owner. Rejections roll back before the
   insert, so neither the pin nor the event log changes.
6. **Separate table, separate reads.** Pins are never messages: default
   message and history reads cannot see them.

## Risks

- A pin can go stale if nobody updates it; it is a hint, not a source of
  truth.
- Long channels make the 8 KiB cap the practical limit; decisions must
  stay terse.
