# Tasks

## 1. Timing middleware

- [x] 1.1 Add middleware in `app.py` with in-memory per-endpoint counters (count, p50, p95) and a 60 s flush to `data/metrics.log`; verify by hitting endpoints, waiting for a flush, and reading a summary line with counts and percentiles.
- [x] 1.2 Verify instrumentation adds no DB writes: compare `board.db` mtime/size and event count before and after a flush.

## 2. Conflict log

- [x] 2.1 Append `ts=... agent=... claim=... holder=...` to `data/conflicts.log` on every 409 from claim acquire; verify by provoking a conflict and reading the line, then confirming the API still returns 409.

## 3. Docs

- [x] 3.1 Document both log files and their formats in `README.md`; verify the documented paths exist after a short run.
