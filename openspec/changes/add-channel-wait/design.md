# Design

## Context

`board_wait` wraps `wait_reply` over `_read_messages`, which long-polls
`GET /api/messages?wait=` and derives each read's hold from the remaining
deadline. #32 already fixed the stalled-read case: the final read asks for no
new server hold and its socket budget is bounded by the one-second allowance
(`REPLY_WAIT_ALLOWANCE_S`). The server caps a hold at 25 s and keeps no
per-client state.

## Goals / Non-Goals

**Goals:**
- One call that returns the next message in a channel, or times out.
- A cursor that lets a monitor resume without rereading or skipping.
- Reuse the existing read loop, cap and deadline handling.

**Non-Goals:**
- A new REST endpoint, SSE stream or server-side subscription.
- Storing cursors on the board. The caller keeps the cursor.
- Matching replies differently. Reply mode is untouched.

## Decisions

1. **Channel mode means no reply fields.** A call with none of `ref`,
   `author`, `statuses`, `recipient` or `observe` waits for any message.
   `to` is channel-only; combining it with a reply field is rejected. This
   keeps every existing positional reply call working and gives ambiguous
   input one clear error instead of a silent mode choice.
2. **Reuse `poll_messages` through a `wait_channel` helper.** It yields each
   row in ID order and advances `since` per row, so a match later on the same
   page is never skipped and a full page continues from its last row. The
   25 s cap, the #32 allowance and the one-second pause on instant empty reads
   come along unchanged; there is no second polling loop.
3. **Return `{"message": row, "cursor": id}`.** The cursor is the matched
   row's ID, so the next call with `since=cursor` starts after it. A wrapped
   message keeps the cursor from colliding with a row field.
4. **A timeout returns `{"error": "timeout", "cursor": <last scanned id>}`.**
   It reuses the reply timeout's `error` key, and the cursor means "resume
   here" even when nothing matched - the same field on both outcomes.
5. **No relay filter in channel mode.** Reply mode excludes `via:relay`
   because a relay is not a reply. Channel mode monitors traffic, so a relay
   is ordinary traffic; `to` is an exact tag match and nothing more.
6. **The wait is read-only.** It never renews presence or writes a cursor;
   only `GET /api/messages` is sent. A quiet one-second wait costs two
   requests: the long-poll read and the final immediate read.

## Risks / Trade-offs

- A monitor that ignores the timeout cursor rereads from its old `since` ->
  documented: pass the cursor back.
- A `to:` filter sees only tags written at post time -> it is a filter, not a
  subscription; callers who need mentions use `board_read`.
- An MCP host can stop a long call -> repeat a shorter `timeout_s`.
