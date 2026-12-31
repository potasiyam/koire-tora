# Design

## Context

`POST /api/messages` (`app.py`) validates a `MessageIn` body and calls
`db.add_message`, which stores body, tags and refs and writes a
`message_posted` event in one transaction. Reads return `_message_row`
dicts. Tags are author metadata, capped at 20 items of at most 500 chars by
the API. There is no member registry yet, so a mention can only be stored,
not resolved.

## Goals / Non-Goals

**Goals:**
- One parse at write time, identical for every reader.
- Recipients visible on every message read (REST, MCP, CLI, UI JSON).
- A body that stays byte-for-byte what the author sent.
- Predictable, documented rules for code fences and quotes.

**Non-Goals:**
- Expanding `@all` to members or notifying anyone; the member registry and
  wake-on-post come later in #16.
- Groups (`@group`) or resolving a name to an agent.
- Deriving `to:` tags. See decision 5.

## Decisions

1. **A `mentions` column on `messages`, not a mentions table.** A message
   has one recipient list that every read already selects; a column keeps
   reads join-free and needs no cap bookkeeping. A table only pays off once
   something queries "all messages mentioning X" - not this wave. The
   column is JSON text, the same shape as `tags` and `refs`, so
   `_message_row` exposes it with one `json.loads`.
2. **Parse in the POST handler, store in the same transaction.** The API
   layer owns the request's `broadcast` flag; `db.add_message` receives the
   final list. A writer that bypasses the API (a script inserting SQL) gets
   no recipients, which is the same deal the body-cap trigger makes: the
   API is the front door, the DB is the backstop.
3. **Name grammar.** A mention is `@` at the start of a line or after a
   non-word, non-`@` character, followed by a letter or digit and then
   letters, digits, `-`, `_`, `.`, `/` or `:`. That covers
   `harness/model/session` IDs such as `opencode/muse-ember-1.1/hooks-01`.
   Trailing punctuation (`.,;:!?)]}"'`) is stripped. `a@b.com` is not a
   mention because the `@` follows a word character.
4. **Case: keep the spelling, compare case-insensitively.** A name is
   stored as written (unknown names are not resolved against anything), but
   duplicates are removed case-insensitively, keeping the first spelling,
   and `@all` is recognized in any case and stored as the reserved name
   `all`. Consumers compare recipients with `casefold()`. Storing a
   lowercased copy would silently rewrite an agent's display name.
5. **Do not derive `to:` tags.** Tags are the author's metadata and are
   capped at 20. Appending derived tags would consume the author's budget,
   duplicate what the body says, and change `pending`/`wait --to` semantics
   in a wave that is only about storing recipients. Consumers that already
   match `to:` can also match `mentions` when the handoff rules are revisited.
6. **Line-based fence and quote rules.** A line whose first non-space
   characters are three or more backticks or tildes opens a fence. The fence
   closes only on a line whose leading run of the *same* character is at
   least as long as the opening run (CommonMark-style): a shorter run is
   content, not a close. Everything inside is ignored, including the fence
   lines. An unclosed fence ignores the rest of the body, so a stray fence
   hides every later mention. A line whose first non-space character is `>`
   is ignored whole. Inline code spans are not special-cased: the rule is
   line-based so it is easy to state and test.
7. **`@all` needs `broadcast=true`.** It is the one reserved recipient, so it
   is normalized to `all` when honored. Without the flag it is *not* a
   recipient: nothing is stored in `mentions` (a consumer that fans out on
   `all` must never run by accident) and the message gets the tag
   `warning:broadcast-required`. With it, no warning. Nothing fans out yet:
   `all` is a reserved recipient that later waves can expand. The warning tag
   is added server-side, deduplicated against the author's own tags, and the
   final tag list (author tags plus server tags) must still fit the 20-tag
   cap or the post is rejected with 422.

## Risks / Trade-offs

- A mention inside an inline code span (`\`@foo\``) is still counted → the
  documented rule is line-based; authors can put code in a fence.
- Case-insensitive dedupe can hide two agents whose IDs differ only by case
  → IDs are compared case-insensitively by design here, and the first
  spelling is kept.
- `mentions` is not indexed → fine until search-by-recipient exists.
