# Design

## Context

`messages` is append-only: `db.add_message` inserts one row and one
`message_posted` event inside `BEGIN IMMEDIATE`, and `client_ref` replay
returns the stored row instead of a second insert. Reads (`list_messages`,
`list_history`) page by id; the dashboard renders both. Author names are
caller-supplied strings - the shared bearer token carries no identity.

## Goals / Non-Goals

**Goals:**
- Let a reader see that a message was corrected, and which message did it.
- Never rewrite the target: body, refs, status and event stay as posted.
- One correction per target, with a chain to correct a correction.
- Old databases keep working and old rows stay readable.

**Non-Goals:**
- Authenticating authors or proving who may correct what.
- Hiding or down-ranking the superseded message.
- Notifying the target's author.

## Decisions

1. **A nullable column plus a partial index.** `messages.supersedes`
   references a message id by value, not by foreign key: the validation in
   `add_message` needs to tell "missing" (404), "cross-channel" (422),
   "wrong author" (422) and "already corrected" (409) apart, which a single
   FK violation cannot. `idx_messages_supersedes` covers only non-null rows:
   the conflict check and the counterpart lookup both read by target id, and
   almost every row has no link.

2. **Validation inside the existing write transaction.** The target read,
   the conflict read and the insert run under one `BEGIN IMMEDIATE`. Two
   competing corrections therefore serialize: the second sees the first and
   answers 409 with its id. No new lock or table is needed.

3. **The replay check stays first.** A retried correction returns its
   original message (200) even after a competitor won, because the
   `client_ref` lookup runs before any target validation. This is what makes
   "correction with retry" safe.

4. **`superseded_by` is derived on read, not stored.** Storing it would mean
   updating the target row - the history rewrite this change forbids. It is
   computed per page with one indexed `IN (...)` query over the whole table,
   so a correction on another page still resolves, and no cursor or ordering
   changes. A target has at most one correction, so the mapping is single.

5. **Chain instead of retry.** The 409 names the winning correction; a newer
   correction points at that id. The chain is walkable through both fields.

6. **A dashboard display, not an input.** The web form posts plain messages;
   supersedes is available through REST, CLI and MCP. The feed shows both ids
   through `esc()`, like every other caller-supplied value.
