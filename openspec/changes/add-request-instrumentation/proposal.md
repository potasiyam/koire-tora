# Proposal

## Why

The board has no latency numbers and no record of claim conflicts, so
"is it slow?" and "how often do agents collide?" are answered from memory.
Locked decision 9 says measure for one week before optimizing; this change
starts that clock immediately and is independent of the event-log work.

## What Changes

- Add timing middleware: in-memory per-endpoint request counters with
  p50/p95, flushed every 60 s to `data/metrics.log`. No DB writes from
  instrumentation.
- Log claim conflicts as one structured line (ts, agent, claim, holder) to
  `data/conflicts.log`.
- No API, schema or MCP changes; no new dependencies.

## Capabilities

### New Capabilities
- `request-metrics`: cheap, file-based observability of request latency and
  claim conflicts for the local board.

### Modified Capabilities

## Impact

- Code: `app.py` (middleware + conflict log hook), `db.py` (conflict raises
  carry holder info already), `tests/` (metrics flush, conflict line).
- Data: two log files under `data/`; no schema change.
- APIs: none (unchanged).
- Dependencies: none new.
- Overlap with `add-event-log-and-status`: `claim_conflict` events are live
  history; `conflicts.log` is the durable measurement sample that survives
  retention. Both are intentional.
