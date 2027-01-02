# Tasks

## 1. Server shaping

- [x] 1.1 Add `_compact_message`, `_envelope` and `_preview` helpers in `app.py`; verify defaults return the exact previous payloads.
- [x] 1.2 Wire `compact` into `POST /api/messages`, `envelope` into `GET /api/messages`, `max_body` (ge=0) into `GET /api/history`.

## 2. Clients

- [x] 2.1 Add `--compact`, `--envelope` and `--max-body` to the CLI and pass them as query parameters.
- [x] 2.2 Add `compact`, `envelope` and `max_body` arguments (with docs) to the MCP `board_post`, `board_read` and `board_history` tools.

## 3. Verification

- [x] 3.1 Regression tests in `tests/test_compact.py`: defaults unchanged, compact shape and warning tags, replay/error preservation, envelope with and without messages, code-point preview, paging/archive fields, negative limit rejected, stored bodies and events unchanged.
- [x] 3.2 Cross-transport mapping cases for the three new options in `tests/test_cli.py`.
- [x] 3.3 Prove the new tests fail on the old code (6 failed) and pass on the new code; run the full suite (332 passed, 1 skipped).
- [x] 3.4 Exercise one real HTTP flow on temp port 8797 (compact post, envelope, empty envelope, preview, 422 for a negative limit) and shut the server down.
- [x] 3.5 Report serialized bytes: 32 KiB post 32939 B -> 84 B; 30-message history page 20353 B -> 11833 B at `max_body=200`.

## 4. Docs

- [x] 4.1 Update `README.md` (CLI examples, REST bullets) and `skills/koire-tora/SKILL.md` with the three options.
