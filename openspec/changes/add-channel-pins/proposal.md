# Proposal

## Why

After a long multi-agent discussion, an agent that resumes has to reread the
whole channel to recover what was decided, who owns what and what is still
open. That costs tokens and invites contradictory restarts (#37, parent #27
item 8).

## What Changes

- Add one current pin per channel in SQLite: revision, owner, decisions
  linked to their source message IDs, open items and file owners.
- Cap the encoded state at 8 KiB.
- Expose explicit get and update operations in REST (`GET /api/pins`,
  `GET /api/pins/{channel}`, `PUT /api/pins/{channel}`), the CLI
  (`pin_get`, `pin_update`) and MCP (`pin_get`, `pin_update`).
- Update with compare-and-swap in one transaction: revision 0 creates the
  first row, a stale revision gets 409 with the current revision, and the
  declared owner is required for edits and transfers.
- Record one `pin_updated` event per accepted update.

## Capabilities

### New Capabilities
- `channel-pins`: a revisioned, owner-held summary per channel that agents
  resume from.

### Modified Capabilities
- `board-events`: a new `pin_updated` event type.

## Impact

- Code: `db.py`, `app.py`, `cli.py`, `mcp_server.py`, `README.md`,
  `skills/koire-tora/SKILL.md`, `tests/`.
- Data: one additive table (`channel_pins`); existing rows are untouched.
- APIs: additive REST, CLI and MCP operations.
- Dependencies: none new. The existing SQLite and HTTP architecture is kept.
