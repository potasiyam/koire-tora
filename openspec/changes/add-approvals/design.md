# Design

## Context

Claims (`db.py`) are name/owner/expiry rows with lazy expiry. `acquire_claim`
takes over a lapsed claim and records `claim_expired`. A worker that dies
after acting but before posting DONE therefore leaves no trace that the action
ran. `events` is the only audit trail. The board serves CLI, MCP and dashboard
with one bearer token, all as the same OS user.

## Goals / Non-Goals

**Goals:**
- A one-time human authorization bound to one exact action.
- Crash-safe: consumption and its attempt row commit together.
- No automatic retry, ever, after consumption.
- Enforce single use in storage, not in worker code.

**Non-Goals:**
- Isolating the approval surface from the agent-writable workspace. That is a
  deployment boundary this phase only documents.
- A registration ceremony and UI. Credentials are enrolled from a COSE key.
- Executing the action. No route has a side effect beyond the ledger.
- Replacing claims. A worker still takes a claim to act now.

## Decisions

1. **Two primitives, two tables.** Proof of human origin (`approvals`) and
   running the attempt (`approval_attempts`) have different failure modes: a
   valid signature can be replayed, and a consumed approval can have an
   unknown outcome. `claims` gains no columns.
2. **Single use in the schema.** `UNIQUE(approval_id)` on attempts plus one
   `BEGIN IMMEDIATE` transaction that inserts the attempt and sets
   `used_at = ? WHERE used_at IS NULL`. Two concurrent workers produce one
   201 and one 409; a revoke/consume race has one winner.
3. **Consume before execute.** The attempt row is the idempotency key a
   future executor passes to the external system. A crash after consumption
   can only be reconciled, never retried.
4. **Unknown is a state, not an absence.** An attempt still `started` whose
   claim is gone or expired is displayed as `unknown` (derived at read time,
   the stored row is not rewritten). It needs a fresh approval to retry.
5. **Challenge binds the instance.** The signed challenge embeds the board
   instance id (a file in the data directory) and a random nonce, and approve
   rejects an approval whose stored instance is not the running board's, so
   an assertion for one board is not accepted by a copy of its database. A
   copy of the whole data directory (instance file included) still shares the
   id: the binding is against a database copy, not a full data-dir clone.
6. **One algorithm, checked strictly.** ES256 only; origin exact; RP ID hash
   from the RP ID stored on the approval; UP and UV required; sign counter
   regression rejected when both values are non-zero (passkeys may always
   report 0).
7. **Revocation is a credential act.** The approving credential may revoke
   until consumption; after it, the answer is 409 "execution may have
   started" and the record is unchanged.
8. **Advisory until the surface is trusted.** The token can still create
   approvals and enroll keys; the verifier and ledger are in the same
   workspace as the agents. Clients keep direct human confirmation.

## Risks

- A shared token can enroll a key. Mitigated only by the documented boundary
  limitation, not by v1 code.
- WebAuthn origin defaults to `http://localhost:8765`; a board served
  elsewhere must set `KOIRE_TORA_ORIGIN`/`KOIRE_TORA_RP_ID`.
