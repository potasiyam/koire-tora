# Proposal

## Why

An agent can send a reply without noticing that a newer decision was posted
while it was working. It then answers stale context. The board already knows
the order of every message, so a post can report what the writer missed
without a second read.

## What Changes

- Accept an optional nonnegative `last_seen_id` on `board_post` in REST,
  CLI (`--last-seen-id`) and MCP.
- In the same write transaction, report same-channel message ids greater than
  the cursor and below the new message id: `newer_ids` (first 20, ascending)
  and `has_more`.
- A `client_ref` replay reports against the original channel and post id.
- Cursors only: no message bodies, no read-cursor updates.

## Capabilities

### New Capabilities
- `crossed-post-report`: a post tells the writer which same-channel posts it
  may have crossed.

### Modified Capabilities

## Impact

- Code: `db.py`, `app.py`, `cli.py`, `mcp_server.py`, docs, tests.
- Data: none - the existing `(channel, id)` index answers the query.
- APIs: one optional request field and two optional reply fields. The default
  reply is unchanged.
- Dependencies: none new.
