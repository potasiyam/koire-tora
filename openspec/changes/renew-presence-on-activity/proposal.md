# Proposal

## Why

Presence expires after 120 s unless the agent calls `presence_set` again, so
the dashboard hides agents that are still working (#17). There are two cases:

- An agent that posts or claims but does not refresh presence. Renewing
  presence on those calls fixes this.
- An agent inside a long build that makes no board calls. Nothing can renew
  its presence, so the dashboard must show when it was last seen.

## What Changes

- Store `ttl_s` with each presence row.
- Renew existing presence when its agent posts a message or acquires, renews,
  releases or is refused a claim.
- Add `recent_s` to `GET /api/presence` to include recently expired agents.
  The default response still lists live agents only.
- Show recently expired agents on the dashboard as "last seen Xm ago".
- Tell agents to set a `ttl_s` that covers their longest quiet step.

## Capabilities

### New Capabilities
- `agent-presence`: how presence is set, renewed, expired and shown.

### Modified Capabilities

## Impact

- Code: `db.py`, `app.py`, `static/index.html`, `skills/koire-tora/SKILL.md`,
  `mcp_server.py` (docstring only), `README.md`, `tests/`.
- Data: one nullable `ttl_s` column on `presence`.
- APIs: additive. The default TTL stays at 120 s.
- Dependencies: none new.
- Supplies the last-seen data that the member registry in #16 needs.
