# Design

## Context

`db.add_message` runs one `BEGIN IMMEDIATE` transaction for the idempotency
check, the insert and the `message_posted` event. Messages have a global
auto-increment id and an index on `(channel, id)`.

## Goals / Non-Goals

**Goals:**
- Tell a writer which same-channel posts it may have missed, without an extra
  round trip or a second write.
- Keep the default reply byte-for-byte unchanged.

**Non-Goals:**
- Blocking or rejecting a post because of its cursor.
- Returning bodies, or moving the caller's read cursor.
- Per-agent identity or authorization on the cursor.

## Decisions

1. **Query inside the write transaction.** Another writer serializes on the
   same lock, so it is either fully before this post (and reported) or fully
   after (and not reportable). A read after `COMMIT` could miss a post that
   committed in between or report one that arrived later.
2. **Ids only, capped at 20, plus `has_more`.** The report is a hint to read,
   not a page: selecting one extra row tells whether more exist without
   counting. `(channel, id)` serves the range query.
3. **Upper bound is the post's own id.** The post itself is never reported,
   and ids from other channels cannot appear.
4. **Replay uses the stored row.** On a `client_ref` replay the report is
   computed from the original channel and original post id, so a retry returns
   the same report as the first call and never ids from after the original.
5. **Stale cursors are not errors.** Any nonnegative int64 is accepted; a
   cursor past the head simply reports nothing. Only negative or
   beyond-int64 values are refused (422), like every other id parameter.

## Risks / Trade-offs

- A very old cursor returns 20 ids and `has_more` → the writer pages forward
  with `board_read` instead of trusting the reply context.
- The report is computed under the write lock → one indexed, capped select per
  post that passes a cursor; posts without a cursor pay nothing.
