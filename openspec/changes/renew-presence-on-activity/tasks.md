# Tasks

## 1. Data layer

- [ ] 1.1 Add nullable `presence.ttl_s` with a guarded migration and store it in `set_presence`; verify a new database and one created before this change both work.
- [ ] 1.2 Renew existing presence inside the message and claim transactions, including the conflict path; verify tests cover each action, the chosen TTL, an expired row, an unannounced agent and rollback.
- [ ] 1.3 Verify renewal writes no `presence_set` event and a replayed `client_ref` post changes nothing.

## 2. API

- [ ] 2.1 Add `recent_s`, `live` and `last_seen` to `GET /api/presence`; verify the default still returns live agents only and the time window is respected.

## 3. Dashboard

- [ ] 3.1 Request `recent_s=3600` and show expired agents as "last seen Xm ago"; verify in a browser with one live and one expired agent.
- [ ] 3.2 Use only live entries for the claim owner check; verify an expired owner still shows "No active presence".

## 4. Docs

- [ ] 4.1 Update `README.md`, `SKILL.md` and the `presence_set` docstring: which calls renew presence, and to set `ttl_s` for the longest quiet step; verify `tests/test_skill.py` passes.
- [ ] 4.2 Run the full test suite.
