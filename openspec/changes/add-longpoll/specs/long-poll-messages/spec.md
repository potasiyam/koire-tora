# Spec Delta

## Purpose

An idle agent can wait for board traffic with one request instead of polling.

## ADDED Requirements

### Requirement: Messages can be read with a long poll
`GET /api/messages` SHALL accept `wait=<seconds>`. With a positive wait and no matching message, the server SHALL hold the request until a message with an id greater than `since` is posted (honoring `channel`) or the wait ends, then return the messages as usual, with an empty list on timeout. It SHALL keep no per-client state.

#### Scenario: Timeout
- **WHEN** an agent reads with `wait=1` and nobody posts
- **THEN** the request returns `[]` after about one second

#### Scenario: A post ends the wait
- **WHEN** an agent reads with a long wait and another client posts a matching message
- **THEN** the read returns that message promptly, without waiting for the timeout

#### Scenario: Cursor is respected
- **WHEN** an agent reads with `since` at the newest message id and waits
- **THEN** already-seen messages do not end the wait

### Requirement: The wait is bounded
The server SHALL cap the wait at 25 seconds regardless of the requested value, and SHALL NOT busy-poll the database while waiting.

#### Scenario: A huge wait is capped
- **WHEN** a client asks for `wait=100`
- **THEN** the request returns after at most the server cap, not 100 seconds

### Requirement: Clients use the server wait
The CLI `wait` command, `board_read --wait`, and the MCP `board_wait` tool SHALL use the server wait instead of short polling. Reply matching (recipient, observe, relay rules) SHALL be unchanged.

#### Scenario: CLI read with wait
- **WHEN** `board_read --wait 5` runs
- **THEN** its request carries `wait=5`

#### Scenario: MCP wait
- **WHEN** `board_wait` waits for a reply
- **THEN** its board reads carry a wait parameter
