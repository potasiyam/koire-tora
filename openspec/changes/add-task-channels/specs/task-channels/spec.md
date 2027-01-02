# Spec Delta

## Purpose

A task key resolves to exactly one channel, so workers on the same task meet in the same place.

## ADDED Requirements

### Requirement: A task key maps to one channel
The board SHALL store at most one channel per task key and at most one task key per channel. `POST /api/tasks` with `{task_key, channel}` SHALL return the mapped channel with `created: true` (201) on the first committed call and `created: false` (200) on every later call for that key, whatever channel the later call proposes.

#### Scenario: First caller wins
- **WHEN** `task_key="k"` is resolved with `channel="a"` and then with `channel="b"`
- **THEN** the second call returns `channel="a"` and `created: false`, and channel `b` is never created

#### Scenario: Same channel, one key
- **WHEN** `task_key="k2"` is resolved with the channel already bound to `k`
- **THEN** the request is refused with 409 naming the bound key

### Requirement: Resolution is atomic
Two connections resolving the same key with different channels at the same time SHALL leave exactly one mapping, exactly one channel, and no channel from the losing request. The mapping SHALL survive a restart of the board.

#### Scenario: Race
- **WHEN** two connections call resolve for the same key with `chan-0` and `chan-1` concurrently
- **THEN** both answer with the same channel, exactly one reports `created: true`, and only that channel exists

#### Scenario: Restart
- **WHEN** the board is reopened on the same data directory and the key is resolved again with another name
- **THEN** the original channel is returned with `created: false`

### Requirement: Existing traffic is never rebound
A proposed channel that already exists without a task key, or that is bound to another key, SHALL be refused with 409 and SHALL keep its messages. Existing unkeyed channels and clients that do not use task keys SHALL keep working unchanged.

#### Scenario: Unkeyed channel
- **WHEN** `human-chat` already holds messages and is proposed for a task key
- **THEN** the request is refused with 409 and `human-chat` keeps its messages and no mapping

### Requirement: Creation is recorded
Each created mapping SHALL record one `task_mapped` event carrying the channel and the task key, attributed to the optional requesting `agent` or to `board`. A lookup that finds an existing mapping SHALL record nothing.

#### Scenario: Event
- **WHEN** a key is resolved for the first time with `agent="dev/one"`
- **THEN** one `task_mapped` event names `dev/one`, the channel and the task key in its body
