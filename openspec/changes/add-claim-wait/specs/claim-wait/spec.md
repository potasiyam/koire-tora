# Spec Delta

## Purpose

Lets an agent wait a short, bounded time for a claim instead of skipping its
work.

## ADDED Requirements

### Requirement: Claim acquire supports a bounded wait
The `claim_acquire` MCP tool and CLI command SHALL accept `wait_s` from 0 to
300, default 0. With a positive value they SHALL acquire the claim when it
becomes free within that time. A wait SHALL NOT change the holder's lease.

#### Scenario: Claim is released during the wait
- **WHEN** an agent calls with `wait_s=5` and the holder releases after 2 seconds
- **THEN** the call returns the claim before the 5 seconds end

#### Scenario: Holder's lease expires during the wait
- **WHEN** the holder's TTL ends during the wait and it does not renew
- **THEN** the waiting agent acquires the claim

#### Scenario: Default fails at once
- **WHEN** an agent calls without `wait_s` for a held claim
- **THEN** the call returns the 409 conflict without waiting

#### Scenario: TTL starts at acquisition
- **WHEN** an agent waits 30 seconds and then acquires with `ttl_s=120`
- **THEN** the claim expires 120 seconds after acquisition

#### Scenario: Wait is out of range
- **WHEN** an agent passes `wait_s=301`
- **THEN** the call is rejected before any request reaches the board

### Requirement: Timed-out wait returns the conflict
When the wait ends without the claim, the call SHALL return the standard 409
conflict with `holder` and `remaining_ttl`. MCP and the CLI SHALL return it as
`{"error": 409, "detail": "<REST body as a JSON string>"}`, the same as a call
without a wait. It SHALL leave no waiter state and no changed TTL.

#### Scenario: Holder keeps the claim
- **WHEN** an agent calls with `wait_s=5` and the holder keeps the claim
- **THEN** the call returns the 409 conflict after about 5 seconds and the holder's expiry is unchanged

### Requirement: Waiting does not inflate conflict history
Checking a held claim during a wait SHALL NOT append a `claim_conflict` event
or a `conflicts.log` line. Each refused acquire SHALL still append one of
each.

#### Scenario: One conflict for a timed-out wait
- **WHEN** a wait times out while one holder keeps the claim throughout
- **THEN** exactly one `claim_conflict` event and one `conflicts.log` line are added

### Requirement: Board failures end the wait
The wait SHALL return a board error at once instead of waiting for the
deadline.

#### Scenario: Board becomes unreachable
- **WHEN** the board stops responding during a wait
- **THEN** the call returns the error without further attempts
