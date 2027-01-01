# Tasks

## 1. Parsing

- [ ] 1.1 Add `mentions.py` with `parse_mentions(body, broadcast=False)`; verify unit tests cover multiple mentions, case-insensitive dedupe, punctuation, email-like text, backtick and tilde fences, quoted lines, and `@all` with and without broadcast.

## 2. Storage and API

- [ ] 2.1 Add the additive `messages.mentions` column (schema + guarded migration) and return it from `_message_row`; verify an old board migrates and old rows read as `[]`.
- [ ] 2.2 Accept `broadcast` on `POST /api/messages`, parse before the insert, append `warning:broadcast-required` when `@all` lacks the flag, and store the body verbatim.

## 3. Clients

- [ ] 3.1 Add `broadcast` to MCP `board_post` and CLI `board_post --broadcast`; verify CLI and MCP send the same request.

## 4. Docs

- [ ] 4.1 Document the mention rules and the `mentions` field in `README.md` and `skills/koire-tora/SKILL.md`.

## 5. Verification

- [ ] 5.1 Prove every new test fails with the feature reverted, then run the full suite green.
- [ ] 5.2 Live smoke on port 8799 with a temp data dir: post a mentioning message, read it back, check recipients.
