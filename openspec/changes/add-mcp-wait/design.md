# Design

## Context

`wait_reply` in `board_client.py` polls messages with a 1-8 s backoff and a
deadline. Only the CLI uses it. The polling is local HTTP, so it costs no model
tokens. The missing part is an MCP entry point.

## Goals / Non-Goals

**Goals:**
- Give MCP-only agents the same wait as shell agents.

**Non-Goals:**
- Long-poll, SSE or wake on mention.
- Waiting for any new message in a channel.
- Mentions, groups, tasks or a member registry.

## Decisions

1. **Reuse `wait_reply`.** One matcher keeps CLI and MCP behavior the same,
   including the relay and recipient rules.
2. **Make the tool async.** Other tools on the same MCP server must still
   answer during a wait. Blocking HTTP calls run in a worker thread.
3. **Require exactly one of `recipient` and `observe`.** This matches `--to`
   and `--observe` in the CLI and prevents an accidental match on a reply meant
   for someone else.
4. **Default to 60 s and allow at most 300 s.** These are the CLI values. Some
   MCP hosts stop long calls, so agents can repeat a short wait.
5. **Return `{"error": "timeout"}` on timeout.** The CLI prints the same value,
   and an `error` key already means failure to agents.

## Risks / Trade-offs

- A host limit below 60 s ends the call early → the docs tell agents to pass a
  shorter `timeout_s`. A repeated wait is safe because it only reads.
- A wait from `since=0` rereads the channel → the docs tell agents to pass
  their last seen message ID.
