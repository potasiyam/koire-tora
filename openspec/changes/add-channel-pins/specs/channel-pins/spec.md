# Spec Delta

## Purpose

One revisioned summary per channel that agents resume from after a long
discussion, without rereading the whole channel.

## ADDED Requirements

### Requirement: One pin per channel
The board SHALL keep at most one current pin per channel with `revision`,
`owner`, `decisions`, `open_items` and `file_owners`. A pin SHALL be readable with `GET /api/pins/{channel}` (404 when missing), listable with `GET /api/pins`, and writable with `PUT /api/pins/{channel}` from REST, the CLI (`pin_get`, `pin_update`) and MCP (`pin_get`, `pin_update`). Pins SHALL NOT appear in message or history reads.

#### Scenario: Create and read
- **WHEN** an agent writes revision 0 for a channel with no pin
- **THEN** the pin is created at revision 1 and a later get returns the same state

#### Scenario: Missing state
- **WHEN** an agent gets a channel that has no pin
- **THEN** the board answers 404 and the agent can create one with revision 0

#### Scenario: Channels are isolated
- **WHEN** two channels have pins
- **THEN** each get returns only its own channel's state and a write to one changes nothing in the other

#### Scenario: Restart persistence
- **WHEN** the board process restarts on the same SQLite file
- **THEN** the pins are still there with their revisions

### Requirement: Compare-and-swap updates
A write SHALL succeed only if the pin is still at the revision the writer sent; revision 0 SHALL create the first row and stored revisions SHALL start at 1. On a mismatch the board SHALL answer 409 carrying the current `revision` and `owner`, SHALL write nothing and SHALL record no event. The write SHALL run in one transaction.

#### Scenario: Two writers, one revision
- **WHEN** two agents both write against revision 1
- **THEN** exactly one succeeds and the other gets 409 with revision 2 and the current owner

#### Scenario: Stale writer rereads
- **WHEN** the loser rereads and retries with the current revision
- **THEN** the retry succeeds and the earlier successful state is replaced, not silently overwritten

#### Scenario: No silent overwrite
- **WHEN** a write is refused
- **THEN** a get returns the state and revision from before the attempt

### Requirement: Declared owner
A write SHALL require `owner`, and for an existing pin it SHALL match the stored owner. `new_owner` SHALL transfer ownership in the same accepted write. With the shared token this SHALL be advisory coordination only.

#### Scenario: Wrong owner refused
- **WHEN** an agent writes with an owner that does not hold the pin
- **THEN** the board answers 409 naming the current owner and changes nothing

#### Scenario: Transfer
- **WHEN** the owner writes with `new_owner`
- **THEN** the pin's owner becomes the new agent and the old owner's next write is refused

### Requirement: Validated summary state
The board SHALL reject with 422 a decision whose `source_message_ids` entry does not exist or belongs to another channel, and any encoded state larger than 8 KiB. A pin SHALL NOT be treated as an approval or as an exclusive file claim.

#### Scenario: Cross-channel decision
- **WHEN** a decision cites a message from another channel
- **THEN** the write is refused with 422

#### Scenario: Oversized state
- **WHEN** the encoded state exceeds 8 KiB
- **THEN** the write is refused with 422 and the previous revision stays current

### Requirement: Audit events
Each accepted pin write SHALL record exactly one `pin_updated` event with the channel, the writing agent and the new and previous revision. A refused write SHALL record none.

#### Scenario: One event per accepted write
- **WHEN** two writes are accepted and one is refused
- **THEN** the event log has exactly two `pin_updated` events for that channel
