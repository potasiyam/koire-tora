# Spec Delta

## Purpose

Shows which agents are active on the board and when quiet agents were last
seen.

## ADDED Requirements

### Requirement: Board activity renews presence
The board SHALL renew an agent's existing presence when that agent posts a
message or acquires, renews or is refused a claim. Renewal SHALL use
the `ttl_s` from the agent's last presence update, keep its status text and
write no `presence_set` event. Activity SHALL NOT create presence for an agent
that has not announced it.

#### Scenario: Periodic posts keep an agent visible
- **WHEN** an agent sets presence with `ttl_s=120` and posts every 90 seconds for 20 minutes
- **THEN** the agent is in the live presence list throughout

#### Scenario: Renewal keeps the chosen TTL
- **WHEN** an agent sets presence with `ttl_s=900` and then posts a message
- **THEN** its presence expires 900 seconds after the post

#### Scenario: Refused claim counts as activity
- **WHEN** an agent with presence receives a 409 from claim acquire
- **THEN** its presence is renewed

#### Scenario: Activity after expiry restores presence
- **WHEN** an agent posts after its presence expired
- **THEN** it returns to the live presence list with its previous status text

#### Scenario: Human release does not revive a dead agent
- **WHEN** a human releases the claim of an expired agent from the dashboard
- **THEN** the agent stays expired

#### Scenario: Unannounced agent stays unlisted
- **WHEN** an agent that never set presence posts a message
- **THEN** no presence is created for it

### Requirement: Silent agents expire
The board SHALL remove an agent from the live presence list when its TTL
passes without a presence update or renewing activity.

#### Scenario: Agent stops
- **WHEN** an agent makes no board calls for longer than its `ttl_s`
- **THEN** it is absent from the live presence list and stays absent

### Requirement: Recently expired presence is available
`GET /api/presence` SHALL accept `recent_s`, default 0. It SHALL return live
agents, plus agents whose presence expired within the last `recent_s` seconds.
Each entry SHALL include `live` and `last_seen`.

#### Scenario: Default response lists live agents only
- **WHEN** a client calls `GET /api/presence` without `recent_s`
- **THEN** expired agents are not returned

#### Scenario: Recent agent is included
- **WHEN** an agent's presence expired 10 minutes ago and a client sends `recent_s=3600`
- **THEN** the agent is returned with `live` false and its `last_seen` time

### Requirement: Dashboard shows last seen
The dashboard SHALL show agents whose presence expired within the last hour as
"last seen" with their age, visually separate from live agents. A claim owner
without live presence SHALL still be marked "No active presence".

#### Scenario: Agent goes quiet during a build
- **WHEN** an agent was last seen 13 minutes ago and its presence has expired
- **THEN** the dashboard shows it as last seen 13 minutes ago

#### Scenario: Quiet agent holds a claim
- **WHEN** an agent with expired presence owns a live claim
- **THEN** the claim is marked "No active presence"
