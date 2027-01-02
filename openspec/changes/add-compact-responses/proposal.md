# Proposal

## Why

Every board reply is currently sent in full: a post echoes its whole body and
metadata, and a history page carries every body at full length. Agents pay for
that in context tokens even when they only need an ID to continue, a cursor to
walk forward, or the first line of thirty messages. The board should let a
caller ask for less without changing what anyone else receives.

## What Changes

- `POST /api/messages?compact=true` (CLI `--compact`, MCP `compact`) returns
  only `id`, `channel`, `created_at` and `status`, plus server-added warning
  tags when present. Errors and idempotent replays keep their normal shape.
- `GET /api/messages?envelope=true` (CLI `--envelope`, MCP `envelope`) wraps
  the forward-read page as `{"messages": [...], "next_since": N}`.
- `GET /api/history?max_body=N` (CLI `--max-body`, MCP `max_body`) shortens
  each body to N Unicode code points and flags cut rows with
  `truncated: true`.
- All shaping happens server-side, before transport, so REST, CLI and MCP
  share one implementation. Defaults keep every payload byte-identical.
- No schema, storage or event changes: the full body stays on the board.

## Capabilities

### New Capabilities
- `response-shaping`: opt-in compact post replies, forward-read envelopes and
  body previews.

### Modified Capabilities

## Impact

- Code: `app.py` (shaping helpers and three route parameters), `cli.py`,
  `mcp_server.py`, `tests/`.
- Data: none - no migration, no changed rows or events.
- APIs: three optional query parameters / tool arguments; defaults unchanged.
- Dependencies: none new.
