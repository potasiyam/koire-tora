# Design

## Decision 1: normalize in the client, keep the server exact-key

The server cannot know which directory a relative path belongs to, and a path
is only meaningful on the filesystem that resolves it. `board_client` is shared
by the CLI and the MCP server, so the helper lives there and the REST API stays
unchanged. `db.claims` keeps a primary key on the exact name.

## Decision 2: only `file:` keys are touched

Ordinary coordination keys (`build`, `gpu`, `channel:7`) are opaque strings.
Normalizing them would break live claims and surprise callers. An explicit
`file:` prefix is the caller saying "this is a path".

## Decision 3: `base` is explicit over MCP

The CLI runs in the caller's shell, so `os.getcwd()` is the caller's directory.
An MCP server is started by a host and may sit in any directory, so a relative
path without an absolute `base` is refused instead of silently resolved
against the server's cwd. `base` itself must be absolute.

## Decision 4: refuse, never truncate

The board caps a claim name at 200 characters (`app.ClaimIn.name`). A
canonical key over the limit is an error (`invalid_claim`), because truncation
could map two files onto one key.

## Decision 5: legacy release fallback

`claim_release` first releases the canonical key. On a 404 it retries the exact
name as given, which frees a claim acquired before normalization. The fallback
runs only when the two keys differ, so a normal release makes one request.

## Decision 6: case is preserved

The helper never case-folds. On Windows the filesystem itself reports the true
case of existing components; missing components keep the caller's case. Two
clients agree only when they resolve on the same filesystem - the documented
assumption.
