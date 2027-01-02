"""koire-tora - FastAPI app: REST API + single-page web UI over SQLite.

Run:  python -m uvicorn app:app --host 127.0.0.1 --port 8765
"""
from __future__ import annotations

import hmac
import hashlib
import json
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

import approvals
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
# Cap on an approval's params payload: it is preview text a human reads, not a
# transport for files.
APPROVAL_PARAMS_MAX_BYTES = 8192
# Defaults for the origin/RP ID an approval is bound to. RP IDs cannot be IP
# literals, so the default is the localhost name, which is a secure context.
DEFAULT_APPROVAL_ORIGIN = "http://localhost:8765"
DEFAULT_APPROVAL_RP_ID = "localhost"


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


class CredentialIn(BaseModel):
    # COSE_Key as returned by an authenticator's registration (CBOR, base64url).
    cose_key: str = Field(min_length=1, max_length=2000)
    label: str | None = Field(default=None, max_length=100)
    # Optional: with no registration ceremony to hand out the authenticator's
    # own id, a caller may name the credential; otherwise it is derived from
    # the key.
    credential_id: str | None = Field(default=None, min_length=1, max_length=200)


class ApprovalIn(BaseModel):
    """One immutable approval request: a preview a human signs once."""

    action: str = Field(min_length=1, max_length=100)
    target: str = Field(min_length=1, max_length=500)
    revision: str | None = Field(default=None, max_length=200)
    params: dict[str, Any] = Field(default_factory=dict)
    executor: str | None = Field(default=None, max_length=100)
    channel: str | None = Field(default=None, max_length=100)
    requested_by: str = Field(min_length=1, max_length=100)
    expires_in: int = Field(default=300, gt=0, le=3600)


class AssertionIn(BaseModel):
    """A WebAuthn assertion, base64url fields exactly as the browser sends them."""

    credential_id: str = Field(min_length=1, max_length=200)
    client_data_json: str = Field(min_length=1, max_length=8192)
    authenticator_data: str = Field(min_length=1, max_length=8192)
    signature: str = Field(min_length=1, max_length=1024)


class RevokeIn(AssertionIn):
    """A revoke: the same WebAuthn assertion, over the approval's revoke challenge."""

    reason: str | None = Field(default=None, max_length=500)


class AttemptIn(BaseModel):
    worker: str = Field(min_length=1, max_length=100)
    # Recorded, never authoritative: the claim's lifetime is separate from the
    # approval's, so its expiry can never restore a consumed approval.
    claim_name: str | None = Field(default=None, max_length=200)
    revision: str | None = Field(default=None, max_length=200)
    note: str | None = Field(default=None, max_length=500)


class AttemptFinishIn(BaseModel):
    state: Literal["done", "failed", "unknown"]
    note: str | None = Field(default=None, max_length=500)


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


def require_admin(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> None:
    """A second, separate gate for the operations the shared token must not do.

    The shared bearer token is handed to every agent, so it cannot authorize
    enrolling a credential (which would let an agent mint the key that
    approves its own actions). The admin token is supplied by the operator in
    the environment - never from the data directory the agents can write -
    and enrollment stays disabled when it is unset.
    """
    admin = request.app.state.admin_token
    if not admin:
        raise HTTPException(
            status_code=403,
            detail="credential enrollment is disabled: set KOIRE_TORA_ADMIN_TOKEN on the board host",
        )
    if not x_admin_token or not hmac.compare_digest(
        x_admin_token.encode("utf-8"), admin.encode("utf-8")
    ):
        raise HTTPException(
            status_code=403, detail="admin token required for credential enrollment"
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


def ensure_instance_id(data_dir: Path) -> str:
    """Stable id for this board database, created once in the data directory.

    Approval challenges embed it, and approve compares it with the row's
    creator instance, so an assertion signed for one board is not accepted by
    a copy of its database running elsewhere (a full data-directory copy
    carries this file too).
    """
    instance_file = data_dir / "instance.txt"
    if instance_file.exists():
        instance = instance_file.read_text(encoding="utf-8").strip()
        if instance:
            return instance
    instance = secrets.token_hex(16)
    data_dir.mkdir(parents=True, exist_ok=True)
    instance_file.write_text(instance + "\n", encoding="utf-8")
    return instance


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
    approval_origin: str | None = None,
    approval_rp_id: str | None = None,
    admin_token: str | None = None,
) -> FastAPI:
    if data_dir is None:
        data_dir = (os.environ.get("KOIRE_TORA_DATA_DIR")
                    or os.environ.get("MSGBOARD_DATA_DIR") or BASE_DIR / "data")
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "board.db"
    db.init_db(db_path)
    token = ensure_token(data_dir)
    instance_id = ensure_instance_id(data_dir)

    app = FastAPI(title="koire-tora", version="1.0.0")
    app.state.data_dir = data_dir
    app.state.db_path = db_path
    app.state.token = token
    # Approval bindings: what a signed assertion is good for. Stored on each
    # approval at creation, so changing the config later neither loosens nor
    # invalidates old approvals.
    app.state.instance_id = instance_id
    app.state.approval_origin = (
        approval_origin or os.environ.get("KOIRE_TORA_ORIGIN") or DEFAULT_APPROVAL_ORIGIN
    ).rstrip("/")
    app.state.approval_rp_id = (
        approval_rp_id or os.environ.get("KOIRE_TORA_RP_ID") or DEFAULT_APPROVAL_RP_ID
    )
    # A separate secret for the approval-admin operations (credential
    # enrollment). Deliberately env-only: a file in the data directory is
    # writable by the same agents the gate is meant to stop.
    app.state.admin_token = (
        admin_token if admin_token is not None
        else os.environ.get("KOIRE_TORA_ADMIN_TOKEN")
    )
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

    # ---- approvals (#28) ------------------------------------------------
    # The board only records and gates; it never executes the approved action.
    # Until the approval surface is isolated from the agent-writable
    # workspace, every approval is advisory and clients must keep asking the
    # human directly.

    @api.post(
        "/approvals/credentials",
        status_code=201,
        dependencies=[Depends(require_admin)],
    )
    def post_approval_credential(
        request: Request, cred: CredentialIn
    ) -> dict[str, Any]:
        try:
            raw_key = approvals.b64url_decode(cred.cose_key)
            public_key = approvals.parse_cose_key(raw_key)
        except approvals.ApprovalVerificationError as exc:
            raise HTTPException(
                status_code=422, detail=f"invalid COSE key: {exc}"
            ) from exc
        credential_id = cred.credential_id or approvals.b64url_encode(
            hashlib.sha256(raw_key).digest()[:16]
        )
        with closing(_connect(request)) as conn:
            try:
                return db.enroll_credential(
                    conn, credential_id, public_key, label=cred.label
                )
            except db.ApprovalConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

    @api.get("/approvals/credentials")
    def get_approval_credentials(request: Request) -> list[dict[str, Any]]:
        with closing(_connect(request)) as conn:
            return db.list_credentials(conn)

    @api.post("/approvals", status_code=201)
    def post_approval(request: Request, body: ApprovalIn) -> dict[str, Any]:
        params_json = json.dumps(body.params)
        if len(params_json.encode("utf-8")) > APPROVAL_PARAMS_MAX_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"approval params exceed {APPROVAL_PARAMS_MAX_BYTES} bytes",
            )
        instance = request.app.state.instance_id
        # The board instance is inside the signed challenge, and approve
        # rejects rows created by another instance: an assertion signed here
        # is not valid against a copy of this database elsewhere (unless the
        # whole data directory, instance.txt included, was copied).
        challenge = approvals.b64url_encode(
            f"{instance}.{secrets.token_urlsafe(32)}".encode("utf-8")
        )
        with closing(_connect(request)) as conn:
            return db.create_approval(
                conn,
                instance=instance,
                action=body.action,
                target=body.target,
                revision=body.revision,
                params=body.params,
                executor=body.executor,
                channel=body.channel,
                requested_by=body.requested_by,
                challenge=challenge,
                rp_id=request.app.state.approval_rp_id,
                origin=request.app.state.approval_origin,
                ttl_s=body.expires_in,
            )

    @api.get("/approvals")
    def get_approvals(
        request: Request,
        state: str | None = Query(default=None, max_length=20),
        limit: int = Query(default=50, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        with closing(_connect(request)) as conn:
            return db.list_approvals(conn, state=state, limit=limit)

    @api.get("/approvals/{approval_id}")
    def get_approval(request: Request, approval_id: str) -> dict[str, Any]:
        with closing(_connect(request)) as conn:
            try:
                return db.get_approval(conn, approval_id)
            except db.ApprovalNotFound as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc

    @api.post("/approvals/{approval_id}/approve")
    def post_approval_approve(
        request: Request, approval_id: str, assertion: AssertionIn
    ) -> dict[str, Any]:
        with closing(_connect(request)) as conn:
            row = db.get_approval_raw(conn, approval_id)
            if row is None:
                raise HTTPException(status_code=404, detail="no such approval")
            # A database copied elsewhere keeps the stored challenge, so the
            # instance id embedded in it is not enough on its own: compare the
            # row's creator instance with this board's before verifying.
            if row["instance"] != request.app.state.instance_id:
                raise HTTPException(
                    status_code=409,
                    detail="approval belongs to another board instance",
                )
            credential = db.get_credential(conn, assertion.credential_id)
            if credential is None:
                raise HTTPException(status_code=404, detail="credential is not enrolled")
            try:
                sign_count = approvals.verify_assertion(
                    credential["public_key"],
                    credential["sign_count"],
                    client_data_json=assertion.client_data_json,
                    authenticator_data=assertion.authenticator_data,
                    signature=assertion.signature,
                    expected_challenge=row["challenge"],
                    expected_origin=row["origin"],
                    expected_rp_id=row["rp_id"],
                )
            except approvals.ApprovalVerificationError as exc:
                raise HTTPException(
                    status_code=422, detail=f"assertion rejected: {exc}"
                ) from exc
            try:
                return db.approve_approval(
                    conn, approval_id, assertion.credential_id,
                    assertion.signature, sign_count,
                )
            except db.ApprovalNotFound as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except db.ApprovalExpired as exc:
                raise HTTPException(status_code=410, detail=str(exc)) from exc
            except db.ApprovalConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

    @api.post("/approvals/{approval_id}/revoke")
    def post_approval_revoke(
        request: Request, approval_id: str, body: RevokeIn
    ) -> dict[str, Any]:
        with closing(_connect(request)) as conn:
            row = db.get_approval_raw(conn, approval_id)
            if row is None:
                raise HTTPException(status_code=404, detail="no such approval")
            # Same instance binding as approve: a copy of the database
            # elsewhere must not accept an assertion signed for this board.
            if row["instance"] != request.app.state.instance_id:
                raise HTTPException(
                    status_code=409,
                    detail="approval belongs to another board instance",
                )
            credential = db.get_credential(conn, body.credential_id)
            if credential is None:
                raise HTTPException(status_code=404, detail="credential is not enrolled")
            # A revoke is a credential act, not a shared-token act: the signer
            # proves the key, and the challenge is bound to this approval and
            # to the revoke action (a signed approve cannot be replayed here).
            try:
                sign_count = approvals.verify_assertion(
                    credential["public_key"],
                    credential["sign_count"],
                    client_data_json=body.client_data_json,
                    authenticator_data=body.authenticator_data,
                    signature=body.signature,
                    expected_challenge=db.revoke_challenge(row["challenge"]),
                    expected_origin=row["origin"],
                    expected_rp_id=row["rp_id"],
                )
            except approvals.ApprovalVerificationError as exc:
                raise HTTPException(
                    status_code=422, detail=f"assertion rejected: {exc}"
                ) from exc
            try:
                return db.revoke_approval(
                    conn, approval_id, body.credential_id,
                    body.signature, sign_count, reason=body.reason,
                )
            except db.ApprovalNotFound as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except db.ApprovalConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

    @api.post("/approvals/{approval_id}/attempt", status_code=201)
    def post_approval_attempt(
        request: Request, approval_id: str, body: AttemptIn
    ) -> dict[str, Any]:
        with closing(_connect(request)) as conn:
            try:
                return db.consume_approval(
                    conn,
                    approval_id,
                    worker=body.worker,
                    claim_name=body.claim_name,
                    revision=body.revision,
                    note=body.note,
                )
            except db.ApprovalNotFound as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except db.ApprovalExpired as exc:
                raise HTTPException(status_code=410, detail=str(exc)) from exc
            except db.ApprovalConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

    @api.post("/approvals/{approval_id}/attempt/{attempt_id}/finish")
    def post_approval_attempt_finish(
        request: Request, approval_id: str, attempt_id: str, body: AttemptFinishIn
    ) -> dict[str, Any]:
        with closing(_connect(request)) as conn:
            try:
                return db.finish_attempt(
                    conn, approval_id, attempt_id, body.state, note=body.note
                )
            except db.ApprovalNotFound as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except db.ApprovalConflict as exc:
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
