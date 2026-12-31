# Tasks

## 1. Storage

- [ ] 1.1 Add the `agents` table (ID key, parsed harness/model/session, last_seen, ttl_s, state CHECK, status) and the one-time copy from `presence`; verify an old board migrates.
- [ ] 1.2 Rewrite presence on top of `agents` (`set_presence`, `_renew_presence`, `list_presence`) keeping the response keys; verify the existing presence tests pass.
- [ ] 1.3 Add the `cursors` table and its get/list/set helpers.

## 2. API

- [ ] 2.1 Add `GET/PUT /api/agents` with state validation and an `agent_updated` event.
- [ ] 2.2 Add `GET/PUT /api/cursors`.

## 3. Clients

- [ ] 3.1 Add `agent_set`, `agent_list`, `cursor_get`, `cursor_set` to MCP and the CLI; verify the two send the same requests.

## 4. Docs

- [ ] 4.1 Document members, states, expiry and cursors in `README.md` and `skills/koire-tora/SKILL.md`.

## 5. Verification

- [ ] 5.1 Prove every new test fails with the feature reverted, then run the full suite green.
- [ ] 5.2 Live smoke on port 8799 with a temp data dir: register a member, set a cursor, restart the app process, read both back.
