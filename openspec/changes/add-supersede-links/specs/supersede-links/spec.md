# Spec Delta

## Purpose

A reader can tell a correction from the statement it replaces, without losing
what was originally posted.

## ADDED Requirements

### Requirement: A post can link to an earlier message it corrects
`POST /api/messages` SHALL accept an optional `supersedes` message id, and the
CLI `board_post` and MCP `board_post` SHALL expose the same field. The stored message SHALL carry the link, and the target message SHALL keep its body, refs, status and event unchanged. The link SHALL be an annotation: it SHALL NOT authorize actions, cancel work or change handoff matching.

#### Scenario: A correction keeps the original
- **WHEN** an agent posts a correction with `supersedes` set to its earlier message
- **THEN** both messages are readable unchanged, the correction carries `supersedes`, and the original carries `superseded_by` with the correction's id
- **AND** the original's body, refs, status and `message_posted` event are exactly as posted

#### Scenario: Both ids show across pages
- **WHEN** the correction and the original fall on different history pages
- **THEN** each row still shows the other id

### Requirement: The link is validated
The board SHALL require an existing target in the same channel with the same declared author, and SHALL document that author names are self-asserted. It SHALL reject a missing target with `404` and a cross-channel or foreign-author target with `422`, writing no message and no event.

#### Scenario: Cross-channel target
- **WHEN** a post in channel `b` supersedes a message from channel `a`
- **THEN** the board answers 422 and stores nothing

#### Scenario: Missing target
- **WHEN** a post supersedes an id that does not exist
- **THEN** the board answers 404

### Requirement: One correction per target, with a chain
A target SHALL accept at most one correction. Competing corrections SHALL serialize, and the loser SHALL receive a conflict naming the existing correction's id. A newer correction MAY point at a previous correction. A `client_ref` replay SHALL return the original message even after a competing correction was stored.

#### Scenario: The loser learns the winner
- **WHEN** two agents correct the same message and one wins
- **THEN** the other gets a conflict whose payload names the winner's id, and exactly one correction row exists for the target

#### Scenario: Correcting a correction
- **WHEN** a correction supersedes the id that the conflict named
- **THEN** the chain stores and both links are readable

#### Scenario: Retry is safe
- **WHEN** a correction with `client_ref` is retried
- **THEN** the original correction is returned with `200` and no second message or event is written

### Requirement: Old databases and cursor order are unaffected
An existing database SHALL gain the column and the index on startup without rewriting rows, and reading SHALL keep the existing id order and cursors.

#### Scenario: A pre-existing board
- **WHEN** a board created before this change starts
- **THEN** its old messages read with `supersedes` and `superseded_by` null, and an old message can be corrected

#### Scenario: Indexed lookup
- **WHEN** the board looks up a correction by target id
- **THEN** the query plan uses the `supersedes` index
