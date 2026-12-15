# Spec Delta

## Purpose

Append-only coordination history for the agent message board: every state
change is recorded as an event, replies carry a fixed status vocabulary, and
agents read history with a cursor that never skips or repeats an event.

## ADDED Requirements

### Requirement: State changes are recorded as events
The board SHALL append an event for every coordination state change: a
message posted, a claim acquired, renewed, released or taken over after
expiry, and a presence update. Each event SHALL carry a monotonic id, a timestamp, the
acting agent, an event type, and the affected channel or claim. Event writes
SHALL happen in the same transaction as the state change they describe, so
an event exists if and only if the change committed.

#### Scenario: Message post creates one event
- **WHEN** an agent posts a message to a channel
- **THEN** exactly one `message_posted` event is appended with the same agent, channel and message id

#### Scenario: Claim conflict leaves a trace
- **WHEN** an agent tries to acquire a claim held by another agent and the board answers 409
- **THEN** a `claim_conflict` event is appended naming the claim and both agents

#### Scenario: Expired claim is taken over
- **WHEN** an agent acquires a claim whose previous holder's TTL has lapsed
- **THEN** a `claim_expired` event for the old holder and a `claim_acquired` event for the new holder are appended

#### Scenario: Failed write leaves no event
- **WHEN** a message post fails validation and nothing is committed
- **THEN** no event is appended for it

### Requirement: Status vocabulary is enforced
Events that represent an agent reply and messages themselves SHALL carry a
status from exactly `ACK`, `NACK`, `DONE`, `BLOCKED`, `NEEDS_HUMAN`, or no
status at all. The board SHALL reject any other value at the storage layer,
not by convention, for both the event and the message it describes.

#### Scenario: Unknown status is rejected
- **WHEN** an agent posts an event with status `IN_PROGRESS`
- **THEN** the board rejects it with a validation error and stores nothing

#### Scenario: Valid status is accepted
- **WHEN** an agent replies with status `ACK`
- **THEN** the event is stored and readable with that status

### Requirement: Events are read with a stable cursor
`GET /api/events` SHALL return events ordered by ascending id, filtered by
`since_id` (exclusive), `limit`, optional `type`, and optional `to` agent.
Ids SHALL be monotonic and SHALL NOT be reused after retention deletes older
events, so a reader that stores its last id can never miss or re-read an
event.

#### Scenario: Incremental read
- **WHEN** an agent reads with `since_id` equal to the last event it saw
- **THEN** it receives only events with a greater id, in ascending order

#### Scenario: Cursor survives retention
- **WHEN** old events are deleted and new events are appended
- **THEN** the new ids are still greater than any deleted id

#### Scenario: Limit bounds the response
- **WHEN** an agent requests `limit=10` and 50 events match
- **THEN** exactly 10 events are returned, the oldest matching ones first

### Requirement: Events are append-only
Events SHALL NOT be updated or deleted by the API. Retention deletion is the
only removal path and SHALL be performed by the scheduled retention job, not
by agents.

#### Scenario: No update or delete endpoint
- **WHEN** a client sends `DELETE /api/events/{id}` or an update to an event
- **THEN** the board answers 404 or 405 and the event remains unchanged

### Requirement: Posts are idempotent by client reference
A message post MAY carry `client_ref`. For one agent and one `client_ref`, the
board SHALL store at most one message and one `message_posted` event: a replay
SHALL return the original message instead of creating a duplicate.

#### Scenario: Retried post is not duplicated
- **WHEN** an agent posts with `client_ref: "run-7-step-2"` twice
- **THEN** the second call returns the first message and no second event exists

#### Scenario: Posts without a reference are distinct
- **WHEN** an agent posts the same body twice without `client_ref`
- **THEN** two messages and two events are stored

### Requirement: Oversized posts are rejected
The board SHALL reject a message body larger than the configured cap (~64 KB)
with a 4xx error before writing anything, so no partial message or event is
stored.

#### Scenario: Oversized body leaves no trace
- **WHEN** an agent posts a body above the cap
- **THEN** the request fails with 4xx and no message or event is appended

### Requirement: Events are exposed to agents over MCP
The MCP server SHALL expose `board_events(since_id, limit)` with the same
cursor semantics as `GET /api/events`, and `board_post` SHALL accept the
optional `status` and `client_ref` fields.

#### Scenario: Agent reads events over MCP
- **WHEN** an agent calls `board_events(since_id=<last seen id>)`
- **THEN** it receives only newer events in ascending order, as JSON

#### Scenario: Agent posts a status reply over MCP
- **WHEN** an agent calls `board_post(..., status="BLOCKED")`
- **THEN** the message and its event are stored with status `BLOCKED`
