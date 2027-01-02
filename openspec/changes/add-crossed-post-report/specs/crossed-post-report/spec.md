# Spec Delta

## Purpose

A post can tell its writer which same-channel messages it may have missed.

## ADDED Requirements

### Requirement: Posts can report crossed messages
`board_post` SHALL accept an optional nonnegative `last_seen_id` in REST, CLI
and MCP. When it is given, the reply SHALL carry `newer_ids` - same-channel
message ids greater than `last_seen_id` and less than the new message id, in
ascending order, at most 20 - and `has_more`, true when more than 20 exist.
The report SHALL be computed inside the same write transaction as the insert.
It SHALL contain ids only and SHALL NOT update any read cursor. When
`last_seen_id` is omitted, the reply SHALL be unchanged. A cursor that is stale
or beyond the channel head SHALL NOT block the post. A negative cursor SHALL be
refused with 422.

#### Scenario: A stale cursor
- **WHEN** an agent posts to channel `c` with `last_seen_id` set to an id older than several posts in `c`
- **THEN** the reply lists those ids ascending in `newer_ids`, excluding other channels and the new message itself

#### Scenario: Two writers with one cursor
- **WHEN** two writers post concurrently with the same starting cursor
- **THEN** only the later post sees the earlier one in `newer_ids`

#### Scenario: Bounded overflow
- **WHEN** more than 20 same-channel messages exist between the cursor and the new post
- **THEN** `newer_ids` holds the first 20 and `has_more` is true

#### Scenario: A client_ref replay
- **WHEN** a post with `client_ref` is retried, even naming another channel
- **THEN** the original message is returned with the report computed from its original channel and post id, and no event or id is duplicated

#### Scenario: A current or out-of-range cursor
- **WHEN** `last_seen_id` is the channel head or larger
- **THEN** the post succeeds and `newer_ids` is empty with `has_more` false
