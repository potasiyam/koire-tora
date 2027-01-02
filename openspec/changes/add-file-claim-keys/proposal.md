# Proposal

## Why

Two workers can hold "exclusive" claims on the same file under different names:
`file:~/foo.md`, `file:/abs/foo.md` and `file:./foo.md` are three keys in
`db.claims`. #29 fixed how a claim name with slashes is quoted on release;
nothing yet makes aliases of one file contend. The board cannot decide this for
clients - a path means different things in different processes - so clients
normalize before they send.

## What Changes

- Add one helper, `board_client.canonical_claim_name`, and use it for acquire,
  renewal, wait and release in the CLI and MCP tools.
- Normalize only explicit `file:` keys. Every other key is sent unchanged.
- CLI relative paths use the caller's working directory. MCP tools take an
  explicit absolute `base` because the server may start elsewhere.
- Keep the server exact-key. A release that finds no claim under the canonical
  key retries the exact legacy key, so a claim acquired before this change can
  still be released.
- Document the shared-filesystem assumption and update the skill.

## Capabilities

### New Capabilities
- `file-claim-keys`: one canonical key per file, shared by every client.

### Modified Capabilities

## Impact

- Code: `board_client.py`, `cli.py`, `mcp_server.py`, `README.md`,
  `skills/koire-tora/SKILL.md`, `tests/`.
- Data: none. Existing rows keep their keys; the legacy release path frees them.
- APIs: additive on MCP (`base`). REST is unchanged.
- Dependencies: none new.
