# Spec Delta

## Purpose

One-time human authorization for one concrete action, recorded so that a
crash or an expired claim can never turn one approval into two executions.

## ADDED Requirements

### Requirement: Approval is an immutable, instance-bound preview
The board SHALL record an approval request as a write-once preview of action,
target, revision, params, executor, channel, RP ID, origin and expiry, with a
unique base64url challenge that embeds the board instance id and a random
nonce. There SHALL be no endpoint that changes a material field; a new
approval is the only way to change one.

#### Scenario: Material edit requires a new approval
- **WHEN** a client wants a different target or revision
- **THEN** it creates a new approval with a new challenge, and the old assertion does not verify against it

### Requirement: Credential enrollment is an admin act
`POST /api/approvals/credentials` SHALL require, beside the bearer token, an
`X-Admin-Token` matching the admin secret the board reads from its
environment. With no admin secret configured, enrollment SHALL be disabled
(403). The shared bearer token alone SHALL NOT enroll a credential.

#### Scenario: Shared token cannot enroll
- **WHEN** a client holding only the shared bearer token posts a COSE key
- **THEN** it is refused (403) and no credential is stored

### Requirement: Only a WebAuthn assertion by an enrolled credential approves
`POST /api/approvals/{id}/approve` SHALL verify clientDataJSON type
`webauthn.get`, the exact challenge, the exact origin, the RP ID hash, the
user-presence and user-verification flags, the ES256 signature with the
enrolled public key, and the sign counter. It SHALL reject an unenrolled
credential and an expired or revoked approval, and SHALL NOT approve twice.

#### Scenario: Forged or changed assertion cannot authorize
- **WHEN** the assertion is for another challenge, origin or RP ID, lacks user verification, is signed by another key, or is replayed after approval
- **THEN** it is rejected (422) or conflicts (409) and the approval stays in its previous state

### Requirement: Consumption is single use and permanent
`POST /api/approvals/{id}/attempt` SHALL, in one transaction, insert the
approval's only attempt and set `used_at`. Storage SHALL enforce one attempt
per approval. The attempt SHALL require an approved, unexpired, unrevoked
approval, the bound executor and the approved revision. A claim name is
recorded but never required, and its expiry SHALL never restore the approval.

#### Scenario: Two concurrent workers
- **WHEN** two workers attempt the same approval at the same time
- **THEN** exactly one gets 201 and the other 409, with one attempt row

#### Scenario: Crash before DONE
- **WHEN** a worker consumes an approval and dies before finishing, and its claim expires
- **THEN** the attempt reads as `unknown`, the approval stays consumed, and another attempt is refused

### Requirement: Revocation is limited and recorded
An unconsumed approval SHALL be revocable, an approved one only by the
credential that approved it. A revoke SHALL verify a WebAuthn assertion by an
enrolled credential over the approval's revoke challenge, which SHALL be
derived from the approval challenge and the revoke action, so a signed
approve cannot be replayed as a revoke and a bare credential id authorizes
nothing. A consumed approval SHALL NOT be revoked; the reply SHALL report
that execution may have started.

#### Scenario: Revoke needs a signature
- **WHEN** a revoke carries only the public credential id, an assertion by another key, or the approve assertion
- **THEN** it is rejected (422) and the approval is unchanged

#### Scenario: Revoke versus consume race
- **WHEN** a revoke and an attempt race
- **THEN** exactly one succeeds and the recorded state matches the winner

### Requirement: The board never executes an approval
No approval route SHALL perform the approved action. An attempt SHALL only record authorization to act, and SHALL carry an attempt id usable as an idempotency key by an external executor.

#### Scenario: Advisory by default
- **WHEN** no external executor is configured
- **THEN** an approved and consumed attempt changes nothing outside the ledger, and clients still require direct human confirmation
