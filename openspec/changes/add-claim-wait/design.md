# Design

## Context

`POST /api/claims` acquires or returns 409. Each 409 writes a
`claim_conflict` event and a line in `conflicts.log`. Routes are synchronous
and share a 40-thread pool. The client HTTP timeout is 15 s.
`poll_messages` in `board_client.py` already polls with a deadline.

## Goals / Non-Goals

**Goals:**
- Bridge short holds such as a push or merge.
- Leave no state behind after a timeout.
- Keep conflict history useful as a measurement.

**Non-Goals:**
- Fair ordering between waiters.
- Holds of 15 minutes or more. A scheduled retry fits those better.
- Extending the holder's lease.

## Decisions

1. **Wait in the client.** A server-side wait would hold one of the 40
   threads for each waiter and exceed the 15 s HTTP timeout. It could also
   grant a claim to a client that already disconnected. REST callers can use
   the same loop:

   ```
   deadline = now + wait_s
   while True:
       claims = GET /api/claims
       held = a live claim named <name> owned by someone else
       if not held:
           result = POST /api/claims
           if result is not 409: return result
           if now >= deadline: return result
       elif now >= deadline:
           return POST /api/claims          # the standard 409
       sleep(min(1s, remaining)); then 2s steps
   ```
2. **Poll `GET /api/claims`, then acquire.** Repeating the `POST` would write
   a conflict event and a log line on each attempt. The client sends the
   `POST` only when the claim is absent, expired or already its own.
3. **Finish with one acquire attempt.** At the deadline the client sends one
   `POST`. It returns the claim, or the standard 409 with its one event.
4. **Continue after a lost race.** If another waiter wins between the read and
   the `POST`, that 409 is a real conflict and is recorded. The waiter
   continues until its deadline.
5. **Poll after 1 s, then every 2 s.** The board is local and the read is
   small. A longer backoff would miss short gaps between holders.
6. **Limit `wait_s` to 300.** This matches the CLI `wait` limit. The docs
   recommend 60 or less over MCP, because some hosts stop long tool calls.
7. **Use no queue.** FIFO needs waiter rows, ordering and cleanup for waiters
   that die. Add it only if starvation is seen in practice.

## Risks / Trade-offs

- A waiter can starve under constant contention → the wait is bounded and the
  409 names the holder.
- An MCP host can drop a call while the wait continues, so the claim may be
  acquired with nobody using it → the tool is async and stops on
  cancellation. If the host sends none, the claim lapses at its TTL.
