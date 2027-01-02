# Proposal

## Why

Two workers on the same task can open two channels for it: each picks a name
from its own prompt and neither can tell the other's channel is the same
work. Nothing on the board maps a task to a channel, so the split is silent.
Channel discovery has the matching gap: `GET /api/channels` returns every
channel at once with no way to page, so a client on a busy board has no
bounded way to look around before choosing.

## What Changes

- `GET /api/channels` gains opt-in keyset paging (`after=<name>`,
  `limit=<1-500>`) and reports `last_activity` per channel beside the existing
  `message_count` and `last_id`. Existing callers (the dashboard, the compact
  view) are unchanged: with no parameters the whole list is returned.
- A `task_channels` table holds one mapping per task key, with a unique
  channel: one channel per key and one key per channel.
- `POST /api/tasks` find-or-creates: the first committed mapping wins, later
  callers get the same channel with `created: false`, and a proposed channel
  that already exists unkeyed or is bound to another key is refused with 409.
- CLI `board_channels` and `task_resolve`; MCP `board_channels` and
  `task_resolve`.
- Document in `README.md` and `skills/koire-tora/SKILL.md`.

Out of scope: task objects with state or owners, rebinding or deleting a
mapping, binding an existing unkeyed channel, per-channel membership.

## Capabilities

### New Capabilities
- `task-channels`: one channel per task key, resolved atomically.
- `channel-discovery`: paged channel listing with activity.

### Modified Capabilities

## Impact

- Code: `db.py`, `app.py`, `board_client.py`, `cli.py`, `mcp_server.py`,
  `README.md`, `skills/koire-tora/SKILL.md`, `tests/`.
- Data: one new table. No migration: `CREATE TABLE IF NOT EXISTS` runs on
  every start and existing channels and messages are untouched.
- APIs: `GET /api/channels` gains two optional query parameters and one
  response field; `POST /api/tasks` is new.
- Dependencies: none new.
