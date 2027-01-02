"""Approvals (#28): WebAuthn verification, single-use consumption, recovery.

The tests build real ES256 assertions with ``cryptography`` - the same math a
platform authenticator performs - so the verifier is exercised end to end
rather than against a stub.
"""
from __future__ import annotations

import base64
import hashlib
import json
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import db  # noqa: E402
import approvals  # noqa: E402
from app import create_app  # noqa: E402

ORIGIN = "http://localhost:8765"
RP_ID = "localhost"
# The operator-supplied secret for approval-admin operations (enrollment).
ADMIN = "admin-secret"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def make_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def cose_key(key: ec.EllipticCurvePrivateKey) -> str:
    """CBOR COSE_Key for ES256/P-256: {1:2, 3:-7, -1:1, -2:x, -3:y}."""
    numbers = key.public_key().public_numbers()
    x = numbers.x.to_bytes(32, "big")
    y = numbers.y.to_bytes(32, "big")
    raw = (
        bytes([0xA5, 0x01, 0x02, 0x03, 0x26, 0x20, 0x01, 0x21, 0x58, 0x20])
        + x
        + bytes([0x22, 0x58, 0x20])
        + y
    )
    return b64(raw)


def assertion(
    key: ec.EllipticCurvePrivateKey,
    challenge: str,
    *,
    credential_id: str = "cred-1",
    origin: str = ORIGIN,
    rp_id: str = RP_ID,
    flags: int = 0x05,  # UP | UV
    sign_count: int = 1,
    client_challenge: str | None = None,
    client_origin: str | None = None,
    cross_origin: bool = False,
) -> dict[str, str]:
    client_data = json.dumps(
        {
            "type": "webauthn.get",
            "challenge": client_challenge if client_challenge is not None else challenge,
            "origin": client_origin if client_origin is not None else origin,
            "crossOrigin": cross_origin,
        }
    ).encode("utf-8")
    auth_data = (
        hashlib.sha256(rp_id.encode()).digest()
        + bytes([flags])
        + sign_count.to_bytes(4, "big")
    )
    signed = auth_data + hashlib.sha256(client_data).digest()
    signature = key.sign(signed, ec.ECDSA(hashes.SHA256()))
    return {
        "credential_id": credential_id,
        "client_data_json": b64(client_data),
        "authenticator_data": b64(auth_data),
        "signature": b64(signature),
    }


@pytest.fixture()
def board(tmp_path):
    data_dir = tmp_path / "data"
    app = create_app(
        data_dir, approval_origin=ORIGIN, approval_rp_id=RP_ID, admin_token=ADMIN
    )
    client = TestClient(app)
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()
    return client, token


def enroll(client, token, key, credential_id="cred-1", label="test passkey"):
    r = client.post(
        "/api/approvals/credentials",
        json={"cose_key": cose_key(key), "credential_id": credential_id, "label": label},
        headers={**auth(token), "X-Admin-Token": ADMIN},
    )
    assert r.status_code == 201, r.text
    return r.json()


def request_approval(client, token, **overrides):
    body = {
        "action": "deploy",
        "target": "koire-tora main",
        "revision": "abc123",
        "requested_by": "agent-a",
        "params": {"branch": "main"},
        "executor": "agent-a",
        "expires_in": 300,
    }
    body.update(overrides)
    r = client.post("/api/approvals", json=body, headers=auth(token))
    assert r.status_code == 201, r.text
    return r.json()


def approved_pair(client, token, **overrides):
    key = make_key()
    enroll(client, token, key)
    approval = request_approval(client, token, **overrides)
    r = client.post(
        f"/api/approvals/{approval['id']}/approve",
        json=assertion(key, approval["challenge"]),
        headers=auth(token),
    )
    assert r.status_code == 200, r.text
    return key, r.json()


def revoke(
    client,
    token,
    key,
    approval,
    *,
    credential_id="cred-1",
    reason=None,
    challenge=None,
    sign_count=10,
):
    """POST a revoke signed over the approval's revoke challenge."""
    signed = assertion(
        key,
        challenge if challenge is not None else approval["revoke_challenge"],
        credential_id=credential_id,
        sign_count=sign_count,
    )
    return client.post(
        f"/api/approvals/{approval['id']}/revoke",
        json={**signed, "reason": reason},
        headers=auth(token),
    )


def set_expired(client, approval_id: str) -> None:
    conn = db.connect(client.app.state.db_path)
    try:
        conn.execute("UPDATE approvals SET expires_at = 0 WHERE id = ?", (approval_id,))
    finally:
        conn.close()


# --------------------------------------------------------------------------
# preview and challenge binding
# --------------------------------------------------------------------------

def test_preview_is_immutable_and_challenge_is_instance_bound(board):
    client, token = board
    key = make_key()
    enroll(client, token, key)
    first = request_approval(client, token)
    second = request_approval(client, token, target="other")

    assert first["state"] == "pending"
    assert first["challenge"] != second["challenge"]
    # The challenge embeds the board instance id, and approve rejects rows
    # created by another instance, so it cannot be replayed against a copy
    # of the database elsewhere (a full data-dir copy shares the id).
    instance = client.app.state.instance_id
    decoded = base64.urlsafe_b64decode(first["challenge"] + "=" * (-len(first["challenge"]) % 4))
    assert decoded.decode().startswith(instance + ".")
    assert first["origin"] == ORIGIN and first["rp_id"] == RP_ID
    assert first["params"] == {"branch": "main"}
    assert first["revision"] == "abc123"

    # No endpoint accepts a material edit: the stored preview is what it was.
    r = client.post(
        f"/api/approvals/{first['id']}/approve",
        json=assertion(key, second["challenge"]),
        headers=auth(token),
    )
    assert r.status_code == 422 and "challenge" in r.json()["detail"]
    assert client.get(f"/api/approvals/{first['id']}", headers=auth(token)).json()[
        "state"
    ] == "pending"


def test_approval_copied_to_another_instance_is_rejected(board, tmp_path):
    client, token = board
    key = make_key()
    enroll(client, token, key)
    approval = request_approval(client, token)

    # A second board gets the copied database but its own instance id.
    other = create_app(tmp_path / "other", approval_origin=ORIGIN, approval_rp_id=RP_ID)
    other_client = TestClient(other)
    other_token = (tmp_path / "other" / "token.txt").read_text(encoding="utf-8").strip()
    shutil.copyfile(client.app.state.db_path, other.state.db_path)
    assert other.state.instance_id != client.app.state.instance_id

    # The stored challenge still matches, but the row was made by another board.
    r = other_client.post(
        f"/api/approvals/{approval['id']}/approve",
        json=assertion(key, approval["challenge"]),
        headers=auth(other_token),
    )
    assert r.status_code == 409 and "another board instance" in r.json()["detail"]
    # The original board still approves it.
    r = client.post(
        f"/api/approvals/{approval['id']}/approve",
        json=assertion(key, approval["challenge"]),
        headers=auth(token),
    )
    assert r.status_code == 200, r.text


def test_base64url_decode_is_strict():
    assert approvals.b64url_decode(b64(b"abcd")) == b"abcd"
    for bad in ("ab!cd", "a+b/", "ab cd", "abc$", "é"):
        with pytest.raises(approvals.ApprovalVerificationError):
            approvals.b64url_decode(bad)


def test_cose_parser_rejects_crafted_cbor():
    # A map used as a map key: unhashable, previously a TypeError (500).
    with pytest.raises(approvals.ApprovalVerificationError):
        approvals.parse_cose_key(bytes([0xA1, 0xA1, 0x01, 0x02, 0x03]))
    # Deeply nested maps: previously a RecursionError (500).
    with pytest.raises(approvals.ApprovalVerificationError):
        approvals.parse_cose_key(b"\xa1" * 5000 + b"\x00\x00")


def test_approve_with_assertion_then_replay_is_409(board):
    client, token = board
    key, approval = approved_pair(client, token)
    assert approval["state"] == "approved"
    assert approval["credential_id"] == "cred-1"

    replay = client.post(
        f"/api/approvals/{approval['id']}/approve",
        json=assertion(key, approval["challenge"], sign_count=2),
        headers=auth(token),
    )
    assert replay.status_code == 409
    # The first approval stands; the replay changed nothing.
    view = client.get(f"/api/approvals/{approval['id']}", headers=auth(token)).json()
    assert view["state"] == "approved" and view["attempt_id"] is None

    events = client.get(
        "/api/events?type=approval_approved", headers=auth(token)
    ).json()
    assert len(events) == 1


def test_bad_assertions_are_rejected(board):
    client, token = board
    key = make_key()
    enroll(client, token, key)
    approval = request_approval(client, token)

    def approve(payload):
        return client.post(
            f"/api/approvals/{approval['id']}/approve", json=payload, headers=auth(token)
        )

    # wrong origin
    r = approve(assertion(key, approval["challenge"], client_origin="http://evil.example"))
    assert r.status_code == 422 and "origin" in r.json()["detail"]
    # cross-origin assertion (WebAuthn L3 recommends rejecting crossOrigin)
    r = approve(assertion(key, approval["challenge"], cross_origin=True))
    assert r.status_code == 422 and "cross-origin" in r.json()["detail"]
    # wrong RP ID hash
    r = approve(assertion(key, approval["challenge"], rp_id="other.example"))
    assert r.status_code == 422 and "RP ID" in r.json()["detail"]
    # user verification missing
    r = approve(assertion(key, approval["challenge"], flags=0x01))
    assert r.status_code == 422 and "verification" in r.json()["detail"]
    # signed by another key
    r = approve(assertion(make_key(), approval["challenge"]))
    assert r.status_code == 422 and "signature" in r.json()["detail"]
    # unenrolled credential
    r = approve(assertion(key, approval["challenge"], credential_id="nope"))
    assert r.status_code == 404
    # nothing was recorded
    assert client.get(f"/api/approvals/{approval['id']}", headers=auth(token)).json()[
        "state"
    ] == "pending"


def test_expired_approval_cannot_be_approved_or_attempted(board):
    client, token = board
    key = make_key()
    enroll(client, token, key)
    approval = request_approval(client, token)
    set_expired(client, approval["id"])

    r = client.post(
        f"/api/approvals/{approval['id']}/approve",
        json=assertion(key, approval["challenge"]),
        headers=auth(token),
    )
    assert r.status_code == 410
    assert client.get(f"/api/approvals/{approval['id']}", headers=auth(token)).json()[
        "state"
    ] == "expired"


def test_sign_count_regression_is_rejected_and_zero_is_exempt(board):
    client, token = board
    key = make_key()
    enroll(client, token, key)

    first = request_approval(client, token)
    r = client.post(
        f"/api/approvals/{first['id']}/approve",
        json=assertion(key, first["challenge"], sign_count=5),
        headers=auth(token),
    )
    assert r.status_code == 200
    # stored counter advanced
    creds = client.get("/api/approvals/credentials", headers=auth(token)).json()
    assert creds[0]["sign_count"] == 5

    second = request_approval(client, token)
    r = client.post(
        f"/api/approvals/{second['id']}/approve",
        json=assertion(key, second["challenge"], sign_count=3),
        headers=auth(token),
    )
    assert r.status_code == 422 and "counter" in r.json()["detail"]

    # A passkey that always reports 0 is accepted and does not reset the stored value.
    r = client.post(
        f"/api/approvals/{second['id']}/approve",
        json=assertion(key, second["challenge"], sign_count=0),
        headers=auth(token),
    )
    assert r.status_code == 200
    creds = client.get("/api/approvals/credentials", headers=auth(token)).json()
    assert creds[0]["sign_count"] == 5


def test_params_cap(board):
    client, token = board
    r = client.post(
        "/api/approvals",
        json={"action": "a", "target": "t", "requested_by": "x",
              "params": {"blob": "x" * 9000}},
        headers=auth(token),
    )
    assert r.status_code == 413


# --------------------------------------------------------------------------
# single use
# --------------------------------------------------------------------------

def test_attempt_is_single_use_and_one_way(board):
    client, token = board
    _, approval = approved_pair(client, token)

    r = client.post(
        f"/api/approvals/{approval['id']}/attempt",
        json={"worker": "agent-a", "revision": "abc123", "claim_name": "job"},
        headers=auth(token),
    )
    assert r.status_code == 201, r.text
    consumed = r.json()
    assert consumed["state"] == "consumed"
    attempt_id = consumed["attempt_id"]
    assert consumed["attempts"][0]["state"] == "started"

    # A second worker - even the same one - gets nothing.
    r = client.post(
        f"/api/approvals/{approval['id']}/attempt",
        json={"worker": "agent-a", "revision": "abc123"},
        headers=auth(token),
    )
    assert r.status_code == 409 and attempt_id in r.json()["detail"]

    r = client.post(
        f"/api/approvals/{approval['id']}/attempt/{attempt_id}/finish",
        json={"state": "done", "note": "deployed"},
        headers=auth(token),
    )
    assert r.status_code == 200
    assert r.json()["attempts"][0]["state"] == "done"
    # One way only: no reopen, no second finish.
    r = client.post(
        f"/api/approvals/{approval['id']}/attempt/{attempt_id}/finish",
        json={"state": "failed"},
        headers=auth(token),
    )
    assert r.status_code == 409


def test_attempt_requires_approval_executor_and_revision(board):
    client, token = board
    key = make_key()
    enroll(client, token, key)
    approval = request_approval(client, token)

    r = client.post(
        f"/api/approvals/{approval['id']}/attempt",
        json={"worker": "agent-a", "revision": "abc123"},
        headers=auth(token),
    )
    assert r.status_code == 409 and "not approved" in r.json()["detail"]

    client.post(
        f"/api/approvals/{approval['id']}/approve",
        json=assertion(key, approval["challenge"]),
        headers=auth(token),
    )
    r = client.post(
        f"/api/approvals/{approval['id']}/attempt",
        json={"worker": "agent-b", "revision": "abc123"},
        headers=auth(token),
    )
    assert r.status_code == 409 and "executor" in r.json()["detail"]

    r = client.post(
        f"/api/approvals/{approval['id']}/attempt",
        json={"worker": "agent-a", "revision": "different"},
        headers=auth(token),
    )
    assert r.status_code == 409 and "revision" in r.json()["detail"]

    r = client.post(
        f"/api/approvals/{approval['id']}/attempt",
        json={"worker": "agent-a", "revision": "abc123"},
        headers=auth(token),
    )
    assert r.status_code == 201


def test_concurrent_workers_produce_one_attempt(board):
    client, token = board
    _, approval = approved_pair(client, token, executor=None)
    results: list[int] = []
    barrier = threading.Barrier(2)

    def worker(name):
        barrier.wait()
        r = client.post(
            f"/api/approvals/{approval['id']}/attempt",
            json={"worker": name, "revision": "abc123"},
            headers=auth(token),
        )
        results.append(r.status_code)

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [201, 409]
    view = client.get(f"/api/approvals/{approval['id']}", headers=auth(token)).json()
    assert len(view["attempts"]) == 1


# --------------------------------------------------------------------------
# revocation
# --------------------------------------------------------------------------

def test_revoke_rules(board):
    client, token = board
    key, approval = approved_pair(client, token)
    other = make_key()
    enroll(client, token, other, credential_id="cred-2")

    # Only the approving credential may revoke an approved approval.
    r = revoke(
        client, token, other, approval, credential_id="cred-2", reason="changed my mind"
    )
    assert r.status_code == 409 and "approving credential" in r.json()["detail"]

    r = revoke(client, token, key, approval, reason="changed my mind")
    assert r.status_code == 200 and r.json()["state"] == "revoked"

    # A revoked approval authorizes nothing.
    r = client.post(
        f"/api/approvals/{approval['id']}/attempt",
        json={"worker": "agent-a", "revision": "abc123"},
        headers=auth(token),
    )
    assert r.status_code == 409 and "revoked" in r.json()["detail"]


def test_revoke_requires_a_signed_assertion(board):
    client, token = board
    key, approval = approved_pair(client, token)

    # The public credential id authenticates nothing.
    r = client.post(
        f"/api/approvals/{approval['id']}/revoke",
        json={"credential_id": "cred-1"},
        headers=auth(token),
    )
    assert r.status_code == 422
    # A valid assertion by another key is not a revoke.
    r = revoke(client, token, make_key(), approval)
    assert r.status_code == 422 and "signature" in r.json()["detail"]
    # The approve assertion cannot be replayed as a revoke.
    r = revoke(client, token, key, approval, challenge=approval["challenge"])
    assert r.status_code == 422 and "challenge" in r.json()["detail"]
    # Nothing was revoked.
    view = client.get(f"/api/approvals/{approval['id']}", headers=auth(token)).json()
    assert view["state"] == "approved" and view["revoked_at"] is None


def test_shared_token_cannot_enroll(board):
    client, token = board
    payload = {"cose_key": cose_key(make_key()), "credential_id": "cred-x"}

    # The shared bearer token alone is not enough...
    r = client.post("/api/approvals/credentials", json=payload, headers=auth(token))
    assert r.status_code == 403 and "admin token" in r.json()["detail"]
    # ...and neither is a wrong admin token.
    r = client.post(
        "/api/approvals/credentials",
        json=payload,
        headers={**auth(token), "X-Admin-Token": "not-the-admin-token"},
    )
    assert r.status_code == 403
    # The admin token without the bearer token does not get in either.
    r = client.post(
        "/api/approvals/credentials",
        json=payload,
        headers={"X-Admin-Token": ADMIN},
    )
    assert r.status_code == 401
    assert client.get("/api/approvals/credentials", headers=auth(token)).json() == []


def test_enrollment_is_disabled_without_an_admin_token(tmp_path, monkeypatch):
    monkeypatch.delenv("KOIRE_TORA_ADMIN_TOKEN", raising=False)
    data_dir = tmp_path / "data"
    client = TestClient(create_app(data_dir, approval_origin=ORIGIN, approval_rp_id=RP_ID))
    token = (data_dir / "token.txt").read_text(encoding="utf-8").strip()
    r = client.post(
        "/api/approvals/credentials",
        json={"cose_key": cose_key(make_key())},
        headers={**auth(token), "X-Admin-Token": ADMIN},
    )
    assert r.status_code == 403 and "disabled" in r.json()["detail"]


def test_revoke_after_consumption_reports_execution_may_have_started(board):
    client, token = board
    key, approval = approved_pair(client, token)
    client.post(
        f"/api/approvals/{approval['id']}/attempt",
        json={"worker": "agent-a", "revision": "abc123"},
        headers=auth(token),
    )
    r = revoke(client, token, key, approval)
    assert r.status_code == 409
    assert "execution may have started" in r.json()["detail"]
    # The record is unchanged: still consumed, not revoked.
    view = client.get(f"/api/approvals/{approval['id']}", headers=auth(token)).json()
    assert view["state"] == "consumed" and view["revoked_at"] is None


def test_revoke_versus_consume_has_one_winner(board):
    client, token = board
    key, approval = approved_pair(client, token)
    statuses: dict[str, int] = {}
    barrier = threading.Barrier(2)

    def attempt():
        barrier.wait()
        statuses["attempt"] = client.post(
            f"/api/approvals/{approval['id']}/attempt",
            json={"worker": "agent-a", "revision": "abc123"},
            headers=auth(token),
        ).status_code

    def revoke_now():
        barrier.wait()
        statuses["revoke"] = revoke(client, token, key, approval).status_code

    threads = [threading.Thread(target=attempt), threading.Thread(target=revoke_now)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Exactly one wins: attempt 201 or revoke 200, the other 409.
    assert (statuses["attempt"], statuses["revoke"]) in {(201, 409), (409, 200)}
    view = client.get(f"/api/approvals/{approval['id']}", headers=auth(token)).json()
    # Exactly one outcome was recorded.
    assert (view["state"] == "consumed") != (view["state"] == "revoked")


# --------------------------------------------------------------------------
# crash recovery
# --------------------------------------------------------------------------

def test_crash_leaves_consumed_and_claim_expiry_never_restores(board):
    client, token = board
    _, approval = approved_pair(client, token)

    r = client.post(
        "/api/claims",
        json={"name": "job", "owner": "agent-a", "ttl_s": 1},
        headers=auth(token),
    )
    assert r.status_code == 201
    r = client.post(
        f"/api/approvals/{approval['id']}/attempt",
        json={"worker": "agent-a", "revision": "abc123", "claim_name": "job"},
        headers=auth(token),
    )
    assert r.status_code == 201

    # The worker dies before finishing: started, no DONE. Once its claim is
    # gone the attempt reads as unknown - never retried.
    client.delete("/api/claims/job?owner=agent-a", headers=auth(token))
    view = client.get(f"/api/approvals/{approval['id']}", headers=auth(token)).json()
    attempt = view["attempts"][0]
    assert attempt["state"] == "started"
    assert attempt["display_state"] == "unknown" and attempt["derived_unknown"]

    # Neither a fresh claim nor its expiry restores the approval.
    client.post(
        "/api/claims",
        json={"name": "job", "owner": "agent-b", "ttl_s": 60},
        headers=auth(token),
    )
    r = client.post(
        f"/api/approvals/{approval['id']}/attempt",
        json={"worker": "agent-a", "revision": "abc123", "claim_name": "job"},
        headers=auth(token),
    )
    assert r.status_code == 409
    assert client.get(f"/api/approvals/{approval['id']}", headers=auth(token)).json()[
        "state"
    ] == "consumed"


def test_approval_expiry_after_approval_blocks_attempt(board):
    client, token = board
    _, approval = approved_pair(client, token)
    set_expired(client, approval["id"])
    r = client.post(
        f"/api/approvals/{approval['id']}/attempt",
        json={"worker": "agent-a", "revision": "abc123"},
        headers=auth(token),
    )
    assert r.status_code == 410
    assert client.get(f"/api/approvals/{approval['id']}", headers=auth(token)).json()[
        "state"
    ] == "expired"


def test_list_filters_by_state_and_requires_token(board):
    client, token = board
    _, approved = approved_pair(client, token)
    pending = request_approval(client, token)
    assert [a["id"] for a in client.get("/api/approvals?state=approved", headers=auth(token)).json()] == [
        approved["id"]
    ]
    assert [a["id"] for a in client.get("/api/approvals?state=pending", headers=auth(token)).json()] == [
        pending["id"]
    ]
    assert client.get("/api/approvals").status_code == 401
