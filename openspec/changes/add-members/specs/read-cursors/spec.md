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
