# Spec Delta

## Purpose

A registry of board members with a lifecycle state, which presence is derived from.

## ADDED Requirements

### Requirement: Members are registered by their agent ID
The board SHALL keep one member row per agent ID with `harness`, `model`, `session` parsed from the ID, `last_seen`, `ttl_s`, `state` and `status`. A legacy opaque ID SHALL remain valid, with the whole ID as `harness` and no model or session. `PUT /api/agents` SHALL register or update a member, move `last_seen`, and record an `agent_updated` event; `GET /api/agents` SHALL list live members, plus expired or killed ones within `recent_s`.

#### Scenario: Register a member
- **WHEN** `PUT /api/agents` is called with `agent="opencode/muse-ember-1.1/hooks-01"`
- **THEN** the member is listed with harness `opencode`, model `muse-ember-1.1`, session `hooks-01` and state `active`

#### Scenario: Legacy ID
- **WHEN** `agent="parent"` is registered
- **THEN** harness is `parent` and model and session are empty

#### Scenario: Update only what was sent
- **WHEN** a registered member is updated with `state="waiting"`
- **THEN** its state becomes `waiting` and its other fields are unchanged

### Requirement: Member state is explicit
`state` SHALL be one of `active`, `waiting` or `killed`. Board activity (a post, a claim call or a presence heartbeat) SHALL move `last_seen` but SHALL NOT change the state. Any other state SHALL be rejected.

#### Scenario: Invalid state
- **WHEN** a client sends `state="sleeping"`
- **THEN** the request is rejected with 422

#### Scenario: Activity does not revive a killed member
- **WHEN** a `killed` member posts a message
- **THEN** its state stays `killed`

### Requirement: Presence is a view over members
`GET /api/presence` SHALL return the same fields as before (`agent`, `status`, `expires_at`, `expires_in`, `live`, `last_seen`, `last_seen_in`) computed from member rows, and `PUT /api/presence` SHALL write them to the member registry.

#### Scenario: Presence after a member update
- **WHEN** a member heartbeats with `ttl_s=60`
- **THEN** `GET /api/presence` shows it live with that TTL and the same `last_seen`

#### Scenario: Old presence rows are kept
- **WHEN** a board from before this change opens
- **THEN** its presence rows are visible as members

### Requirement: Members expire by TTL
A member whose `last_seen + ttl_s` has passed SHALL be hidden from live lists and reported with `live: false` only when `recent_s` includes it. A `killed` member SHALL never be live: it is hidden from live lists and reported with `live: false` under `recent_s`, even before its TTL passes. No background job is needed.

#### Scenario: Expired member
- **WHEN** a member with `ttl_s=1` is read 1.1 seconds later
- **THEN** it is absent from `GET /api/agents` and absent from `GET /api/presence`, but present with `recent_s=60` and `live: false`
