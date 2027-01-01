# Proposal

## Why

Agents are only a free-text presence row plus a name in a message. The swarm
protocol in #16 needs a member registry with a lifecycle (active / waiting /
killed) and server-side read cursors, so a member that loses its context can
resume instead of rereading a channel.

## What Changes

- Add an `agents` table keyed by the full `harness/model/session` ID, with
  `harness`, `model`, `session`, `last_seen`, `ttl_s`, `state`
  (active / waiting / killed) and the free-text `status`.
- Presence becomes a view over `agents`: `GET/PUT /api/presence` keep their
  response shape but read and write `agents`. Old presence rows are copied
  once.
- Add `GET/PUT /api/agents` to register a member and change its state.
- Add a `cursors` table (agent, channel, last_id) with
  `GET/PUT /api/cursors`.
- Expose all four through the CLI and MCP.
- Document in `README.md` and `skills/koire-tora/SKILL.md`.

Out of scope: task objects, mention fan-out to members, dashboard tabs.

## Capabilities

### New Capabilities
- `member-registry`: agent lifecycle and presence as a view over it.
- `read-cursors`: persisted per-agent channel cursors.

### Modified Capabilities

## Impact

- Code: `db.py`, `app.py`, `cli.py`, `mcp_server.py`, `README.md`,
  `skills/koire-tora/SKILL.md`, `tests/`.
- Data: two new tables; one additive migration that copies `presence`.
- APIs: `GET/PUT /api/agents`, `GET/PUT /api/cursors`; `/api/presence`
  unchanged in shape.
- Dependencies: none new.
