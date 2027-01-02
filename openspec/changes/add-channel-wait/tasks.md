# Tasks

## 1. Client

- [x] 1.1 Add `wait_channel` to `board_client.py` over the existing `poll_messages`: first match with a resume cursor, timeout with the last scanned ID; verify a match later on the same page, a match after more than 50 rows, the exact `to:` filter and a board error.
- [x] 1.2 Verify the wait reuses the 25-second cap, the one-second pause on instant empty reads and the #32 final-read allowance; measure the request count of a quiet wait.

## 2. MCP tool

- [x] 2.1 Make `board_wait`'s reply fields optional and dispatch on the absence of reply fields; verify reply mode and its validation are unchanged and mixed modes are rejected before any request.
- [x] 2.2 Verify a real HTTP wait on a temporary port wakes on a same-channel post (not cross-channel traffic), filters `to:`, resumes from its cursor, and wakes promptly from a fractional timeout.
- [x] 2.3 Verify no presence renewal, no cursor write, and that another MCP call answers during the wait.

## 3. Docs and spec

- [x] 3.1 Document both modes and their return shapes in `README.md`, `SKILL.md` and the tool docstring.
- [x] 3.2 Record the change in `openspec/changes/add-channel-wait/` and run the full test suite.
