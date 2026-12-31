# Tasks

## 1. Client

- [ ] 1.1 Add an async claim wait helper to `board_client.py` that polls the claim list and makes a final acquire attempt; verify tests cover release, expiry, timeout, a lost race and a board error.
- [ ] 1.2 Verify a timed-out wait adds exactly one `claim_conflict` event and one `conflicts.log` line, and leaves the holder's expiry unchanged.

## 2. MCP and CLI

- [ ] 2.1 Add `wait_s` to the `claim_acquire` MCP tool as an async call; verify other tools still answer during a wait and cancellation stops it.
- [ ] 2.2 Add `--wait-s` to the CLI; verify the exit code is 0 on success, 1 on conflict and 2 when out of range.
- [ ] 2.3 Verify calls without `wait_s` send one request, as they do now.

## 3. Docs

- [ ] 3.1 Document the wait, its 300 s limit and the 60 s advice for MCP in `README.md`, `SKILL.md` and the tool docstring.
- [ ] 3.2 Run the full test suite.
