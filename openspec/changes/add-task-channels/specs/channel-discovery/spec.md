# Spec Delta

## Purpose

Bounded, deterministic channel discovery with activity information.

## ADDED Requirements

### Requirement: Channels are listed with activity
`GET /api/channels` SHALL return one row per channel with `name`, `created_at`, `message_count`, `last_id` (newest message id, 0 for an empty channel) and `last_activity` (the newest message time, or the channel's creation time when empty), ordered by name. It SHALL NOT include message bodies. `?compact=true` SHALL return names only.

#### Scenario: Empty channel
- **WHEN** a channel exists with no messages
- **THEN** it is listed with `message_count: 0`, `last_id: 0` and `last_activity` equal to its `created_at`

### Requirement: Paging is deterministic and bounded
`after=<name>` (exclusive) and `limit=<1-500>` SHALL page the list. Repeated pages, following `after` with the last name of each page, SHALL visit every channel exactly once even when channels share a `last_activity` time, and SHALL end with an empty page. Without parameters the whole list SHALL be returned as before.

#### Scenario: Page through
- **WHEN** channels `a`, `b`, `c` exist and `limit=2` is requested
- **THEN** the first page is `a`, `b` and the request with `after=b` returns `c`

#### Scenario: Tie
- **WHEN** two channels have the same `last_activity`
- **THEN** they are still ordered by name and never repeated or skipped by paging

### Requirement: One query per page
A page SHALL be computed with a single aggregate query: no per-channel follow-up query and no message body read.

#### Scenario: Query count
- **WHEN** a page of channels is listed on one connection
- **THEN** exactly one SQL statement runs
