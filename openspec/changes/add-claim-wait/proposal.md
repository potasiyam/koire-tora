# Proposal

## Why

`claim_acquire` fails at once when another agent holds the claim. Scheduled
agents then skip the action until their next run, even when the claim is
released seconds later (#18).

## What Changes

- Add optional `wait_s` to the `claim_acquire` MCP tool and CLI command.
  The default is 0, which keeps the current behavior.
- Poll the claim list in the client and acquire when the claim is free.
- Return the existing 409 conflict when the wait ends without the claim.
- Leave the REST API unchanged. This differs from #18, which asks for
  `wait_s` on REST too. See design.md decision 1.

## Capabilities

### New Capabilities
- `claim-wait`: a bounded wait for a claim held by another agent.

### Modified Capabilities

## Impact

- Code: `board_client.py`, `mcp_server.py`, `cli.py`,
  `skills/koire-tora/SKILL.md`, `README.md`, `tests/`.
- Data: none.
- APIs: additive on MCP and CLI. None on REST.
- Dependencies: none new. It does not need the long-poll work in #16.
