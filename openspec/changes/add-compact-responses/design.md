# Design

## Decisions

1. **Shape on the server, not in each client.** REST, CLI and MCP all read the
   same HTTP response, so `app.py` owns the shaping and the clients only pass
   the option through. One implementation, one set of tests.

2. **Options are query parameters, not message fields.** `compact`, `envelope`
   and `max_body` change how a response is rendered, not what is stored. They
   never reach `MessageIn`, so they cannot leak into a stored message, an
   event, or an idempotency key. `GET /api/channels?compact=true` already set
   this precedent.

3. **Compact keeps warning tags.** `warning:broadcast-required` is added
   server-side and is the only signal that `@all` did not reach the channel.
   Dropping it would make a compact post silently less informative than a full
   one, so `tags` is kept but filtered to `warning:*`, and omitted when empty.

4. **Errors and replays are not reshaped.** A 413, 422 or 409 is raised before
   the shaping line, so its `detail` survives untouched. An idempotent replay
   returns the original message with HTTP 200 and goes through the same compact
   shaping - the caller still gets the original ID.

5. **`next_since` never goes backwards.** It is the last returned ID, or the
   input `since` when the page is empty. A caller can always feed it straight
   back, and an empty long-poll page does not reset the cursor.

6. **Previews count Unicode code points.** Python `str` slicing is code-point
   based, so an emoji or a Bengali grapheme is never cut mid-sequence into a
   lone surrogate. `max_body` is validated `>= 0`; 0 returns empty bodies
   flagged as truncated. Only rows that were actually cut carry
   `truncated: true`, so the field itself costs nothing on untouched rows.
   Retrieval is unchanged: `GET /api/messages?since=<id-1>&limit=1` returns the
   full row.

7. **Paging metadata is preview-proof.** `_preview` rewrites only
   `messages[i].body` and adds `truncated`; `has_more`, `latest_id` and
   `archive_from_head` pass through as computed.

## Alternatives considered

- **A `fields=` selector** (GraphQL-ish) - more flexible, more surface to test
  and document; the issue asks for three specific switches.
- **Truncating in the CLI/MCP only** - would not reduce bytes on the wire and
  would duplicate the logic per transport.
- **Adding `compact` to the message body** - mixes a rendering option into
  stored data and into `client_ref` replay semantics.
