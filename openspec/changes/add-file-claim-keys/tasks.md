# Tasks

## 1. Client

- [x] 1.1 Add `canonical_claim_name` and `claim_release_path` to `board_client.py`; verify absolute, relative, home, dot-dot, trailing-slash and missing-final-component aliases give one key, and ordinary keys are unchanged.
- [x] 1.2 Refuse an empty path, a relative path without an absolute base and a canonical key over 200 characters; verify nothing is truncated and no request is sent.
- [x] 1.3 Verify an existing symlink resolves to the same key as its target (skipped where the host cannot create symlinks).

## 2. CLI and MCP

- [x] 2.1 Use the helper for `claim_acquire` (including `--wait-s` renewal and polling), and for `claim_release`; verify the CLI resolves relative paths against its working directory.
- [x] 2.2 Add `base` to the MCP `claim_acquire` and `claim_release` tools; verify a relative path without an absolute base returns `invalid_claim` without a request.
- [x] 2.3 On a 404, retry the exact legacy key on release; verify a canonical success makes one request.
- [x] 2.4 Verify two owners with different aliases of one file get the 409 conflict and remaining TTL.

## 3. Docs and checks

- [x] 3.1 Document the canonical key, the shared-filesystem assumption and the legacy release path in `README.md`, `SKILL.md` and the tool docstrings.
- [x] 3.2 Run the full test suite, and a real HTTP flow on a temporary port (acquire, alias conflict, release, legacy release).
