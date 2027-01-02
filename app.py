"""koire-tora - FastAPI app: REST API + single-page web UI over SQLite.

Run:  python -m uvicorn app:app --host 127.0.0.1 --port 8765
"""
from __future__ import annotations

import hmac
import os
import secrets
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

import db
import mentions

BASE_DIR = Path(__file__).resolve().parent
TOKEN_PLACEHOLDER = "__MSGBOARD_TOKEN__"

# Mirrors db.STATUS_VALUES; storage enforces it too (design decision 4).
StatusValue = Literal["ACK", "NACK", "DONE", "BLOCKED", "NEEDS_HUMAN"]
# Mirrors db.AGENT_STATES; the agents table CHECK enforces it too.
AgentState = Literal["active", "waiting", "killed"]
CLIENT_REF_MAX = 200
# tags/refs are free-form metadata, not a payload: bound both the number of
# items and each item so a post cannot smuggle a 2 MB "tag" past the body cap.
# API-only limits - the DB triggers enforce the body cap, not these.
TAG_MAX_ITEMS = 20
TAG_MAX_LEN = 500
# Metrics label for requests that matched no route (their path is untrusted).
UNMATCHED_ROUTE = "<unmatched>"
# Longest a GET /api/messages?wait= request is held (#16). A client raises its
# HTTP timeout above the wait; the cap keeps a waiter under common tool limits.
MAX_LONGPOLL_S = 25.0
# Most requests that may block as long-poll waiters at once. Each waiter holds
# one anyio worker thread, and the pool has 40: unbounded waiters would starve
# every sync route, including POST /api/messages and /healthz. A read that
# cannot take a slot answers immediately with the current messages instead.
MAX_WAITERS = 8


def _utf8_renderable(value: Any) -> Any:
    """Make a value safe to JSON-render: replace lone surrogates.

    Pydantic rejects them, but its error payload echoes the offending input,
    and JSONResponse encodes with ensure_ascii=False - so the 422 response
    itself would raise UnicodeEncodeError (a 500).
    """
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    if isinstance(value, dict):
        return {_utf8_renderable(k): _utf8_renderable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_utf8_renderable(v) for v in value]
    return value


# --------------------------------------------------------------------------
# schemas
# --------------------------------------------------------------------------

class MessageIn(BaseModel):
    channel: str = Field(min_length=1, max_length=100)
    author: str = Field(min_length=1, max_length=100)
    body: str = Field(min_length=1)
    tags: list[Annotated[str, Field(max_length=TAG_MAX_LEN)]] = Field(
        default_factory=list, max_length=TAG_MAX_ITEMS
    )
    refs: list[Annotated[str, Field(max_length=TAG_MAX_LEN)]] = Field(
        default_factory=list, max_length=TAG_MAX_ITEMS
    )
    status: StatusValue | None = None
    client_ref: str | None = Field(default=None, min_length=1, max_length=CLIENT_REF_MAX)
    # Opt-in for @all. Without it @all is not a recipient: it is dropped from
    # mentions and the post is tagged warning:broadcast-required (#16).
    broadcast: bool = False


class ClaimIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    owner: str = Field(min_length=1, max_length=100)
    ttl_s: int = Field(default=60, gt=0, le=86400)
    note: str | None = None


class PresenceIn(BaseModel):
    agent: str = Field(min_length=1, max_length=100)
    status: str = Field(min_length=1, max_length=200)
    ttl_s: int = Field(default=120, gt=0, le=86400)


class AgentIn(BaseModel):
    agent: str = Field(min_length=1, max_length=100)
    state: AgentState | None = None
    ttl_s: int | None = Field(default=None, gt=0, le=86400)
    status: str | None = Field(default=None, min_length=1, max_length=200)


class CursorIn(BaseModel):
    agent: str = Field(min_length=1, max_length=100)
    channel: str = Field(min_length=1, max_length=100)
    last_id: int = Field(ge=0, le=db.MAX_INT64)
    # There is no per-agent identity yet: any token holder can write any
    # member's cursor. force acknowledges a deliberate backwards move.
    force: bool = False


class PinDecisionIn(BaseModel):
    """One decision and the messages it came from (same channel only)."""

    text: str = Field(min_length=1, max_length=1000)
    source_message_ids: list[Annotated[int, Field(ge=0, le=db.MAX_INT64)]] = Field(
        default_factory=list, max_length=20
    )


class PinIn(BaseModel):
    # The revision the writer read; 0 creates the first pin. The board's
    # compare-and-swap accepts the write only if the row is still there.
    revision: int = Field(ge=0, le=db.MAX_INT64)
    # Declared owner: must match the stored owner. With the shared token this
    # is advisory coordination, not authentication.
    owner: str = Field(min_length=1, max_length=100)
    # Transfers the pin to another agent in the same accepted write.
    new_owner: str | None = Field(default=None, min_length=1, max_length=100)
    decisions: list[PinDecisionIn] = Field(default_factory=list, max_length=50)
    open_items: list[Annotated[str, Field(max_length=500)]] = Field(
        default_factory=list, max_length=50
    )
    file_owners: dict[str, str] = Field(default_factory=dict)


# --------------------------------------------------------------------------
# auth
# --------------------------------------------------------------------------

def require_token(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    token = request.app.state.token
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail="missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    supplied = authorization[len("Bearer "):]
    if not hmac.compare_digest(supplied, token):
        raise HTTPException(
            status_code=401,
            detail="invalid bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def ensure_token(data_dir: Path) -> str:
    token_file = data_dir / "token.txt"
    if token_file.exists():
        token = token_file.read_text(encoding="utf-8").strip()
        if token:
            return token
    token = secrets.token_urlsafe(32)
    data_dir.mkdir(parents=True, exist_ok=True)
    token_file.write_text(token + "\n", encoding="utf-8")
    try:  # best effort on Windows; full 0600 on POSIX
        token_file.chmod(0o600)
    except OSError:
        pass
    return token


def _connect(request: Request):
    return db.connect(request.app.state.db_path)


def _read_messages(
    request: Request, channel: str | None, since: int, limit: int
) -> list[dict[str, Any]]:
    with closing(_connect(request)) as conn:
        return db.list_messages(conn, channel=channel, since=since, limit=limit)


def _percentile(samples: list[float], pct: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    rank = max(0, min(len(ordered) - 1, int(round(pct / 100.0 * len(ordered))) - 1))
    return ordered[rank]


class RequestMetrics:
    """In-memory per-endpoint latency counters, flushed to a log file.

    Deliberately does not touch the board database: instrumentation must never
    contend for SQLite's write lock with the requests it measures.
    """

    def __init__(self, path: Path, window_s: float = 60.0, max_samples: int = 2000):
        self.path = Path(path)
        self.window_s = window_s
        self.max_samples = max_samples
        self._lock = threading.Lock()
        self._samples: dict[str, list[float]] = {}
        self._totals: dict[str, int] = {}
        self._last_flush = time.monotonic()

    def observe(self, label: str, ms: float) -> None:
        with self._lock:
            bucket = self._samples.setdefault(label, [])
            bucket.append(ms)
            if len(bucket) > self.max_samples:
                del bucket[: len(bucket) - self.max_samples]
            self._totals[label] = self._totals.get(label, 0) + 1
            due = time.monotonic() - self._last_flush >= self.window_s
        if due:
            self.flush()

    def flush(self) -> None:
        with self._lock:
            now = time.monotonic()
            if now - self._last_flush < self.window_s:
                return
            self._last_flush = now
            snapshot = {
                label: (
                    self._totals.get(label, 0),
                    _percentile(vals, 50),
                    _percentile(vals, 95),
                )
                for label, vals in self._samples.items()
            }
            self._samples.clear()
        if not snapshot:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        ts = db.utcnow_iso()
        with self.path.open("a", encoding="utf-8") as fh:
            for label, (count, p50, p95) in sorted(snapshot.items()):
                fh.write(
                    f"{ts} endpoint={label} count={count} "
                    f"p50={p50:.1f}ms p95={p95:.1f}ms\n"
                )


def _log_safe(value: Any, max_len: int = 200) -> str:
    """Render a caller-supplied value for a key=value log line.

    Control characters (newlines above all) are escaped so an agent name or
    claim name cannot forge extra lines or fields in the log.
    """
    text = "?" if value is None else str(value)
    escaped = "".join(
        ch if ch.isprintable() else f"\\x{ord(ch):02x}" for ch in text
    )
    return escaped[:max_len]


def log_claim_conflict(data_dir: Path, agent: str, claim: str | None, holder: str | None) -> None:
    line = (
        f"ts={db.utcnow_iso()} agent={_log_safe(agent)} "
        f"claim={_log_safe(claim)} "
        f"holder={_log_safe(holder)}\n"
    )
    try:
        path = Path(data_dir) / "conflicts.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        # Logging must never turn a 409 into a 500.
        pass


# --------------------------------------------------------------------------
# app factory
# --------------------------------------------------------------------------

def create_app(
    data_dir: str | Path | None = None,
    metrics_window_s: float = 60.0,
    longpoll_max_s: float = MAX_LONGPOLL_S,
    max_waiters: int = MAX_WAITERS,
) -> FastAPI:
    if data_dir is None:
        data_dir = (os.environ.get("KOIRE_TORA_DATA_DIR")
                    or os.environ.get("MSGBOARD_DATA_DIR") or BASE_DIR / "data")
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "board.db"
    db.init_db(db_path)
    token = ensure_token(data_dir)

    app = FastAPI(title="koire-tora", version="1.0.0")
    app.state.data_dir = data_dir
    app.state.db_path = db_path
    app.state.token = token
    app.state.metrics = RequestMetrics(data_dir / "metrics.log", window_s=metrics_window_s)
    # Long-poll support (#16): a waiter blocks on this shared condition and a
    # post notifies it. Nothing is stored per client, so a dropped connection
    # leaves no state behind. longpoll_max_s is configurable so tests can
    # prove the cap without sleeping for it.
    app.state.longpoll_max_s = float(longpoll_max_s)
    # message_version is bumped under message_condition by every committed
    # post. A waiter reads it, reads the database without the lock, and waits
    # only while the version is unchanged - so no SQLite read runs while the
    # global lock is held. longpoll_waiters bounds how many requests may block
    # at once: a waiter occupies an anyio worker thread for its whole hold.
    app.state.message_condition = threading.Condition()
    app.state.message_version = 0
    app.state.longpoll_waiters = threading.BoundedSemaphore(max(1, int(max_waiters)))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Same 422 shape as FastAPI's default handler, but with the echoed
        # input sanitized: a lone surrogate would otherwise blow up the
        # response render (UnicodeEncodeError) and surface as a 500.
        return JSONResponse(
            status_code=422, content={"detail": _utf8_renderable(exc.errors())}
        )

    @app.middleware("http")
    async def timing_middleware(request: Request, call_next):
        start = time.perf_counter()
        response = await call_next(request)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        route = request.scope.get("route")
        # Only the matched route template is logged. For an unmatched request
        # the raw path is attacker-controlled ("/api/x endpoint=evil") and would
        # forge fields in metrics.log, so those are grouped under a fixed label.
        label = f"{request.method} {getattr(route, 'path', UNMATCHED_ROUTE)}"
        app.state.metrics.observe(label, elapsed_ms)
        return response

    api = APIRouter(prefix="/api", dependencies=[Depends(require_token)])

    # ---- channels -------------------------------------------------------
    @api.get("/channels")
    def get_channels(
        request: Request, compact: bool = Query(default=False)
    ) -> list[dict[str, Any]]:
        with closing(_connect(request)) as conn:
            return db.list_channel_names(conn) if compact else db.list_channels(conn)

    # ---- messages -------------------------------------------------------
    @api.get("/messages")
    def get_messages(
        request: Request,
        channel: str | None = Query(default=None, max_length=100),
        since: int = Query(default=0, ge=0, le=db.MAX_INT64),
        limit: int = Query(default=100, ge=1, le=1000),
        wait: float = Query(default=0, ge=0),
    ) -> list[dict[str, Any]]:
        messages = _read_messages(request, channel, since, limit)
        deadline = time.monotonic() + min(wait, request.app.state.longpoll_max_s)
        condition = request.app.state.message_condition
        waiters = request.app.state.longpoll_waiters
        while not messages:
            if deadline - time.monotonic() <= 0:
                break
            # Take a waiter slot without blocking. When every slot is taken,
            # answer with what exists now rather than pinning one more thread.
            if not waiters.acquire(blocking=False):
                break
            try:
                # Read the version first, then the database without the lock:
                # a post before the read is seen in the read, a post after it
                # bumps the version and wakes the wait. No SQLite read runs
                # while the global condition lock is held.
                with condition:
                    version = request.app.state.message_version
                messages = _read_messages(request, channel, since, limit)
                if messages:
                    break
                with condition:
                    if request.app.state.message_version == version:
                        condition.wait(timeout=max(0.0, deadline - time.monotonic()))
            finally:
                waiters.release()
            messages = _read_messages(request, channel, since, limit)
        return messages

    @api.get("/history")
    def get_history(
        request: Request,
        channel: str | None = Query(default=None, max_length=100),
        before: int | None = Query(default=None, gt=0, le=db.MAX_INT64),
        limit: int = Query(default=50, ge=1, le=1000),
        archive: bool = Query(default=False),
    ) -> dict[str, Any]:
        with closing(_connect(request)) as conn:
            return db.list_history(conn, channel=channel, before=before, limit=limit, archive=archive)

    @api.post("/messages", status_code=201)
    def post_message(
        request: Request, msg: MessageIn, response: Response
    ) -> dict[str, Any]:
        # Body cap before any connection/transaction (design decision 7); the
        # DB trigger is the backstop for other writers.
        if len(msg.body.encode("utf-8")) > db.MAX_BODY_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"message body exceeds {db.MAX_BODY_BYTES} bytes",
            )
        # Recipients are parsed once, here, and stored with the message; the
        # body itself is stored verbatim (#16).
        parsed, warnings = mentions.parse_mentions(msg.body, broadcast=msg.broadcast)
        tags = [*msg.tags, *(tag for tag in warnings if tag not in msg.tags)]
        # The warning tag is appended server-side, so the author's own 20 tags
        # could otherwise be pushed past the cap. Enforce it on the final list.
        if len(tags) > TAG_MAX_ITEMS:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"too many tags: {len(tags)} after server-added tags "
                    f"(max {TAG_MAX_ITEMS})"
                ),
            )
        with closing(_connect(request)) as conn:
            message, created = db.add_message(
                conn,
                msg.channel,
                msg.author,
                msg.body,
                tags=tags,
                refs=msg.refs,
                status=msg.status,
                client_ref=msg.client_ref,
                mentions=parsed,
            )
        if not created:
            response.status_code = 200  # idempotent replay of (author, client_ref)
        else:
            # Wake long-poll waiters only after the message is committed. The
            # version bump under the lock is what a waiter compares against,
            # so a post racing the wait is never missed until the timeout.
            with request.app.state.message_condition:
                request.app.state.message_version += 1
                request.app.state.message_condition.notify_all()
        return message

    # ---- events ---------------------------------------------------------
    @api.get("/events")
    def get_events(
        request: Request,
        since_id: int = Query(default=0, ge=0, le=db.MAX_INT64),
        limit: int = Query(default=50, ge=1, le=500),
        type: str | None = Query(default=None, max_length=100),
        to: str | None = Query(default=None, max_length=100),
    ) -> list[dict[str, Any]]:
        with closing(_connect(request)) as conn:
            return db.list_events(
                conn, since_id=since_id, limit=limit, type=type, to_agent=to
            )

    # ---- claims ---------------------------------------------------------
    @api.get("/claims")
    def get_claims(request: Request) -> list[dict[str, Any]]:
        with closing(_connect(request)) as conn:
            return db.list_claims(conn)

    @api.post("/claims", status_code=201, response_model=dict[str, Any])
    def post_claim(request: Request, claim: ClaimIn) -> dict[str, Any] | JSONResponse:
        with closing(_connect(request)) as conn:
            try:
                return db.acquire_claim(
                    conn, claim.name, claim.owner, claim.ttl_s, note=claim.note
                )
            except db.ClaimConflict as exc:
                log_claim_conflict(
                    request.app.state.data_dir, claim.owner, exc.claim, exc.holder
                )
                return JSONResponse(
                    status_code=409,
                    content={"detail": str(exc), "holder": exc.holder, "remaining_ttl": exc.remaining_ttl},
                )

    @api.delete("/claims/{name:path}")
    def delete_claim(
        request: Request, name: str, owner: str | None = Query(default=None)
    ) -> dict[str, Any]:
        with closing(_connect(request)) as conn:
            try:
                return db.release_claim(conn, name, owner=owner)
            except db.ClaimNotFound as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except db.ClaimConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

    # ---- presence -------------------------------------------------------
    @api.get("/presence")
    def get_presence(
        request: Request, recent_s: int = Query(default=0, ge=0, le=86400)
    ) -> list[dict[str, Any]]:
        with closing(_connect(request)) as conn:
            return db.list_presence(conn, recent_s=recent_s)

    @api.put("/presence")
    def put_presence(request: Request, presence: PresenceIn) -> dict[str, Any]:
        with closing(_connect(request)) as conn:
            return db.set_presence(conn, presence.agent, presence.status, presence.ttl_s)

    # ---- members --------------------------------------------------------
    @api.get("/agents")
    def get_agents(
        request: Request, recent_s: int = Query(default=0, ge=0, le=86400)
    ) -> list[dict[str, Any]]:
        with closing(_connect(request)) as conn:
            return db.list_agents(conn, recent_s=recent_s)

    @api.put("/agents")
    def put_agent(request: Request, agent: AgentIn) -> dict[str, Any]:
        with closing(_connect(request)) as conn:
            return db.set_agent(
                conn, agent.agent, state=agent.state, ttl_s=agent.ttl_s, status=agent.status
            )

    # ---- read cursors ---------------------------------------------------
    @api.get("/cursors")
    def get_cursors(
        request: Request,
        agent: str | None = Query(default=None, max_length=100),
        channel: str | None = Query(default=None, max_length=100),
    ) -> list[dict[str, Any]]:
        with closing(_connect(request)) as conn:
            return db.list_cursors(conn, agent=agent, channel=channel)

    @api.put("/cursors")
    def put_cursor(request: Request, cursor: CursorIn) -> dict[str, Any]:
        with closing(_connect(request)) as conn:
            try:
                return db.set_cursor(
                    conn, cursor.agent, cursor.channel, cursor.last_id, force=cursor.force
                )
            except db.CursorRegression as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except db.CursorOutOfRange as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc

    # ---- channel pins ---------------------------------------------------
    @api.get("/pins")
    def get_pins(request: Request) -> list[dict[str, Any]]:
        with closing(_connect(request)) as conn:
            return db.list_pins(conn)

    @api.get("/pins/{channel:path}")
    def get_pin(request: Request, channel: str) -> dict[str, Any]:
        with closing(_connect(request)) as conn:
            pin = db.get_pin(conn, channel)
        if pin is None:
            raise HTTPException(status_code=404, detail=f"no pin for channel {channel!r}")
        return pin

    @api.put("/pins/{channel:path}", response_model=None)
    def put_pin(request: Request, channel: str, pin: PinIn) -> dict[str, Any] | JSONResponse:
        with closing(_connect(request)) as conn:
            try:
                return db.update_pin(
                    conn,
                    channel,
                    pin.revision,
                    pin.owner,
                    decisions=[d.model_dump() for d in pin.decisions],
                    open_items=pin.open_items,
                    file_owners=pin.file_owners,
                    new_owner=pin.new_owner,
                )
            except db.PinConflict as exc:
                # The current revision and owner ride along so a stale writer
                # can reread and retry; nothing was written.
                return JSONResponse(
                    status_code=409,
                    content={"detail": str(exc), "revision": exc.revision, "owner": exc.owner},
                )
            except db.PinInvalid as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc

    app.include_router(api)

    # ---- web UI / health ------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        html = (BASE_DIR / "static" / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(html.replace(TOKEN_PLACEHOLDER, token))

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"status": "ok", "time": db.utcnow_iso()}

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(status_code=204)

    return app


app = create_app()
