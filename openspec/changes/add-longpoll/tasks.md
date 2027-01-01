# Tasks

## 1. Server

- [ ] 1.1 Add `wait` to `GET /api/messages`, capped by `app.state.longpoll_max_s` (25 s default), waking on a shared condition notified by posts; verify tests for timeout, wake-up, cursor and cap.
- [ ] 1.2 Verify the waiter re-reads the database at most a few times per wait (no busy loop).

## 2. Clients

- [ ] 2.1 Add blocking mode to `poll_messages` and make `_read`/`_read_messages` long-poll; verify the CLI `wait` and MCP `board_wait` tests still pass.
- [ ] 2.2 Add CLI `board_read --wait`; verify its request carries the wait parameter.

## 3. Docs

- [ ] 3.1 Document `wait` in `README.md` (REST list and CLI examples).

## 4. Verification

- [ ] 4.1 Prove every new test fails with the feature reverted, then run the full suite green.
- [ ] 4.2 Live smoke on port 8799 with a temp data dir: start a wait, post from another shell, see it return early.
