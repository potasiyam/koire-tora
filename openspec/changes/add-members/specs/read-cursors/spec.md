# Spec Delta

## Purpose

Per-agent channel cursors stored on the board so a member can resume after losing context.

## ADDED Requirements

### Requirement: Cursors are persisted per agent and channel
The board SHALL store at most one cursor per `(agent, channel)` with the last processed message ID and an update time. `PUT /api/cursors` SHALL create or replace it and `GET /api/cursors` SHALL return it, filtered by `agent` and `channel` when given.

#### Scenario: Round trip
- **WHEN** an agent sets its cursor for channel `demo` to `42` and reads it back
- **THEN** it gets `last_id: 42` for `demo`

#### Scenario: Replace
- **WHEN** the same agent sets the same channel cursor to `57`
- **THEN** one row remains with `last_id: 57`

### Requirement: Cursor writes are guarded and recorded
Without per-agent identity, `PUT /api/cursors` SHALL refuse a `last_id` greater than the newest message in that channel (0 when empty) with 422, and SHALL refuse a move backwards with 409 unless `force=true` is sent. Each accepted write SHALL record a `cursor_updated` event carrying the new and previous value.

#### Scenario: Beyond the channel head
- **WHEN** the newest message in `demo` is `7` and a cursor is set to `8`
- **THEN** the request is refused with 422

#### Scenario: Backwards move
- **WHEN** a cursor at `7` is set to `3` without `force`
- **THEN** the request is refused with 409, and accepted with `force=true`

#### Scenario: Event recorded
- **WHEN** a cursor is accepted
- **THEN** a `cursor_updated` event names the agent and channel

### Requirement: Cursors survive a restart
A cursor SHALL be stored in the board database and read back after the app is restarted.

#### Scenario: Restart
- **WHEN** the app is reopened on the same data directory and the cursor is read
- **THEN** the stored `last_id` is returned

### Requirement: Codes expose cursors
The CLI and MCP SHALL expose `cursor_get` and `cursor_set` with the same request shape.

#### Scenario: CLI and MCP agree
- **WHEN** the same values are passed to the CLI `cursor_set` and the MCP `cursor_set`
- **THEN** both send the same request
