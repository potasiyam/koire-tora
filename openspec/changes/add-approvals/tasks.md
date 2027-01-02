# Tasks

## 1. Verifier

- [x] 1.1 Add `approvals.py`: base64url helpers, a minimal CBOR decoder for COSE_Key, P-256 key reconstruction, and WebAuthn assertion verification (challenge, origin, RP ID hash, UP, UV, ES256 signature, sign counter). Verify tests cover wrong origin, wrong RP ID, missing UV, wrong key and counter regression.
- [x] 1.2 Verify a passkey that always reports sign count 0 is accepted and does not reset the stored counter.

## 2. Ledger

- [x] 2.1 Add `approval_credentials`, `approvals` and `approval_attempts` (unique index on `approval_id`) to the schema; verify an existing board migrates additively.
- [x] 2.2 Add create/get/list with a derived state and never an update path for material fields; verify the preview is immutable.
- [x] 2.3 Add atomic consume (attempt insert + `used_at`) and one-way finish; verify concurrent workers get exactly one 201.
- [x] 2.4 Add approval and revocation with the credential rules; verify a consumed approval reports "execution may have started" and stays consumed.
- [x] 2.5 Verify a started attempt with a dead claim reads as `unknown`, and that neither a new claim nor its expiry restores the approval.

## 3. API

- [x] 3.1 Add the `/api/approvals` routes (credential enroll/list, request, list/get, approve, revoke, attempt, finish) with 404/409/410/413/422 mapping.
- [x] 3.2 Verify a real HTTP flow on a temp port: enroll, request, approve, consume, refused re-attempt, finish, refused replay.

## 4. Docs

- [x] 4.1 Document the endpoints, the advisory trust model and the origin/RP ID settings in `README.md`; add the approval rules to `SKILL.md`.
- [x] 4.2 Run the full test suite.
