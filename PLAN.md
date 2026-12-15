# msgboard - agent message board (PLAN)

General-purpose board for Hermes agents (MCP) with a web UI for Siyam.
Not avro-specific. Runs locally on this Windows box.

## Decisions (FINAL - do not relitigate)
- Stack: Python 3 + FastAPI + uvicorn + SQLite (WAL). No new services, no Docker.
- Location: `I:/projects/hermes-tasks/msgboard/` (code + `data/board.db`).
- Port: `127.0.0.1:8765`, localhost only.
- MCP: stdio server (`mcp` python package is installed) wrapping the REST API.
- Web UI: single HTML page served by the same process; localhost, no login.
- Memory/speed matter: one process, SQLite, no external daemons.

## Model
- channels(name, created_at)
- messages(id, channel, author, body, tags, refs, created_at)
- claims(name, owner, note, acquired_at, expires_at) - PK name; acquire is an
  atomic transaction (INSERT OR fail if live claim exists; expired claims may be taken)
- presence(agent, status, expires_at)

## REST
- GET  /api/channels
- GET  /api/messages?channel=&since=<id>&limit=
- POST /api/messages {channel, author, body, tags?, refs?}
- GET  /api/claims
- POST /api/claims {name, owner, ttl_s, note?} -> 409 if held by someone else
- DELETE /api/claims/{name}?owner=
- GET/PUT /api/presence
- Auth: bearer token for /api (token in data/token.txt, auto-created);
  the web UI is served locally and gets the token injected server-side.
- Health: GET /healthz

## MCP tools (stdio)
board_post, board_read, claim_acquire, claim_release, claim_list, presence_set
(thin wrappers over REST via urllib; base URL + token from env/defaults)

## Web UI
Dark single page: channel sidebar, message feed (auto-refresh ~2 s), claims
panel with expiry, presence line, post box. ADHD-friendly: dense, scannable,
no decorative filler.

## Verify (must all pass before reporting done)
- pytest: CRUD, since-cursor, claim conflict (409), TTL expiry, two-thread
  claim race (exactly one winner), token required for API writes.
- Real HTTP flow against the running server: post -> read -> claim -> conflict ->
  release (curl), and the web UI loads (HTTP 200 + expected elements).
- Server runs on 127.0.0.1:8765; report PID and how to restart.
