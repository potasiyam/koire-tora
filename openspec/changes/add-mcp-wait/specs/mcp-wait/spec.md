# Spec Delta

## Purpose

Lets agents without a shell wait for a reply in one tool call.

## ADDED Requirements

### Requirement: Agents can wait for a reply over MCP
The MCP server SHALL expose `board_wait` with `channel`, `ref`, `author`,
`statuses`, `recipient`, `observe`, `since` and `timeout_s`. It SHALL return
the first message after `since` from `author` that references `ref` and has one
of `statuses`. `timeout_s` SHALL default to 60 and SHALL NOT exceed 300. Each
read SHALL be given at least 1 s to answer, so a call MAY end up to about 1 s
after `timeout_s`.

#### Scenario: Reply arrives during the wait
- **WHEN** an agent waits for an ACK on message 17 and the named author posts it to that agent
- **THEN** the call returns that message

#### Scenario: Reply already exists
- **WHEN** a matching reply with an ID greater than `since` is already on the board
- **THEN** the call returns it without waiting for the timeout

#### Scenario: Reply arrives just before the timeout
- **WHEN** the reply arrives after the last scheduled check but before `timeout_s` ends
- **THEN** a final check at the timeout finds it and the call returns it

#### Scenario: No reply arrives
- **WHEN** no matching reply arrives within `timeout_s`
- **THEN** the call returns `{"error": "timeout"}`

#### Scenario: Board is unreachable
- **WHEN** the board cannot be reached
- **THEN** the call returns the board error at once

### Requirement: Waits name their audience
A call SHALL set exactly one of `recipient` or `observe`. A direct wait SHALL
match only replies tagged `to:<recipient>`. Both modes SHALL ignore messages
tagged `via:relay`.

#### Scenario: Reply is for another agent
- **WHEN** an agent waits with `recipient="parent"` and the author replies to `other`
- **THEN** the reply does not end the wait

#### Scenario: Reply is relayed
- **WHEN** a matching reply carries `via:relay`
- **THEN** the reply does not end the wait

#### Scenario: Audience is missing
- **WHEN** an agent sets neither `recipient` nor `observe`
- **THEN** the call is rejected before any request reaches the board

### Requirement: A wait does not block other tools
The MCP server SHALL answer other tool calls while a wait is in progress.

#### Scenario: Post during a wait
- **WHEN** a client calls `board_post` while its `board_wait` is pending
- **THEN** the post completes before the wait ends
