"""Zero-dependency Ed25519 and FIDO2 SSHSIG signing and two-level verification.

Implements pure-Python Ed25519 (Edwards25519, RFC 8032) and OpenSSH FIDO2
``sk-ssh-ed25519@openssh.com`` SSHSIG verification (``PROTOCOL.sshsig`` +
``PROTOCOL.u2f``) using only the standard library so consumer installs require
no external cryptographic binaries or third-party packages.

Key hierarchy:

1. One or more offline root keys (``ed25519:<base64>`` or hardware-backed
   ``sk-ssh-ed25519:<base64>:<application>``), pinned in the client
   (``DEFAULT_INDEX_KEYS``) or configured via ``[toolroom] index-key``, sign
   ``keys.json`` to delegate one or more rotating online pointer signing keys
   with RFC 3339 UTC expiry timestamps (1-of-N root acceptance so a primary +
   backup hardware key can be pinned from day one).
2. Each published ``pointer.json`` carries an algorithm-tagged multi-signature
   envelope (``signatures: [{alg, keyid, sig}]``) over the canonical JSON of
   the document without ``signatures``. Unknown algorithms are skipped so
   future post-quantum algorithms can dual-sign without breaking older clients.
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
"""Prefix identifying a raw Ed25519 public key string."""

SK_KEY_PREFIX = "sk-ssh-ed25519:"
"""Prefix identifying a FIDO2 hardware-backed Ed25519 public key string."""

SK_DEFAULT_APPLICATION = "ssh:"
"""Default OpenSSH FIDO2 application (relying-party ID) string."""

SK_SSH_KEY_TYPE = "sk-ssh-ed25519@openssh.com"
"""OpenSSH wire key-type identifier for FIDO2 Ed25519 hardware keys."""

SSH_ED25519_KEY_TYPE = "ssh-ed25519"
"""OpenSSH wire key-type identifier for standard Ed25519 keys."""

KEYS_FILE = "keys.json"
"""Signed key-delegation document beside `pointer.json` at an index root."""

KEYS_SCHEMA = 1
"""Schema version of `keys.json`."""

SIGNATURE_ALG = "ed25519"
"""Algorithm tag for raw Ed25519 signatures in multi-signature envelopes."""

SSH_SIGNATURE_ALG = "ssh-ed25519"
"""Algorithm tag for OpenSSH ``ssh-ed25519`` SSHSIG envelopes (e.g. ssh-agent)."""

SK_SIGNATURE_ALG = "sk-ssh-ed25519"
"""Algorithm tag for FIDO2 ``sk-ssh-ed25519@openssh.com`` SSHSIG envelopes."""

SSHSIG_KEYS_NAMESPACE = "livery-toolroom-keys"
"""Required SSHSIG namespace when signing `keys.json` with a FIDO2 key."""

SSHSIG_POINTER_NAMESPACE = "livery-toolroom-pointer"
"""Required SSHSIG namespace when signing `pointer.json` with a FIDO2 key."""

_SSHSIG_MAGIC = b"SSHSIG"
_SSHSIG_VERSION = 1
_FIDO_USER_PRESENT = 0x01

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


# --- SSH wire helpers & FIDO2 SSHSIG verification ----------------------------


def _ssh_pack_string(data: bytes) -> bytes:
    return len(data).to_bytes(4, "big") + data


def _ssh_unpack_string(buf: bytes, offset: int, *, where: str) -> tuple[bytes, int]:
    if offset + 4 > len(buf):
        raise SignatureError(f"{where}: truncated SSH string length")
    size = int.from_bytes(buf[offset : offset + 4], "big")
    end = offset + 4 + size
    if end > len(buf):
        raise SignatureError(f"{where}: truncated SSH string payload")
    return buf[offset + 4 : end], end


def _hash_for_sshsig(hash_alg: bytes, message: bytes) -> bytes | None:
    if hash_alg == b"sha512":
        return hashlib.sha512(message).digest()
    if hash_alg == b"sha256":
        return hashlib.sha256(message).digest()
    return None


def extract_sshsig_blob(armored_or_base64: str) -> bytes:
    """Decode an OpenSSH armored SSHSIG block or raw base64 blob."""
    lines = [
        line.strip()
        for line in armored_or_base64.strip().splitlines()
        if line.strip() and not line.strip().startswith("-----")
    ]
    if not lines:
        raise SignatureError("empty SSH signature")
    try:
        return base64.b64decode("".join(lines), validate=True)
    except ValueError as error:
        raise SignatureError(f"malformed base64 in SSH signature: {error}") from None


def _parse_sshsig_v1(
    message: bytes, sshsig_blob: bytes, *, expected_namespace: str
) -> tuple[bytes, bytes, bytes] | None:
    """Unpack an SSHSIG v1 blob into ``(pubkey_blob, sig_blob, signed_data)``."""
    if len(sshsig_blob) < 10 or sshsig_blob[:6] != _SSHSIG_MAGIC:
        return None
    if int.from_bytes(sshsig_blob[6:10], "big") != _SSHSIG_VERSION:
        return None
    try:
        pubkey_blob, pos = _ssh_unpack_string(sshsig_blob, 10, where="sshsig")
        namespace, pos = _ssh_unpack_string(sshsig_blob, pos, where="sshsig")
        reserved, pos = _ssh_unpack_string(sshsig_blob, pos, where="sshsig")
        hash_alg, pos = _ssh_unpack_string(sshsig_blob, pos, where="sshsig")
        sig_blob, pos = _ssh_unpack_string(sshsig_blob, pos, where="sshsig")
    except SignatureError:
        return None
    if pos != len(sshsig_blob) or namespace != expected_namespace.encode("utf-8"):
        return None
    msg_hash = _hash_for_sshsig(hash_alg, message)
    if msg_hash is None:
        return None
    signed_data = (
        _SSHSIG_MAGIC
        + _ssh_pack_string(namespace)
        + _ssh_pack_string(reserved)
        + _ssh_pack_string(hash_alg)
        + _ssh_pack_string(msg_hash)
    )
    return pubkey_blob, sig_blob, signed_data


def build_ssh_sshsig_blob(
    seed: bytes,
    message: bytes,
    *,
    namespace: str,
    hash_alg: str = "sha512",
) -> bytes:
    """Build an OpenSSH ``ssh-ed25519`` SSHSIG binary blob.

    Follows OpenSSH ``PROTOCOL.sshsig`` bit-for-bit so golden vectors and
    tests exercise the exact verification path used for OpenSSH keys and
    SSH agents (including 1Password's SSH agent / ``op-ssh-sign``).
    """
    hash_alg_bytes = hash_alg.encode("ascii")
    msg_hash = _hash_for_sshsig(hash_alg_bytes, message)
    if msg_hash is None:
        raise SignatureError(f"unsupported SSHSIG hash algorithm {hash_alg!r}")
    pub = ed25519_public_key(seed)
    ns_bytes = namespace.encode("utf-8")
    pubkey_blob = _ssh_pack_string(
        SSH_ED25519_KEY_TYPE.encode("ascii")
    ) + _ssh_pack_string(pub)
    signed_data = (
        _SSHSIG_MAGIC
        + _ssh_pack_string(ns_bytes)
        + _ssh_pack_string(b"")
        + _ssh_pack_string(hash_alg_bytes)
        + _ssh_pack_string(msg_hash)
    )
    raw_sig = ed25519_sign(seed, signed_data)
    sig_blob = _ssh_pack_string(
        SSH_ED25519_KEY_TYPE.encode("ascii")
    ) + _ssh_pack_string(raw_sig)
    return (
        _SSHSIG_MAGIC
        + _SSHSIG_VERSION.to_bytes(4, "big")
        + _ssh_pack_string(pubkey_blob)
        + _ssh_pack_string(ns_bytes)
        + _ssh_pack_string(b"")
        + _ssh_pack_string(hash_alg_bytes)
        + _ssh_pack_string(sig_blob)
    )


def verify_ssh_sshsig(
    public_key: bytes,
    message: bytes,
    sshsig_blob: bytes,
    *,
    expected_namespace: str,
) -> bool:
    """Verify an OpenSSH ``ssh-ed25519`` SSHSIG binary blob.

    Enforces exact SSHSIG v1 framing, matching namespace, matching
    ``ssh-ed25519`` public key, and a valid Ed25519 signature over the
    ``PROTOCOL.sshsig`` signed data.
    """
    if len(public_key) != 32:
        return False
    parsed = _parse_sshsig_v1(
        message, sshsig_blob, expected_namespace=expected_namespace
    )
    if parsed is None:
        return False
    pubkey_blob, sig_blob, signed_data = parsed

    try:
        key_type, kpos = _ssh_unpack_string(pubkey_blob, 0, where="pubkey")
        blob_pub, kpos = _ssh_unpack_string(pubkey_blob, kpos, where="pubkey")
    except SignatureError:
        return False
    if (
        kpos != len(pubkey_blob)
        or key_type != SSH_ED25519_KEY_TYPE.encode("ascii")
        or blob_pub != public_key
    ):
        return False

    try:
        sig_type, spos = _ssh_unpack_string(sig_blob, 0, where="sig")
        raw_sig, spos = _ssh_unpack_string(sig_blob, spos, where="sig")
    except SignatureError:
        return False
    if spos != len(sig_blob) or sig_type != SSH_ED25519_KEY_TYPE.encode("ascii"):
        return False
    return ed25519_verify(public_key, signed_data, raw_sig)


def build_sk_sshsig_blob(
    seed: bytes,
    message: bytes,
    *,
    namespace: str,
    application: str = SK_DEFAULT_APPLICATION,
    flags: int = _FIDO_USER_PRESENT,
    counter: int = 1,
    hash_alg: str = "sha512",
) -> bytes:
    """Build an OpenSSH ``sk-ssh-ed25519@openssh.com`` SSHSIG binary blob.

    Follows OpenSSH ``PROTOCOL.sshsig`` and ``PROTOCOL.u2f`` bit-for-bit so
    golden test vectors exercise the exact verification path used for real
    FIDO2 hardware security keys (such as YubiKey or SoloKey).
    """
    hash_alg_bytes = hash_alg.encode("ascii")
    msg_hash = _hash_for_sshsig(hash_alg_bytes, message)
    if msg_hash is None:
        raise SignatureError(f"unsupported SSHSIG hash algorithm {hash_alg!r}")
    pub = ed25519_public_key(seed)
    app_bytes = application.encode("utf-8")
    ns_bytes = namespace.encode("utf-8")
    pubkey_blob = (
        _ssh_pack_string(SK_SSH_KEY_TYPE.encode("ascii"))
        + _ssh_pack_string(pub)
        + _ssh_pack_string(app_bytes)
    )
    signed_data = (
        _SSHSIG_MAGIC
        + _ssh_pack_string(ns_bytes)
        + _ssh_pack_string(b"")
        + _ssh_pack_string(hash_alg_bytes)
        + _ssh_pack_string(msg_hash)
    )
    fido_payload = (
        hashlib.sha256(app_bytes).digest()
        + bytes([flags & 0xFF])
        + counter.to_bytes(4, "big")
        + hashlib.sha256(signed_data).digest()
    )
    raw_sig = ed25519_sign(seed, fido_payload)
    sig_blob = (
        _ssh_pack_string(SK_SSH_KEY_TYPE.encode("ascii"))
        + _ssh_pack_string(raw_sig)
        + bytes([flags & 0xFF])
        + counter.to_bytes(4, "big")
    )
    return (
        _SSHSIG_MAGIC
        + _SSHSIG_VERSION.to_bytes(4, "big")
        + _ssh_pack_string(pubkey_blob)
        + _ssh_pack_string(ns_bytes)
        + _ssh_pack_string(b"")
        + _ssh_pack_string(hash_alg_bytes)
        + _ssh_pack_string(sig_blob)
    )


def verify_sk_sshsig(
    public_key: bytes,
    application: str,
    message: bytes,
    sshsig_blob: bytes,
    *,
    expected_namespace: str,
) -> bool:
    """Verify an OpenSSH ``sk-ssh-ed25519@openssh.com`` SSHSIG binary blob.

    Enforces exact SSHSIG v1 framing, matching namespace, matching public key
    and FIDO2 application (RP ID), FIDO2 User Presence flag (``0x01``), and
    valid Ed25519 signature over ``sha256(app) || flags || counter ||
    sha256(signed_data)``.
    """
    if len(public_key) != 32:
        return False
    parsed = _parse_sshsig_v1(
        message, sshsig_blob, expected_namespace=expected_namespace
    )
    if parsed is None:
        return False
    pubkey_blob, sig_blob, signed_data = parsed

    # Verify embedded public key matches pinned (public_key, application).
    try:
        key_type, kpos = _ssh_unpack_string(pubkey_blob, 0, where="pubkey")
        blob_pub, kpos = _ssh_unpack_string(pubkey_blob, kpos, where="pubkey")
        blob_app, kpos = _ssh_unpack_string(pubkey_blob, kpos, where="pubkey")
    except SignatureError:
        return False
    if (
        kpos != len(pubkey_blob)
        or key_type != SK_SSH_KEY_TYPE.encode("ascii")
        or blob_pub != public_key
        or blob_app != application.encode("utf-8")
    ):
        return False

    # Unpack inner FIDO2 signature: key_type, raw_sig(64), flags(1), counter(4).
    try:
        sig_type, spos = _ssh_unpack_string(sig_blob, 0, where="sig")
        raw_sig, spos = _ssh_unpack_string(sig_blob, spos, where="sig")
    except SignatureError:
        return False
    if sig_type != SK_SSH_KEY_TYPE.encode("ascii") or spos + 5 != len(sig_blob):
        return False
    flags = sig_blob[spos]
    counter_bytes = sig_blob[spos + 1 : spos + 5]
    if (flags & _FIDO_USER_PRESENT) == 0:
        return False

    fido_payload = (
        hashlib.sha256(blob_app).digest()
        + bytes([flags])
        + counter_bytes
        + hashlib.sha256(signed_data).digest()
    )
    return ed25519_verify(public_key, fido_payload, raw_sig)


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


def encode_sk_public_key(
    raw: bytes, *, application: str = SK_DEFAULT_APPLICATION
) -> str:
    """Format a 32-byte FIDO2 Ed25519 key as ``sk-ssh-ed25519:<base64>:<app>``."""
    if len(raw) != 32:
        raise SignatureError(f"Ed25519 public key must be 32 bytes, got {len(raw)}")
    app = application.strip()
    if not app:
        raise SignatureError("sk-ssh-ed25519 application cannot be empty")
    return f"{SK_KEY_PREFIX}{base64.b64encode(raw).decode('ascii')}:{app}"


def decode_sk_public_key(encoded: str) -> tuple[bytes, str]:
    """Parse ``sk-ssh-ed25519:<base64>:<application>`` into ``(32-byte key, app)``."""
    if not encoded.startswith(SK_KEY_PREFIX):
        raise SignatureError(
            f"unsupported FIDO2 public key format {encoded!r};"
            f" expected '{SK_KEY_PREFIX}<base64>:<application>'"
        )
    rest = encoded[len(SK_KEY_PREFIX) :]
    b64_part, sep, app_part = rest.partition(":")
    if not sep or not app_part:
        raise SignatureError(
            f"malformed FIDO2 public key {encoded!r};"
            f" expected '{SK_KEY_PREFIX}<base64>:<application>'"
        )
    try:
        raw = base64.b64decode(b64_part, validate=True)
    except ValueError as error:
        raise SignatureError(f"malformed base64 in FIDO2 public key: {error}") from None
    if len(raw) != 32:
        raise SignatureError(
            f"FIDO2 Ed25519 public key must decode to 32 bytes, got {len(raw)}"
        )
    return raw, app_part


def parse_openssh_public_key(line: str) -> str:
    """Convert an OpenSSH ``.pub`` line into canonical toolroom key format."""
    parts = line.strip().split()
    if len(parts) < 2:
        raise SignatureError("malformed OpenSSH public key line")
    key_type, b64_blob = parts[0], parts[1]
    try:
        blob = base64.b64decode(b64_blob, validate=True)
    except ValueError as error:
        raise SignatureError(
            f"malformed base64 in OpenSSH public key: {error}"
        ) from None
    wire_type, pos = _ssh_unpack_string(blob, 0, where="openssh public key")
    if wire_type.decode("ascii", errors="replace") != key_type:
        raise SignatureError("OpenSSH public key type header mismatch")
    if key_type == SSH_ED25519_KEY_TYPE:
        raw, pos = _ssh_unpack_string(blob, pos, where="openssh public key")
        if pos != len(blob):
            raise SignatureError("trailing bytes in OpenSSH ssh-ed25519 key")
        return encode_public_key(raw)
    if key_type == SK_SSH_KEY_TYPE:
        raw, pos = _ssh_unpack_string(blob, pos, where="openssh public key")
        app_bytes, pos = _ssh_unpack_string(blob, pos, where="openssh public key")
        if pos != len(blob):
            raise SignatureError("trailing bytes in OpenSSH sk-ssh-ed25519 key")
        return encode_sk_public_key(raw, application=app_bytes.decode("utf-8"))
    raise SignatureError(
        f"unsupported OpenSSH key type {key_type!r};"
        f" expected {SSH_ED25519_KEY_TYPE!r} or {SK_SSH_KEY_TYPE!r}"
    )


def validate_public_key(encoded: str) -> None:
    """Validate an ``ed25519:...`` or ``sk-ssh-ed25519:...`` public key string."""
    if encoded.startswith(SK_KEY_PREFIX):
        decode_sk_public_key(encoded)
    else:
        decode_public_key(encoded)


def key_id(encoded_public_key: str) -> str:
    """Deterministic key identifier for *encoded_public_key*."""
    validate_public_key(encoded_public_key)
    return "sha256:" + hashlib.sha256(encoded_public_key.encode("ascii")).hexdigest()


def parse_root_keys(root_keys: str | Sequence[str]) -> tuple[str, ...]:
    """Normalize one or more root public keys (string, comma-separated, or sequence)."""
    items: list[str] = []
    if isinstance(root_keys, str):
        raw_items = root_keys.split(",")
    else:
        raw_items = [part for entry in root_keys for part in entry.split(",")]
    for item in raw_items:
        cleaned = item.strip()
        if cleaned:
            validate_public_key(cleaned)
            if cleaned not in items:
                items.append(cleaned)
    if not items:
        raise SignatureError("at least one root public key is required")
    return tuple(items)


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


def attach_sshsig(
    document: Mapping[str, Any],
    root_public_key: str,
    sshsig: str | bytes,
    *,
    expected_namespace: str = SSHSIG_KEYS_NAMESPACE,
) -> dict[str, Any]:
    """Verify an OpenSSH ``ssh-ed25519`` or ``sk-ssh-ed25519`` SSHSIG and attach it."""
    blob = extract_sshsig_blob(sshsig) if isinstance(sshsig, str) else sshsig
    payload = _canonical_unsigned(document)
    kid = key_id(root_public_key)
    if root_public_key.startswith(SK_KEY_PREFIX):
        raw_pub, app = decode_sk_public_key(root_public_key)
        alg = SK_SIGNATURE_ALG
        ok = verify_sk_sshsig(
            raw_pub, app, payload, blob, expected_namespace=expected_namespace
        )
    else:
        raw_pub = decode_public_key(root_public_key)
        alg = SSH_SIGNATURE_ALG
        ok = verify_ssh_sshsig(
            raw_pub, payload, blob, expected_namespace=expected_namespace
        )
    if not ok:
        raise SignatureError(f"invalid {alg} signature for {kid}")
    sig_b64 = base64.b64encode(blob).decode("ascii")
    existing = document.get("signatures")
    sigs: list[dict[str, str]] = (
        [dict(item) for item in existing if isinstance(item, dict)]
        if isinstance(existing, list)
        else []
    )
    sigs.append({"alg": alg, "keyid": kid, "sig": sig_b64})
    out = {k: v for k, v in document.items() if k != "signatures"}
    out["signatures"] = sigs
    return out


def attach_sk_sshsig(
    document: Mapping[str, Any],
    root_public_key: str,
    sshsig: str | bytes,
    *,
    expected_namespace: str = SSHSIG_KEYS_NAMESPACE,
) -> dict[str, Any]:
    """Verify a FIDO2 ``sk-ssh-ed25519`` SSHSIG over *document* and attach it."""
    decode_sk_public_key(root_public_key)
    return attach_sshsig(
        document, root_public_key, sshsig, expected_namespace=expected_namespace
    )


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
    """One online signing key delegated by an offline root key in `keys.json`."""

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
    expected_namespace: str = SSHSIG_POINTER_NAMESPACE,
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
        if alg not in (SIGNATURE_ALG, SSH_SIGNATURE_ALG, SK_SIGNATURE_ALG):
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
        if alg == SIGNATURE_ALG:
            if pub_encoded.startswith(KEY_PREFIX) and ed25519_verify(
                decode_public_key(pub_encoded), payload, sig_bytes
            ):
                return kid
            raise SignatureError(f"{where}: invalid {alg} signature for {kid}")
        if alg == SSH_SIGNATURE_ALG:
            if pub_encoded.startswith(KEY_PREFIX) and verify_ssh_sshsig(
                decode_public_key(pub_encoded),
                payload,
                sig_bytes,
                expected_namespace=expected_namespace,
            ):
                return kid
            raise SignatureError(f"{where}: invalid {alg} signature for {kid}")
        if pub_encoded.startswith(SK_KEY_PREFIX):
            raw_pub, app = decode_sk_public_key(pub_encoded)
            if verify_sk_sshsig(
                raw_pub,
                app,
                payload,
                sig_bytes,
                expected_namespace=expected_namespace,
            ):
                return kid
        raise SignatureError(f"{where}: invalid {alg} signature for {kid}")
    if not saw_supported:
        raise SignatureError(f"{where}: no supported signature algorithm found")
    raise SignatureError(f"{where}: no signature matches a trusted active key")


def verify_keys_document(
    document: Mapping[str, Any],
    root_key: str | Sequence[str],
    *,
    now: datetime | None = None,
) -> dict[str, str]:
    """Verify `keys.json` against *root_key* (1-of-N) and return active pointer keys."""
    if document.get("schema") != KEYS_SCHEMA:
        raise SignatureError(f"{KEYS_FILE}: expected schema {KEYS_SCHEMA}")
    roots = parse_root_keys(root_key)
    trusted_roots = {key_id(k): k for k in roots}
    _verify_envelope(
        document,
        trusted_roots,
        where=KEYS_FILE,
        expected_namespace=SSHSIG_KEYS_NAMESPACE,
    )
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
    root_key: str | Sequence[str],
    *,
    keys_doc: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> str:
    """Verify *pointer* against *root_key* (1-of-N) and optional *keys_doc* delegation.

    Returns the verified signing ``keyid``.
    """
    roots = parse_root_keys(root_key)
    trusted: dict[str, str] = {key_id(k): k for k in roots}
    if keys_doc is not None:
        trusted.update(verify_keys_document(keys_doc, roots, now=now))
    return _verify_envelope(
        pointer,
        trusted,
        where="pointer.json",
        expected_namespace=SSHSIG_POINTER_NAMESPACE,
    )
