"""Zero-dependency Ed25519 signing and two-level pointer verification (RFC 8032).

Implements pure-Python Ed25519 (Edwards25519) using only the standard
library so consumer installs require no external cryptographic binaries
or third-party packages.

Key hierarchy:

1. An offline root key (``ed25519:<base64>``), pinned in the client or
   configured via ``[toolroom] index-key``, signs ``keys.json`` to
   delegate one or more rotating online pointer signing keys with
   RFC 3339 UTC expiry timestamps.
2. Each published ``pointer.json`` carries an algorithm-tagged
   multi-signature envelope (``signatures: [{alg, keyid, sig}]``) over
   the canonical JSON of the document without ``signatures``. Unknown
   algorithms are skipped so future post-quantum algorithms can
   dual-sign without breaking older clients.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from livery.strongroom import canonical

KEY_PREFIX = "ed25519:"
"""Prefix identifying an Ed25519 public key string."""

KEYS_FILE = "keys.json"
"""Signed key-delegation document beside `pointer.json` at an index root."""

KEYS_SCHEMA = 1
"""Schema version of `keys.json`."""

SIGNATURE_ALG = "ed25519"
"""Algorithm tag for Ed25519 signatures in multi-signature envelopes."""

# --- RFC 8032 Edwards25519 parameters ----------------------------------------

_P = (1 << 255) - 19
_L = (1 << 252) + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _recover_x(y: int, sign: int) -> int | None:
    if y >= _P:
        return None
    x2 = ((y * y - 1) * pow((_D * y * y + 1) % _P, _P - 2, _P)) % _P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = (x * _I) % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


_BY = (4 * pow(5, _P - 2, _P)) % _P
_BX = _recover_x(_BY, 0)
assert _BX is not None
_B = (_BX, _BY, 1, (_BX * _BY) % _P)
_NEUTRAL = (0, 1, 1, 0)


def _point_add(
    p: tuple[int, int, int, int], q: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (2 * _D * t1 * t2) % _P
    d = (2 * z1 * z2) % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return ((e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P)


def _point_mul(
    scalar: int, point: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    result = _NEUTRAL
    addend = point
    k = scalar
    while k > 0:
        if k & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        k >>= 1
    return result


def _point_encode(point: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = point
    zi = pow(z, _P - 2, _P)
    ax = (x * zi) % _P
    ay = (y * zi) % _P
    encoded = ay | ((ax & 1) << 255)
    return encoded.to_bytes(32, "little")


def _point_decode(data: bytes) -> tuple[int, int, int, int] | None:
    if len(data) != 32:
        return None
    raw = int.from_bytes(data, "little")
    y = raw & ((1 << 255) - 1)
    sign = raw >> 255
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, (x * y) % _P)


def _point_equal(p: tuple[int, int, int, int], q: tuple[int, int, int, int]) -> bool:
    x1, y1, z1, _ = p
    x2, y2, z2, _ = q
    return ((x1 * z2 - x2 * z1) % _P == 0) and ((y1 * z2 - y2 * z1) % _P == 0)


def _clamp_scalar(digest_head: bytes) -> int:
    buf = bytearray(digest_head[:32])
    buf[0] &= 248
    buf[31] &= 127
    buf[31] |= 64
    return int.from_bytes(buf, "little")


# --- Public cryptographic primitives -----------------------------------------


class SignatureError(ValueError):
    """A key, signature, or signed document that fails verification."""


def ed25519_public_key(seed: bytes) -> bytes:
    """Derive the 32-byte Ed25519 public key from a 32-byte *seed*."""
    if len(seed) != 32:
        raise SignatureError(f"Ed25519 seed must be 32 bytes, got {len(seed)}")
    h = hashlib.sha512(seed).digest()
    a = _clamp_scalar(h)
    return _point_encode(_point_mul(a, _B))


def ed25519_sign(seed: bytes, message: bytes) -> bytes:
    """Sign *message* with a 32-byte Ed25519 *seed*, returning a 64-byte signature."""
    if len(seed) != 32:
        raise SignatureError(f"Ed25519 seed must be 32 bytes, got {len(seed)}")
    h = hashlib.sha512(seed).digest()
    a = _clamp_scalar(h)
    prefix = h[32:]
    pub = _point_encode(_point_mul(a, _B))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    r_encoded = _point_encode(_point_mul(r, _B))
    k = (
        int.from_bytes(hashlib.sha512(r_encoded + pub + message).digest(), "little")
        % _L
    )
    s = (r + k * a) % _L
    return r_encoded + s.to_bytes(32, "little")


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Verify a 64-byte Ed25519 *signature* over *message* under *public_key*."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    a_point = _point_decode(public_key)
    r_point = _point_decode(signature[:32])
    if a_point is None or r_point is None:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _L:
        return False
    k = (
        int.from_bytes(
            hashlib.sha512(signature[:32] + public_key + message).digest(), "little"
        )
        % _L
    )
    lhs = _point_mul(s, _B)
    rhs = _point_add(r_point, _point_mul(k, a_point))
    return _point_equal(lhs, rhs)


# --- Key formatting and envelope helpers -------------------------------------


def encode_public_key(raw: bytes) -> str:
    """Format a 32-byte raw Ed25519 public key as ``ed25519:<base64>``."""
    if len(raw) != 32:
        raise SignatureError(f"Ed25519 public key must be 32 bytes, got {len(raw)}")
    return KEY_PREFIX + base64.b64encode(raw).decode("ascii")


def decode_public_key(encoded: str) -> bytes:
    """Parse an ``ed25519:<base64>`` key string into 32 raw bytes."""
    if not encoded.startswith(KEY_PREFIX):
        raise SignatureError(
            f"unsupported public key format {encoded!r};"
            f" expected '{KEY_PREFIX}<base64>'"
        )
    body = encoded[len(KEY_PREFIX) :]
    try:
        raw = base64.b64decode(body, validate=True)
    except ValueError as error:
        raise SignatureError(f"malformed base64 in public key: {error}") from None
    if len(raw) != 32:
        raise SignatureError(
            f"Ed25519 public key must decode to 32 bytes, got {len(raw)}"
        )
    return raw


def key_id(encoded_public_key: str) -> str:
    """Deterministic key identifier for *encoded_public_key*."""
    decode_public_key(encoded_public_key)
    return "sha256:" + hashlib.sha256(encoded_public_key.encode("ascii")).hexdigest()


def generate_keypair() -> tuple[bytes, str]:
    """Generate a fresh ``(32-byte seed, ed25519:<base64> public key)`` pair."""
    seed = secrets.token_bytes(32)
    return seed, encode_public_key(ed25519_public_key(seed))


def _canonical_unsigned(document: Mapping[str, Any]) -> bytes:
    unsigned = {k: v for k, v in document.items() if k != "signatures"}
    return canonical(unsigned)


def sign_document(document: Mapping[str, Any], seed: bytes) -> dict[str, Any]:
    """Return a copy of *document* with an Ed25519 signature appended."""
    pub = encode_public_key(ed25519_public_key(seed))
    kid = key_id(pub)
    payload = _canonical_unsigned(document)
    sig = base64.b64encode(ed25519_sign(seed, payload)).decode("ascii")
    existing = document.get("signatures")
    sigs: list[dict[str, str]] = (
        [dict(item) for item in existing if isinstance(item, dict)]
        if isinstance(existing, list)
        else []
    )
    sigs.append({"alg": SIGNATURE_ALG, "keyid": kid, "sig": sig})
    out = {k: v for k, v in document.items() if k != "signatures"}
    out["signatures"] = sigs
    return out


def _parse_utc(timestamp: str, *, where: str) -> datetime:
    if not timestamp.endswith("Z"):
        raise SignatureError(
            f"{where}: timestamp {timestamp!r} must be RFC 3339 UTC (Z)"
        )
    try:
        return datetime.fromisoformat(timestamp[:-1] + "+00:00")
    except ValueError as error:
        raise SignatureError(
            f"{where}: invalid timestamp {timestamp!r}: {error}"
        ) from None


@dataclass(frozen=True)
class DelegatedKey:
    """One online signing key delegated by the offline root key in `keys.json`."""

    key: str
    expires: str
    role: str = "pointer"

    def to_json(self) -> dict[str, str]:
        """Serialise this delegated key entry for `keys.json`."""
        return {
            "key": self.key,
            "keyid": key_id(self.key),
            "expires": self.expires,
            "role": self.role,
        }


def sign_keys_document(
    root_seed: bytes, delegated: Sequence[DelegatedKey]
) -> dict[str, Any]:
    """Build and sign a `keys.json` delegation document using *root_seed*."""
    doc: dict[str, Any] = {
        "schema": KEYS_SCHEMA,
        "keys": [item.to_json() for item in delegated],
    }
    return sign_document(doc, root_seed)


def _verify_envelope(
    document: Mapping[str, Any],
    trusted: Mapping[str, str],
    *,
    where: str,
) -> str:
    """Verify at least one signature in *document* against *trusted* keys."""
    sigs = document.get("signatures")
    if not isinstance(sigs, list) or not sigs:
        raise SignatureError(f"{where}: unsigned document (no signatures)")
    payload = _canonical_unsigned(document)
    saw_supported = False
    for entry in sigs:
        if not isinstance(entry, dict):
            raise SignatureError(f"{where}: malformed signature entry")
        alg = entry.get("alg")
        kid = entry.get("keyid")
        sig_b64 = entry.get("sig")
        if (
            not isinstance(alg, str)
            or not isinstance(kid, str)
            or not isinstance(sig_b64, str)
        ):
            raise SignatureError(
                f"{where}: signature entry must have string alg, keyid, sig"
            )
        if alg != SIGNATURE_ALG:
            continue
        saw_supported = True
        pub_encoded = trusted.get(kid)
        if pub_encoded is None:
            continue
        try:
            sig_bytes = base64.b64decode(sig_b64, validate=True)
        except ValueError:
            raise SignatureError(
                f"{where}: malformed base64 signature for {kid}"
            ) from None
        if ed25519_verify(decode_public_key(pub_encoded), payload, sig_bytes):
            return kid
        raise SignatureError(f"{where}: invalid {alg} signature for {kid}")
    if not saw_supported:
        raise SignatureError(f"{where}: no supported signature algorithm found")
    raise SignatureError(f"{where}: no signature matches a trusted active key")


def verify_keys_document(
    document: Mapping[str, Any],
    root_key: str,
    *,
    now: datetime | None = None,
) -> dict[str, str]:
    """Verify `keys.json` against *root_key* and return active ``{keyid: key}``."""
    if document.get("schema") != KEYS_SCHEMA:
        raise SignatureError(f"{KEYS_FILE}: expected schema {KEYS_SCHEMA}")
    root_kid = key_id(root_key)
    _verify_envelope(document, {root_kid: root_key}, where=KEYS_FILE)
    entries = document.get("keys")
    if not isinstance(entries, list):
        raise SignatureError(f"{KEYS_FILE}: keys must be a list")
    instant = now or datetime.now(tz=UTC)
    active: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise SignatureError(f"{KEYS_FILE}: key entry must be an object")
        key_str = entry.get("key")
        kid = entry.get("keyid")
        expires = entry.get("expires")
        role = entry.get("role")
        if not (
            isinstance(key_str, str)
            and isinstance(kid, str)
            and isinstance(expires, str)
            and isinstance(role, str)
        ):
            raise SignatureError(
                f"{KEYS_FILE}: key entry missing key, keyid, expires, or role"
            )
        if key_id(key_str) != kid:
            raise SignatureError(f"{KEYS_FILE}: keyid {kid} does not match key")
        exp_dt = _parse_utc(expires, where=f"{KEYS_FILE} {kid}")
        if role == "pointer" and exp_dt > instant:
            active[kid] = key_str
    return active


def verify_pointer(
    pointer: Mapping[str, Any],
    root_key: str,
    *,
    keys_doc: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> str:
    """Verify *pointer* against *root_key* (and optional *keys_doc* delegation).

    Returns the verified signing ``keyid``.
    """
    trusted: dict[str, str] = {key_id(root_key): root_key}
    if keys_doc is not None:
        trusted.update(verify_keys_document(keys_doc, root_key, now=now))
    return _verify_envelope(pointer, trusted, where="pointer.json")
