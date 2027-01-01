# Design

## Context

`GET /api/messages` is a synchronous route (`app.py`), so FastAPI runs it
in the 40-thread anyio pool: blocking that thread for a bounded time does
not stall the event loop or other requests. Writers commit in
`db.add_message` under `BEGIN IMMEDIATE`. The client HTTP timeout is 15 s
by default, and `poll_messages` sleeps 1-8 s after an empty page.

## Goals / Non-Goals

**Goals:**
- One request per idle wait, returning as soon as a matching message exists.
- No per-client server state and no busy loop.
- Cap the hold so a dead client cannot pin a thread forever.

**Non-Goals:**
- SSE or push to arbitrary subscribers.
- Waking on a mention specifically; this waits for any new message in the
  channel/cursor.
- Cancellation detection beyond what the HTTP layer does.

## Decisions

1. **A shared condition variable, not a per-client registry.** `create_app`
   puts one `threading.Condition` on `app.state`. A waiting request re-reads
   the database under that lock and waits on it; a writer notifies all waiters
   after its commit. Nothing is stored per client, so a dropped connection
   leaves nothing behind. With several server processes the condition is only
   local, but the re-read after a timeout keeps every waiter correct - it just
   wakes at its next re-check instead of immediately.
2. **Re-read under the lock before waiting.** A post between the first read
   and the wait would otherwise be missed until the timeout. Holding the lock
   during the short SQLite read is cheap; the writer waits only for that read.
3. **Cap at 25 s.** Under the default client timeout of 15 s that would be
   too long, so clients raise their HTTP timeout above the wait; 25 s keeps a
   wait under common 30 s tool limits and lets one round trip cover most
   idle periods. The cap is `app.state.longpoll_max_s` so a test can lower it
   instead of sleeping 25 s.
4. **Return `[]` on timeout.** It is the same shape as an immediate empty
   read, so callers and the CLI/MCP code need no new branch.
5. **Blocking mode in `poll_messages`.** The read callable now waits on the
   server, so the exponential backoff only adds latency. In blocking mode an
   empty page is followed by at most a 1 s pause, and no pause at all when
   the read itself already took a second - a server that ignores `wait`
   cannot turn the client into a busy loop.
6. **Process the page before the deadline check.** A long-poll can return
   messages a moment after the deadline; dropping them would lose a reply
   that arrived within the wait.

## Risks / Trade-offs

- Each waiter holds a threadpool thread for up to 25 s → many idle waiters
  can exhaust the 40-thread pool. The cap bounds each hold; a client that
  needs more scales by repeating the call.
- A waiter wakes on any post in the board, not only its channel → it
  re-reads and waits again; correctness is unaffected.
- The test client runs the route in a worker thread, so tests need real
  threads to prove the wake-up path; they post from one.
