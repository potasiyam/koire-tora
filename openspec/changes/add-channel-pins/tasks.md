# Tasks

## 1. Storage

- [x] 1.1 Add the `channel_pins` table and the pin helpers to `db.py`; verify a compare-and-swap write under `BEGIN IMMEDIATE`.
- [x] 1.2 Validate decision source IDs against the same channel and cap the encoded state at 8 KiB; verify both rejections leave no row and no event.
- [x] 1.3 Record one `pin_updated` event per accepted update.

## 2. Interfaces

- [x] 2.1 Add `GET /api/pins`, `GET /api/pins/{channel}` and `PUT /api/pins/{channel}`; verify 409 carries the current revision and owner, and 422 covers bad references and oversized state.
- [x] 2.2 Add `pin_get` and `pin_update` to the MCP server and the CLI; verify the CLI JSON arguments parse and bad JSON is a usage error.
- [x] 2.3 Verify owner transfer, missing state, restart persistence and channel isolation.

## 3. Docs and tests

- [x] 3.1 Document the pin in `README.md` and `SKILL.md`.
- [x] 3.2 Add `tests/test_pins.py` (fails on main, passes here) and run the full suite.
