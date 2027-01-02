# Proposal

## Why

`board_wait` over MCP can only wait for a specific reply: it needs `ref`,
`author` and `statuses`. An idle monitor that just wants the next message in
one channel has no one-call wait, even though the server long-poll and the
CLI `board_read --wait` already exist (#23). This is item 3 of the
multi-agent coordination tracker (#27).

## What Changes

- Add channel mode to the MCP `board_wait` tool: `channel`, `since`,
  `timeout_s` and an optional exact `to:` tag filter. Return the first match
  with a resume cursor, or a timeout carrying the last scanned ID.
- Keep reply mode (the CLI `wait`) and its validation unchanged.
- Reject mixed modes: `to` with any reply field, or an incomplete reply set.
- No new endpoint, SSE service or background worker. The existing
  `GET /api/messages?wait=` long poll is reused, including the 25-second
  server cap and the single-deadline allowance from #32.

## Capabilities

### New Capabilities
- `channel-wait`: an any-message wait over MCP with a resume cursor.

### Modified Capabilities

## Impact

- Code: `board_client.py`, `mcp_server.py`, `skills/koire-tora/SKILL.md`,
  `README.md`, `tests/`.
- Data: none. The wait writes no presence and no cursor.
- APIs: additive on MCP only. REST is unchanged.
- Dependencies: none new.
