# Tasks

## 1. Storage

- [x] 1.1 Add `task_channels` (task key primary key, unique channel, created_at) to the schema; verify an existing board starts unchanged.
- [x] 1.2 Add `find_or_create_task_channel` with `BEGIN IMMEDIATE`, first-wins lookup, channel/ key conflict checks and one `task_mapped` event per creation.
- [x] 1.3 Add keyset paging (`after`, `limit`) and `last_activity` to `list_channels` / `list_channel_names` in one aggregate query.

## 2. API

- [x] 2.1 Add `after` and `limit` to `GET /api/channels`, leaving the default response unchanged.
- [x] 2.2 Add `POST /api/tasks` returning 201 on creation, 200 on an existing mapping and 409 with `task_key`, `channel`, `bound_task_key` on conflict.

## 3. Clients

- [x] 3.1 Add a shared `channels_path` helper and `board_channels` / `task_resolve` to the CLI and MCP; verify the two send the same request.

## 4. Docs

- [x] 4.1 Document paging, the task-key rules and the conflict behavior in `README.md` and `skills/koire-tora/SKILL.md`.

## 5. Verification

- [x] 5.1 Race two connections on one key with different channels: one mapping, one channel, no orphan; repeat after reopening the board.
- [x] 5.2 Prove every new test fails with the feature reverted, then run the full suite green.
- [x] 5.3 Exercise the HTTP flow on a temp port with a temp data directory and shut the server down.
