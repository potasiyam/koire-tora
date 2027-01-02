"""WebAuthn assertion verification for koire-tora approvals.

Pure functions only: no database, no HTTP. ``app.py`` and ``db.py`` own the
ledger; this module answers one question - is this assertion from the enrolled
credential, over *this* challenge, for *this* origin and RP ID?

The verifier follows the WebAuthn Level 3 assertion steps (S11-S14) for the
one shape the board accepts: a platform authenticator, ES256 (ECDSA P-256 /
SHA-256), user presence and user verification. Attestation and the
registration ceremony are out of scope: a credential is enrolled with the
COSE public key an authenticator would return from registration.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec


class ApprovalVerificationError(Exception):
    """An assertion or key failed verification. The message is safe to return."""


# Authenticator data flags (WebAuthn 6.1).
FLAG_UP = 0x01
FLAG_UV = 0x04


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


_B64URL_ALPHABET = re.compile(r"[A-Za-z0-9_-]*")


def b64url_decode(value: str) -> bytes:
    """Strict base64url: padding optional, any other character rejected."""
    if not isinstance(value, str):
        raise ApprovalVerificationError("expected a base64url string")
    if _B64URL_ALPHABET.fullmatch(value) is None:
        raise ApprovalVerificationError("invalid base64url value")
    padded = value + "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise ApprovalVerificationError("invalid base64url value") from exc


# --------------------------------------------------------------------------
# minimal CBOR (RFC 8949) for COSE_Key only
# --------------------------------------------------------------------------

def _cbor_item(raw: bytes, offset: int):
    if offset >= len(raw):
        raise ApprovalVerificationError("truncated CBOR")
    first = raw[offset]
    offset += 1
    major, info = first >> 5, first & 0x1F
    if info < 24:
        arg = info
    elif info in (24, 25, 26, 27):
        size = {24: 1, 25: 2, 26: 4, 27: 8}[info]
        if offset + size > len(raw):
            raise ApprovalVerificationError("truncated CBOR")
        arg = int.from_bytes(raw[offset:offset + size], "big")
        offset += size
    else:
        raise ApprovalVerificationError("unsupported CBOR header")
    if major == 0:
        return arg, offset
    if major == 1:
        return -1 - arg, offset
    if major in (2, 3):
        if offset + arg > len(raw):
            raise ApprovalVerificationError("truncated CBOR")
        chunk = raw[offset:offset + arg]
        offset += arg
        if major == 3:
            try:
                return chunk.decode("utf-8"), offset
            except UnicodeDecodeError as exc:
                raise ApprovalVerificationError("invalid CBOR text") from exc
        return chunk, offset
    if major == 5:
        result: dict = {}
        for _ in range(arg):
            key, offset = _cbor_item(raw, offset)
            value, offset = _cbor_item(raw, offset)
            try:
                result[key] = value
            except TypeError as exc:  # an unhashable map key (e.g. a nested map)
                raise ApprovalVerificationError("unsupported CBOR map key") from exc
        return result, offset
    raise ApprovalVerificationError("unsupported CBOR type")


def parse_cose_key(raw: bytes) -> dict:
    """Decode a COSE_Key (CBOR) into the stored JSON shape.

    Only EC2 / ES256 / P-256 is accepted: the board verifies one algorithm,
    and accepting more would widen the verifier for no gain.
    """
    try:
        key, offset = _cbor_item(raw, 0)
    except RecursionError as exc:  # deeply nested CBOR
        raise ApprovalVerificationError("COSE key is nested too deeply") from exc
    if offset != len(raw) or not isinstance(key, dict):
        raise ApprovalVerificationError("invalid COSE key")
    if key.get(1) != 2:
        raise ApprovalVerificationError("COSE key must be EC2 (kty=2)")
    if key.get(3) != -7:
        raise ApprovalVerificationError("COSE key must be ES256 (alg=-7)")
    if key.get(-1) != 1:
        raise ApprovalVerificationError("COSE key must be P-256 (crv=1)")
    x, y = key.get(-2), key.get(-3)
    if not (isinstance(x, bytes) and isinstance(y, bytes)):
        raise ApprovalVerificationError("COSE key is missing x or y")
    if len(x) != 32 or len(y) != 32:
        raise ApprovalVerificationError("P-256 coordinates must be 32 bytes")
    return {"kty": "EC", "crv": "P-256", "x": b64url_encode(x), "y": b64url_encode(y)}


def cose_public_key(public_key: dict) -> ec.EllipticCurvePublicKey:
    """Rebuild the P-256 public key from the stored JSON shape."""
    try:
        x = b64url_decode(public_key["x"])
        y = b64url_decode(public_key["y"])
    except (KeyError, TypeError) as exc:
        raise ApprovalVerificationError("stored public key is malformed") from exc
    if len(x) != 32 or len(y) != 32:
        raise ApprovalVerificationError("stored public key is malformed")
    numbers = ec.EllipticCurvePublicNumbers(
        int.from_bytes(x, "big"), int.from_bytes(y, "big"), ec.SECP256R1()
    )
    try:
        return numbers.public_key()
    except ValueError as exc:
        raise ApprovalVerificationError("stored public key is not on P-256") from exc


# --------------------------------------------------------------------------
# assertion
# --------------------------------------------------------------------------

def verify_assertion(
    public_key: dict,
    stored_sign_count: int,
    *,
    client_data_json: str,
    authenticator_data: str,
    signature: str,
    expected_challenge: str,
    expected_origin: str,
    expected_rp_id: str,
) -> int:
    """Verify one assertion and return the counter to store.

    ``expected_challenge`` is the base64url challenge stored with the
    approval; the browser puts its base64url form in clientDataJSON verbatim,
    so this is a string comparison. The origin is matched exactly, and the
    RP ID hash must be sha256 of the RP ID the approval was created under.
    The sign counter is returned for the caller to persist, but only after
    this credential's stored counter is checked (a regression fails, a
    zero from either side is exempt - many passkeys always report 0).
    """
    client_data_raw = b64url_decode(client_data_json)
    try:
        client_data = json.loads(client_data_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApprovalVerificationError("clientDataJSON is not JSON") from exc
    if not isinstance(client_data, dict):
        raise ApprovalVerificationError("clientDataJSON is not an object")
    if client_data.get("type") != "webauthn.get":
        raise ApprovalVerificationError("clientDataJSON type is not webauthn.get")
    if client_data.get("challenge") != expected_challenge:
        raise ApprovalVerificationError("challenge does not match this approval")
    if client_data.get("origin") != expected_origin:
        raise ApprovalVerificationError("origin does not match the board origin")
    if client_data.get("crossOrigin") is True:
        raise ApprovalVerificationError("cross-origin assertions are not accepted")

    auth_data = b64url_decode(authenticator_data)
    if len(auth_data) < 37:
        raise ApprovalVerificationError("authenticatorData is too short")
    if auth_data[:32] != hashlib.sha256(expected_rp_id.encode("utf-8")).digest():
        raise ApprovalVerificationError("RP ID hash does not match")
    flags = auth_data[32]
    if not flags & FLAG_UP:
        raise ApprovalVerificationError("user presence is required")
    if not flags & FLAG_UV:
        raise ApprovalVerificationError("user verification is required")
    sign_count = int.from_bytes(auth_data[33:37], "big")

    signed = auth_data + hashlib.sha256(client_data_raw).digest()
    key = cose_public_key(public_key)
    try:
        key.verify(b64url_decode(signature), signed, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature as exc:
        raise ApprovalVerificationError("signature is invalid") from exc
    except ValueError as exc:  # malformed DER
        raise ApprovalVerificationError("signature is malformed") from exc

    if stored_sign_count and sign_count and sign_count <= stored_sign_count:
        raise ApprovalVerificationError("sign counter did not advance")
    return sign_count
