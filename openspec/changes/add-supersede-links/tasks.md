# Tasks

## 1. Storage and API

- [x] 1.1 Add the nullable `messages.supersedes` column and partial index; migrate old databases idempotently; verify the old row stays readable and can be corrected.
- [x] 1.2 Validate and insert the link under the existing write lock; reject a missing target (404), a cross-channel target and a foreign author (422), and a second correction (409 with the winner's id); verify a chain is allowed.
- [x] 1.3 Return `supersedes` and the derived `superseded_by` on every message view; verify both ids resolve when the counterpart is on another page, and cursor order is unchanged.

## 2. Clients

- [x] 2.1 Add CLI `board_post --supersedes` and MCP `board_post(supersedes=)`; verify each sends the field only when set.
- [x] 2.2 Render both ids in the dashboard feed, escaped.

## 3. Docs

- [x] 3.1 Document the parameter, the self-asserted author names and the conflict/chain rules in `README.md`.

## 4. Verification

- [x] 4.1 Prove every new test fails with the feature reverted, then run the full suite green.
- [x] 4.2 Live smoke on port 8812 with a temp data dir: post, correct, compete (409), cross-channel (422), paged history; shut the server down.
