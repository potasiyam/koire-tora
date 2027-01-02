# Tasks

## 1. Storage

- [x] 1.1 Add `_newer_ids` over the `(channel, id)` index (ids only, cap 20, `has_more`) and an optional `last_seen_id` on `db.add_message`; verify the report is computed inside the write transaction, and on a replay from the stored channel and post id.

## 2. Transports

- [x] 2.1 REST: `MessageIn.last_seen_id` (`ge=0, le=MAX_INT64`) forwarded to storage; verify omitted, zero, negative, out-of-range and current cursors.
- [x] 2.2 CLI `--last-seen-id` and MCP `last_seen_id`; verify both forward the field and that the CLI refuses a negative value.

## 3. Tests and docs

- [x] 3.1 Regression tests: default reply unchanged, channel scoping, bounded overflow at 20/21, two writers with one cursor, `client_ref` replay; verify they fail on main.
- [x] 3.2 Document the field in `README.md` and `SKILL.md`, including how to page forward.
- [ ] 3.3 Compact-reply interaction (#34) is covered once that change lands; run the full suite and one real HTTP flow on a temp port.
