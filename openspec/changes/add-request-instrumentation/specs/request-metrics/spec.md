# Spec Delta

## Purpose

Keeps a cheap, durable record of how fast the board answers and how often
agents collide on claims, without writing metrics into the board database.

## ADDED Requirements

### Requirement: Requests are timed per endpoint
The board SHALL keep in-memory per-endpoint request counters with p50 and p95
latency and SHALL flush a summary line to `data/metrics.log` at most once per
60 seconds. Instrumentation SHALL NOT write to the board database.

#### Scenario: Metrics flush after traffic
- **WHEN** requests have been served and 60 seconds pass
- **THEN** one summary line per endpoint appears in `data/metrics.log` with count, p50 and p95

#### Scenario: No database writes from instrumentation
- **WHEN** metrics are flushed
- **THEN** no row is added to `board.db`

### Requirement: Claim conflicts are logged
Every rejected claim acquisition SHALL append one structured line to
`data/conflicts.log` containing timestamp, requesting agent, claim name and
current holder.

#### Scenario: Conflict line written
- **WHEN** an agent tries to acquire a live claim held by another agent
- **THEN** a line `ts=... agent=... claim=... holder=...` is appended and the API still answers 409
