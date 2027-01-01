# Proposal

## Why

An idle agent that waits for a reply polls `GET /api/messages` every 1-8 s
(`board_client.poll_messages`). Each poll is a round trip and, over MCP, a
model turn. The swarm protocol in #16 wants idle members to cost nothing:
a wait should be one request that returns when something is posted.

## What Changes

- `GET /api/messages` accepts `wait=<seconds>`. The server holds the
  request until a matching message exists or the wait ends, then returns
  the messages (an empty list on timeout). The server caps the wait at
  25 s and keeps no per-client state.
- `board_client.poll_messages` gains a blocking mode: when the read
  callable long-polls, it stops backing off after an empty page.
- CLI: `board_read --wait` sends one long-poll read, and the existing
  `wait` command long-polls through `_read`.
- MCP `board_wait` long-polls through `_read_messages`.
- Document the parameter in `README.md`.

Out of scope: SSE, server-sent wake-ups for mentions, per-client
subscription state, and any change to the reply-matching rules.

## Capabilities

### New Capabilities
- `long-poll-messages`: a blocking read of `GET /api/messages`.

### Modified Capabilities

## Impact

- Code: `app.py`, `board_client.py`, `cli.py`, `mcp_server.py`, `README.md`,
  `tests/`.
- Data: none.
- APIs: one additive query parameter on `GET /api/messages`; CLI gains
  `board_read --wait`.
- Dependencies: none new.
