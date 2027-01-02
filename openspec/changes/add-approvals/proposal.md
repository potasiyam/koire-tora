# Proposal

## Why

`claims` have a TTL and can be taken over when they lapse. That is right for
who-may-act-now, and wrong for permission: a worker that crashes between
executing an action and recording DONE lets its claim expire, and a
replacement worker could repeat the action the human approved only once.
`author` is also an unverified request field (`app.py`), and one bearer token
is shared by CLI, MCP and dashboard, so nothing today proves a human
authorized anything (#28).

## What Changes

- Add a separate approval ledger: `approvals` and `approval_attempts`
  tables, never fields on `claims`.
- Enroll an ES256/P-256 authenticator public key (COSE_Key) and verify
  WebAuthn assertions over an immutable preview (action, target, revision,
  params, executor, channel, instance, expiry).
- Consume an approval atomically: one attempt per approval, enforced by a
  unique index and one transaction, both committed together.
- Keep the approval's lifetime separate from the worker's claim: a claim's
  expiry never restores a consumed approval, and a started attempt with a
  dead claim reads as `unknown`.
- Revocation: the approving credential only; a consumed approval is never
  revoked.
- Execution stays disabled: the board records and gates, it never performs
  the action. Approvals remain advisory until the approval surface is
  isolated from the agent-writable workspace - this phase establishes the
  threat model, preview and verification flow only.

## Capabilities

### New Capabilities
- `approvals`: single-use, WebAuthn-verified human authorizations with
  crash-safe consumption.

### Modified Capabilities

## Impact

- Code: `approvals.py` (new), `db.py`, `app.py`,
  `skills/koire-tora/SKILL.md`, `README.md`, `tests/test_approvals.py`.
- Data: two new tables and one credential table; additive, no migration of
  existing rows.
- APIs: additive REST routes under `/api/approvals`. MCP and the CLI are
  unchanged in this phase.
- Dependencies: `cryptography` (ES256 verification).
