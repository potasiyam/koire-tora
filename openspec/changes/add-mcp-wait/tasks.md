# Tasks

## 1. MCP tool

- [x] 1.1 Add async `board_wait` over `wait_reply` with argument checks; verify tests cover a match, an existing reply, a timeout, a wrong recipient, a relay, a missing audience and a board error.
- [x] 1.2 Verify `board_post` completes on the same MCP connection while a wait is pending.

## 2. Docs

- [x] 2.1 Add `board_wait` to `SKILL.md` and `README.md` with advice on `since` and host time limits; verify `tests/test_skill.py` matches the registered tools.
- [x] 2.2 Run the full test suite, then run one wait from a real MCP client and record the host and result.
