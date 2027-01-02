# Spec Delta

## Purpose

One canonical claim key per file, so aliases of one path contend instead of
both winning.

## ADDED Requirements

### Requirement: Explicit file claims are canonicalized

Clients SHALL turn a `file:<path>` claim name into `file:<absolute real path>`
before acquire, renewal, wait and release: expand `~`, join a relative path to
the caller's base, resolve existing symlinks and normalize the path even when
its final component does not exist. Keys without the `file:` prefix SHALL be
sent unchanged. Case SHALL be preserved.

#### Scenario: Aliases contend for one claim
- **WHEN** one client acquires `file:/work/a.md` and another asks for `file:./a.md` from `/work`
- **THEN** the second gets the existing 409 conflict with the holder and remaining TTL

#### Scenario: Ordinary keys are unchanged
- **WHEN** a client acquires `build`
- **THEN** the key sent is exactly `build`

#### Scenario: Renewal, wait and release use the same key
- **WHEN** an agent renews, waits for and releases the claim it acquired through an alias
- **THEN** every request carries the canonical key

### Requirement: Relative paths need an absolute base

The CLI SHALL resolve a relative `file:` path against its working directory.
The MCP tools SHALL accept `base` and SHALL refuse a relative path without an
absolute base. A key whose canonical form exceeds 200 characters SHALL be
refused, never truncated.

#### Scenario: MCP without a base
- **WHEN** an MCP caller passes `file:./a.md` with no `base`
- **THEN** the call returns `invalid_claim` and sends no request

#### Scenario: Overlong key
- **WHEN** the canonical key is longer than 200 characters
- **THEN** the call returns `invalid_claim` and sends no truncated key

### Requirement: A legacy claim can still be released

On a 404 for the canonical key, release SHALL retry the exact name as given.
The retry SHALL run only when the exact key differs from the canonical one.

#### Scenario: Claim stored under the old key
- **WHEN** a claim exists under `file:./legacy.md` and its owner releases `file:./legacy.md`
- **THEN** the canonical release returns 404 and the exact-key release frees the claim

#### Scenario: Canonical claim exists
- **WHEN** the canonical claim is released successfully
- **THEN** no second request is made
