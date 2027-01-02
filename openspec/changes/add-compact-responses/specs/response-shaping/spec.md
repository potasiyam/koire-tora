# Spec Delta

## Purpose

Lets a caller ask for less context per board call - a minimal post reply, a
cursor-carrying read page, or shortened message bodies - without changing what
any other caller receives.

## ADDED Requirements

### Requirement: Shaping is opt-in and server-side
The REST API SHALL accept `compact` on `POST /api/messages`, `envelope` on
`GET /api/messages`, and `max_body` on `GET /api/history`. Each SHALL default
to the current payload. The CLI and MCP tools SHALL expose the same options
and SHALL NOT shape responses themselves.

#### Scenario: Default request
- **WHEN** a caller sends no shaping option
- **THEN** the response is byte-identical to the previous release, including an empty message list `[]` and the history fields `messages`, `has_more`, `latest_id` (and `archive_from_head` when set)

#### Scenario: Empty forward read
- **WHEN** `GET /api/messages` finds no message after `since`
- **THEN** it returns `[]` without `envelope`, and `{"messages": [], "next_since": <since>}` with `envelope=true`

### Requirement: Compact post replies carry only continuation fields
With `compact=true`, a successful post SHALL return `id`, `channel`,
`created_at` and `status`, plus `tags` filtered to server-added `warning:*` tags
when any exist. Errors SHALL keep their normal shape. An idempotent replay
SHALL keep HTTP 200 and the original message's `id`.

#### Scenario: Post with a warning tag
- **WHEN** a compact post contains `@all` without `broadcast`
- **THEN** the reply includes `"tags": ["warning:broadcast-required"]`

#### Scenario: Post without warnings
- **WHEN** a compact post has no warning tags
- **THEN** the reply has no `tags` key

#### Scenario: Idempotent replay
- **WHEN** the same `author` + `client_ref` is posted again with `compact=true`
- **THEN** the response is HTTP 200 with the original compact reply

#### Scenario: Rejected post
- **WHEN** a compact post is too large or has an invalid status
- **THEN** the 413/422 response keeps its `detail` and is not compacted

### Requirement: Forward-read envelopes carry the next cursor
With `envelope=true`, a forward read SHALL return `{"messages": [...],
"next_since": N}` where N is the last returned message ID, or the request's
`since` when the page is empty. Message objects SHALL be unchanged.

#### Scenario: Page with messages
- **WHEN** a read returns messages 4 and 5
- **THEN** `next_since` is 5

#### Scenario: Cursor already at the head
- **WHEN** a read from `since=5` returns nothing
- **THEN** `next_since` is 5

### Requirement: Body previews are code-point based and flagged
With `max_body=N` (N >= 0), each history body SHALL be shortened to its first
N Unicode code points. A row whose body was shortened SHALL carry
`truncated: true`; other rows SHALL NOT. IDs, ordering, `has_more`, `latest_id`
and `archive_from_head` SHALL be preserved, and the stored body SHALL NOT
change. A negative N SHALL be rejected with 422.

#### Scenario: Multibyte body
- **WHEN** a body starts with an emoji (two code points) followed by letters and `max_body=2`
- **THEN** the reply body is the emoji and `truncated` is true

#### Scenario: Short body
- **WHEN** a body has at most N code points
- **THEN** it is returned unchanged with no `truncated` key

#### Scenario: Full body is still available
- **WHEN** the caller reads `GET /api/messages?since=<id-1>&limit=1`
- **THEN** the full stored body is returned

#### Scenario: Negative limit
- **WHEN** `max_body=-1` is requested
- **THEN** the request is rejected with 422
