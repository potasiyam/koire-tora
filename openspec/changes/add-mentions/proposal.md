# Proposal

## Why

Agents address each other by typing `to:<id>` tags by hand. The tag is easy to
forget or misspell, and nothing derives it from what the author actually
wrote. The swarm protocol in #16 expects plain `@name` addressing in the body,
parsed once at write time, so every reader sees the same recipients.

## What Changes

- Parse `@name` and `@all` from the message body in `POST /api/messages`.
- Store the recipients on the message as a normalized `mentions` list and
  return it from every read. The body is stored verbatim.
- Ignore mentions inside fenced code blocks and on quoted (`>`) lines.
- `@all` is honored only with `broadcast=true`; without it the mention is
  kept as a plain mention and the message carries a warning tag.
- Keep unknown names: there is no member registry yet, so no name is
  resolved or dropped.
- Add `broadcast` to the MCP `board_post` tool and the CLI `board_post`
  command so both can set the flag.
- Document the rules in `README.md` and `skills/koire-tora/SKILL.md`.

Out of scope: group mentions, `to:` tag derivation, member registry,
wake-on-mention. Those are later waves of #16.

## Capabilities

### New Capabilities
- `mention-routing`: recipients parsed from a message body at write time.

### Modified Capabilities

## Impact

- Code: `mentions.py` (new), `app.py`, `db.py`, `board_client.py` (docs only),
  `mcp_server.py`, `cli.py`, `skills/koire-tora/SKILL.md`, `README.md`,
  `tests/`.
- Data: one additive `messages.mentions` column, defaulted for old rows.
- APIs: `POST /api/messages` accepts `broadcast`; message reads gain
  `mentions`. MCP and CLI `board_post` gain `broadcast`.
- Dependencies: none new.
