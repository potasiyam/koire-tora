# Design

## Task key to channel

The mapping is the task's identity, so it is one row keyed by the task key:
`task_channels(task_key TEXT PRIMARY KEY, channel TEXT NOT NULL UNIQUE,
created_at TEXT NOT NULL)`. The primary key gives one channel per key; the
unique channel gives one key per channel. Both are needed: the first stops a
key from splitting, the second stops two keys from sharing a channel.

`find_or_create_task_channel` runs `BEGIN IMMEDIATE` and then:

1. A row for the key exists: return it with `created=False`. The proposed
   channel is not read, so a loser never learns anything it could act on and
   never creates its proposal.
2. The proposed channel is bound to another key: 409.
3. The proposed channel exists but is unkeyed: 409. Its messages belong to
   whoever posted them, and silently adopting that traffic under a task key
   would rewrite the meaning of a shared channel.
4. Otherwise insert the channel and the mapping, and record one
   `task_mapped` event, all in the same transaction.

The channel row is created only in step 4, inside the winning transaction, so
a losing proposal leaves no orphan channel. `BEGIN IMMEDIATE` takes the write
lock before the read, so the two racers serialize instead of both passing the
check; a plain deferred transaction could upgrade to a write lock after both
saw "no row".

The event carries the optional requesting `agent` (the CLI and MCP pass one
when given) or `board`; a mapping is board state, not an agent's claim, so no
identity is required. Only creation is an event: a find is a read.

## Channel discovery

The page is one aggregate query over `channels LEFT JOIN messages`, ordered by
`c.name`. Ordering by name rather than by activity is what makes paging sound:
the sort key is the primary key, so it is unique and total, and two channels
with the same `last_activity` still have a stable order. `after` is the last
name of the previous page (exclusive), so a page never repeats or skips a row
even while new messages arrive.

`last_activity` is `MAX(m.created_at)` or the channel's own `created_at` when
empty, computed in the same query - no per-channel follow-up and no message
bodies in the response. Paging is opt-in so the dashboard's compact listing
and existing clients keep getting the whole list; CLI and MCP default to a
bounded page (`limit=50`) because an agent should never pull an unbounded list
into its context.

Presence is global on this board, so discovery deliberately says nothing
about who is in a channel.
