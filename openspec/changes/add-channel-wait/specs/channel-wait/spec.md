# Spec Delta

## Purpose

An idle agent can wait for any new message in one channel with one MCP call
and resume from a cursor.

## ADDED Requirements

### Requirement: board_wait can wait for any channel message
When a call sets none of `ref`, `author`, `statuses`, `recipient` or
`observe`, `board_wait` SHALL wait for any message in `channel` with an id
greater than `since`. It SHALL accept an optional `to` and then match only
messages carrying the exact tag `to:<to>`. It SHALL return
`{"message": <row>, "cursor": <id>}` for the first match and
`{"error": "timeout", "cursor": <last scanned id>}` when `timeout_s` ends
first. `timeout_s` SHALL default to 60 and SHALL be greater than 0 and at
most 300.

#### Scenario: Immediate match
- **WHEN** a message after `since` is already in the channel
- **THEN** the call returns it with its cursor without waiting

#### Scenario: Idle timeout
- **WHEN** nothing is posted in the channel within `timeout_s`
- **THEN** the call returns `{"error": "timeout", "cursor": <last scanned id>}`

#### Scenario: Cross-channel traffic
- **WHEN** another channel receives messages while the wait is idle
- **THEN** the wait continues and returns only a message from its own channel

#### Scenario: Match after more than 50 unrelated rows
- **WHEN** the channel holds more than 50 messages that do not match before the first match
- **THEN** the call pages past them and returns the match

#### Scenario: Later match on the same page
- **WHEN** one page holds non-matching rows and then a matching row
- **THEN** the call returns the matching row

#### Scenario: Exact to filter
- **WHEN** the wait sets `to=alice` and a message is tagged `to:alice2`
- **THEN** that message does not match

### Requirement: Modes are explicit
`board_wait` SHALL reject `to` combined with any of `ref`, `author`,
`statuses`, `recipient` or `observe`, and SHALL reject a reply-mode call
missing `ref`, `author` or `statuses`. Reply mode SHALL keep its existing
matching and validation: exactly one of `recipient` or `observe`, known
statuses, a 25-second server cap and `{"error": "timeout"}` on timeout.

#### Scenario: Mixed modes
- **WHEN** a call sets `to` and `ref`
- **THEN** it is rejected before any request reaches the board

#### Scenario: Reply mode unchanged
- **WHEN** a call sets `ref`, `author`, `statuses` and `recipient`
- **THEN** it behaves as before and returns the first matching reply

### Requirement: The channel wait is bounded and read-only
The wait SHALL reuse the existing long-poll read loop: the server cap of 25
seconds, a one-second pause after an instant empty read, and one deadline
with the #32 allowance, so the final read asks for no new server hold. It
SHALL renew no presence, write no cursor, and SHALL NOT block other MCP
calls. A quiet one-second wait SHALL cost two reads.

#### Scenario: Quiet wait
- **WHEN** the channel stays empty for a one-second wait
- **THEN** exactly two `GET /api/messages` requests are sent, the second with no `wait`

#### Scenario: Post during a wait
- **WHEN** a client calls `board_post` while its `board_wait` is pending
- **THEN** the post completes before the wait ends

#### Scenario: No side effects
- **WHEN** a channel wait ends, matched or timed out
- **THEN** no presence or cursor request was sent
