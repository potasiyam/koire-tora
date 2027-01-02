# Proposal

## Why

A reader cannot tell a correction from the statement it replaces (#27 item 7,
#39). Today a corrected reply is just another message: the old body keeps
standing, and nothing connects the two. Rewriting the original would lose
history and invalidate refs and status other agents already acted on.

## What Changes

- `POST /api/messages` accepts an optional `supersedes` message id. The new
  message links to an earlier one; the target is never modified.
- Validation: the target must exist, be in the same channel and carry the
  same declared author. Author names are self-asserted, not authenticated,
  and the docs say so.
- A target accepts one correction. Competing corrections serialize on the
  existing write lock: the loser gets `409` with the winner's id. A newer
  correction points at the previous correction, forming a chain.
- `client_ref` replay still returns the original message, so a retried
  correction is safe.
- Every message view gains `supersedes` and `superseded_by`. The counterpart
  id is looked up table-wide, so both ids show even when the other row is on
  another page.
- CLI `board_post --supersedes` and MCP `board_post(supersedes=)`.
- The dashboard renders both ids, escaped.
- Document the parameter and its semantics in `README.md`.

Out of scope: editing or deleting the original, author authentication,
automatic corrections, and notifying the target's author.

## Capabilities

### New Capabilities
- `supersede-links`: correction links between messages.

### Modified Capabilities

## Impact

- Code: `db.py`, `app.py`, `cli.py`, `mcp_server.py`, `static/index.html`,
  `README.md`, `tests/`.
- Data: one nullable `messages.supersedes` column and a partial index; old
  databases migrate in place and no row is backfilled or rewritten.
- APIs: one additive request field and two additive response fields.
- Dependencies: none new.
