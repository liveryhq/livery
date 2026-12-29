r"""Ed25519 and FIDO2 SSHSIG signing and two-level CBOR envelope verification.

Delegates Ed25519 key derivation, signing, verification, and canonical
main-subgroup public-key point validation (rejecting small-order keys such as
the identity point) to libsodium through PyCA ``pynacl``, while maintaining
wire compatibility with ``ed25519:``, OpenSSH ``ssh-ed25519`` SSHSIG, and
OpenSSH FIDO2 ``sk-ssh-ed25519@openssh.com`` SSHSIG (``PROTOCOL.sshsig`` +
``PROTOCOL.u2f``).

Wire format for both ``keys.cbor`` and ``pointer.cbor`` is a deterministic
CBOR 2-element array::

    [payload_bytes: bstr, signatures: [{"alg": tstr, "keyid": tstr, "sig": bstr}]]

Signatures are verified directly over ``payload_bytes`` before decoding the
inner CBOR payload map:

1. Raw ``alg = "ed25519"`` (64-byte signature) binds the document namespace by
   signing ``namespace + b"\\x00" + payload_bytes`` (``livery-toolroom-keys`` or
   ``livery-toolroom-pointer``).
2. OpenSSH ``ssh-ed25519`` and FIDO2 ``sk-ssh-ed25519`` store raw binary
   SSHSIG v1 blobs whose ``PROTOCOL.sshsig`` header binds the same namespace.
3. Both inner CBOR payload maps carry explicit ``role`` (``"keys"`` or
   ``"pointer"``), ``schema = 1``, monotonic positive ``version``, and exact
   20-byte ASCII RFC 3339 UTC ``Z`` timestamps (``YYYY-MM-DDTHH:MM:SSZ``).
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar

from nacl import bindings as _nacl
from nacl import exceptions as _nacl_exc

from livery.strongroom import Digest, FormatError, cbor
from livery.toolroom._errors import ToolroomError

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

KEYS_FILE = "keys.cbor"
"""Signed CBOR key-delegation envelope beside `pointer.cbor` at an index root."""

KEYS_SCHEMA = 1
"""Schema version of `keys.cbor`."""

POINTER_FILE = "pointer.cbor"
"""Signed CBOR pointer envelope at an index root."""

POINTER_SCHEMA = 1
"""Schema version of `pointer.cbor`."""

ROLE_KEYS = "keys"
"""Inner payload ``role`` tag required inside `keys.cbor`."""

ROLE_POINTER = "pointer"
"""Inner payload ``role`` tag required inside `pointer.cbor`."""

SIGNATURE_ALG = "ed25519"
"""Algorithm tag for raw Ed25519 signatures in multi-signature envelopes."""

SSH_SIGNATURE_ALG = "ssh-ed25519"
"""Algorithm tag for OpenSSH ``ssh-ed25519`` SSHSIG envelopes (e.g. ssh-agent)."""

SK_SIGNATURE_ALG = "sk-ssh-ed25519"
"""Algorithm tag for FIDO2 ``sk-ssh-ed25519@openssh.com`` SSHSIG envelopes."""

SSHSIG_KEYS_NAMESPACE = "livery-toolroom-keys"
"""Required namespace when signing `keys.cbor`."""

SSHSIG_POINTER_NAMESPACE = "livery-toolroom-pointer"
"""Required namespace when signing `pointer.cbor`."""

_SSHSIG_MAGIC = b"SSHSIG"
_SSHSIG_VERSION = 1
_FIDO_USER_PRESENT = 0x01
_UTC_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_SIG_KEYS = frozenset({"alg", "keyid", "sig"})
_TOOL_REQUIRED_KEYS = frozenset({"core", "record"})
_TOOL_ALLOWED_KEYS = frozenset({"core", "record", "surface"})

# --- Public cryptographic primitives (libsodium via PyNaCl) ------------------


class SignatureError(ToolroomError, ValueError):
    """A key, signature, or signed document that fails verification."""

    CODES: ClassVar[tuple[str, ...]] = (
        "expired_key",
        "expired_pointer",
        "invalid_digest",
        "invalid_envelope",
        "invalid_payload",
        "invalid_public_key",
        "invalid_seed",
        "invalid_signature",
        "invalid_sshsig",
        "invalid_timestamp",
        "invalid_version",
        "unsigned_document",
        "unsupported_algorithm",
        "untrusted_signer",
        "version_rollback",
    )


def _is_valid_public_key(public_key: bytes) -> bool:
    """Whether *public_key* is a 32-byte canonical non-small-order Ed25519 point."""
    return len(
        public_key
    ) == _nacl.crypto_sign_PUBLICKEYBYTES and _nacl.crypto_core_ed25519_is_valid_point(
        public_key
    )


def ed25519_public_key(seed: bytes) -> bytes:
    """Derive the 32-byte Ed25519 public key from a 32-byte *seed*."""
    if len(seed) != _nacl.crypto_sign_SEEDBYTES:
        raise SignatureError(
            f"Ed25519 seed must be 32 bytes, got {len(seed)}",
            code="invalid_seed",
        )
    public_key, _secret_key = _nacl.crypto_sign_seed_keypair(seed)
    return public_key


def ed25519_sign(seed: bytes, message: bytes) -> bytes:
    """Sign *message* with a 32-byte Ed25519 *seed*, returning a 64-byte signature."""
    if len(seed) != _nacl.crypto_sign_SEEDBYTES:
        raise SignatureError(
            f"Ed25519 seed must be 32 bytes, got {len(seed)}",
            code="invalid_seed",
        )
    _public_key, secret_key = _nacl.crypto_sign_seed_keypair(seed)
    return _nacl.crypto_sign(message, secret_key)[: _nacl.crypto_sign_BYTES]


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Verify a 64-byte Ed25519 *signature* over *message* under *public_key*."""
    if (
        not _is_valid_public_key(public_key)
        or len(signature) != _nacl.crypto_sign_BYTES
    ):
        return False
    try:
        _nacl.crypto_sign_open(signature + message, public_key)
    except _nacl_exc.BadSignatureError:
        return False
    return True


# --- SSH wire helpers & FIDO2 SSHSIG verification ----------------------------


def _ssh_pack_string(data: bytes) -> bytes:
    return len(data).to_bytes(4, "big") + data


def _ssh_unpack_string(buf: bytes, offset: int, *, where: str) -> tuple[bytes, int]:
    if offset + 4 > len(buf):
        raise SignatureError(
            f"{where}: truncated SSH string length", code="invalid_sshsig"
        )
    size = int.from_bytes(buf[offset : offset + 4], "big")
    end = offset + 4 + size
    if end > len(buf):
        raise SignatureError(
            f"{where}: truncated SSH string payload", code="invalid_sshsig"
        )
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
        raise SignatureError("empty SSH signature", code="invalid_sshsig")
    try:
        return base64.b64decode("".join(lines), validate=True)
    except ValueError as error:
        raise SignatureError(
            f"malformed base64 in SSH signature: {error}",
            code="invalid_sshsig",
        ) from None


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
        raise SignatureError(
            f"unsupported SSHSIG hash algorithm {hash_alg!r}",
            code="unsupported_algorithm",
        )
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
    if not _is_valid_public_key(public_key):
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
        raise SignatureError(
            f"unsupported SSHSIG hash algorithm {hash_alg!r}",
            code="unsupported_algorithm",
        )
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
    if not _is_valid_public_key(public_key):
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
        raise SignatureError(
            f"Ed25519 public key must be 32 bytes, got {len(raw)}",
            code="invalid_public_key",
        )
    return KEY_PREFIX + base64.b64encode(raw).decode("ascii")


def decode_public_key(encoded: str) -> bytes:
    """Parse an ``ed25519:<base64>`` key string into 32 raw bytes."""
    if not encoded.startswith(KEY_PREFIX):
        raise SignatureError(
            f"unsupported public key format {encoded!r};"
            f" expected '{KEY_PREFIX}<base64>'",
            code="invalid_public_key",
        )
    body = encoded[len(KEY_PREFIX) :]
    try:
        raw = base64.b64decode(body, validate=True)
    except ValueError as error:
        raise SignatureError(
            f"malformed base64 in public key: {error}",
            code="invalid_public_key",
        ) from None
    if len(raw) != 32:
        raise SignatureError(
            f"Ed25519 public key must decode to 32 bytes, got {len(raw)}",
            code="invalid_public_key",
        )
    if not _is_valid_public_key(raw):
        raise SignatureError(
            "Ed25519 public key is not a valid main-subgroup curve point",
            code="invalid_public_key",
        )
    return raw


def encode_sk_public_key(
    raw: bytes, *, application: str = SK_DEFAULT_APPLICATION
) -> str:
    """Format a 32-byte FIDO2 Ed25519 key as ``sk-ssh-ed25519:<base64>:<app>``."""
    if len(raw) != 32:
        raise SignatureError(
            f"Ed25519 public key must be 32 bytes, got {len(raw)}",
            code="invalid_public_key",
        )
    app = application.strip()
    if not app:
        raise SignatureError(
            "sk-ssh-ed25519 application cannot be empty",
            code="invalid_public_key",
        )
    return f"{SK_KEY_PREFIX}{base64.b64encode(raw).decode('ascii')}:{app}"


def decode_sk_public_key(encoded: str) -> tuple[bytes, str]:
    """Parse ``sk-ssh-ed25519:<base64>:<application>`` into ``(32-byte key, app)``."""
    if not encoded.startswith(SK_KEY_PREFIX):
        raise SignatureError(
            f"unsupported FIDO2 public key format {encoded!r};"
            f" expected '{SK_KEY_PREFIX}<base64>:<application>'",
            code="invalid_public_key",
        )
    rest = encoded[len(SK_KEY_PREFIX) :]
    b64_part, sep, app_part = rest.partition(":")
    if not sep or not app_part:
        raise SignatureError(
            f"malformed FIDO2 public key {encoded!r};"
            f" expected '{SK_KEY_PREFIX}<base64>:<application>'",
            code="invalid_public_key",
        )
    try:
        raw = base64.b64decode(b64_part, validate=True)
    except ValueError as error:
        raise SignatureError(
            f"malformed base64 in FIDO2 public key: {error}",
            code="invalid_public_key",
        ) from None
    if len(raw) != 32:
        raise SignatureError(
            f"FIDO2 Ed25519 public key must decode to 32 bytes, got {len(raw)}",
            code="invalid_public_key",
        )
    if not _is_valid_public_key(raw):
        raise SignatureError(
            "FIDO2 Ed25519 public key is not a valid main-subgroup curve point",
            code="invalid_public_key",
        )
    return raw, app_part


def parse_openssh_public_key(line: str) -> str:
    """Convert an OpenSSH ``.pub`` line into canonical toolroom key format."""
    parts = line.strip().split()
    if len(parts) < 2:
        raise SignatureError(
            "malformed OpenSSH public key line", code="invalid_public_key"
        )
    key_type, b64_blob = parts[0], parts[1]
    try:
        blob = base64.b64decode(b64_blob, validate=True)
    except ValueError as error:
        raise SignatureError(
            f"malformed base64 in OpenSSH public key: {error}",
            code="invalid_public_key",
        ) from None
    wire_type, pos = _ssh_unpack_string(blob, 0, where="openssh public key")
    if wire_type.decode("ascii", errors="replace") != key_type:
        raise SignatureError(
            "OpenSSH public key type header mismatch", code="invalid_public_key"
        )
    if key_type == SSH_ED25519_KEY_TYPE:
        raw, pos = _ssh_unpack_string(blob, pos, where="openssh public key")
        if pos != len(blob):
            raise SignatureError(
                "trailing bytes in OpenSSH ssh-ed25519 key",
                code="invalid_public_key",
            )
        encoded = encode_public_key(raw)
        validate_public_key(encoded)
        return encoded
    if key_type == SK_SSH_KEY_TYPE:
        raw, pos = _ssh_unpack_string(blob, pos, where="openssh public key")
        app_bytes, pos = _ssh_unpack_string(blob, pos, where="openssh public key")
        if pos != len(blob):
            raise SignatureError(
                "trailing bytes in OpenSSH sk-ssh-ed25519 key",
                code="invalid_public_key",
            )
        encoded = encode_sk_public_key(raw, application=app_bytes.decode("utf-8"))
        validate_public_key(encoded)
        return encoded
    raise SignatureError(
        f"unsupported OpenSSH key type {key_type!r};"
        f" expected {SSH_ED25519_KEY_TYPE!r} or {SK_SSH_KEY_TYPE!r}",
        code="invalid_public_key",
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
        raise SignatureError(
            "at least one root public key is required",
            code="invalid_public_key",
        )
    return tuple(items)


def generate_keypair() -> tuple[bytes, str]:
    """Generate a fresh ``(32-byte seed, ed25519:<base64> public key)`` pair."""
    seed = secrets.token_bytes(32)
    return seed, encode_public_key(ed25519_public_key(seed))


def _ed25519_signing_message(namespace: str, payload_bytes: bytes) -> bytes:
    """Bind *namespace* ahead of *payload_bytes* for raw Ed25519 signatures."""
    return namespace.encode("ascii") + b"\x00" + payload_bytes


def _digest_bytes(value: Any, *, where: str) -> bytes:
    """Normalize a 32-byte digest, `Digest`, or ``sha256:<hex>`` to ``bytes(32)``."""
    if isinstance(value, Digest):
        return bytes.fromhex(value.encoded)
    if type(value) is bytes:
        if len(value) != 32:
            raise SignatureError(
                f"{where}: expected a 32-byte sha256 digest,"
                f" got {len(value)}-byte bstr",
                code="invalid_digest",
            )
        return value
    if isinstance(value, str):
        try:
            parsed = Digest.parse(value)
        except (ValueError, FormatError) as error:
            raise SignatureError(
                f"{where}: invalid digest {value!r} ({error})",
                code="invalid_digest",
            ) from None
        return bytes.fromhex(parsed.encoded)
    raise SignatureError(
        f"{where}: expected a 32-byte digest or 'sha256:<hex>' string,"
        f" got {type(value).__name__} ({value!r})",
        code="invalid_digest",
    )


def encode_pointer_payload(
    *,
    tools: Mapping[str, Mapping[str, Any]],
    version: int | None = 1,
    expires: str = "",
    algorithm: str = "sha256",
    schema: int = POINTER_SCHEMA,
    role: str = ROLE_POINTER,
) -> dict[str, Any]:
    """Build a canonical inner CBOR payload mapping for ``pointer.cbor``."""
    if algorithm != "sha256":
        raise SignatureError(
            f"{POINTER_FILE}: unsupported algorithm {algorithm!r}; expected 'sha256'",
            code="unsupported_algorithm",
        )
    encoded_tools: dict[str, dict[str, bytes]] = {}
    for name in sorted(tools):
        entry = tools[name]
        if not isinstance(entry, Mapping):
            raise SignatureError(
                f"{POINTER_FILE}: tools.{name} must be a mapping,"
                f" got {type(entry).__name__} ({entry!r})",
                code="invalid_payload",
            )
        extra = set(entry) - _TOOL_ALLOWED_KEYS
        if extra:
            raise SignatureError(
                f"{POINTER_FILE}: tools.{name} has unknown keys {sorted(extra)};"
                f" allowed keys are {sorted(_TOOL_ALLOWED_KEYS)}",
                code="invalid_payload",
            )
        missing = _TOOL_REQUIRED_KEYS - set(entry)
        if missing:
            raise SignatureError(
                f"{POINTER_FILE}: tools.{name} missing required keys"
                f" {sorted(missing)} (got {sorted(entry)})",
                code="invalid_payload",
            )
        row: dict[str, bytes] = {
            "core": _digest_bytes(entry["core"], where=f"{POINTER_FILE} {name}.core"),
            "record": _digest_bytes(
                entry["record"], where=f"{POINTER_FILE} {name}.record"
            ),
        }
        if "surface" in entry and entry["surface"] is not None:
            row["surface"] = _digest_bytes(
                entry["surface"], where=f"{POINTER_FILE} {name}.surface"
            )
        encoded_tools[name] = row
    payload: dict[str, Any] = {
        "schema": schema,
        "role": role,
        "algorithm": algorithm,
        "tools": encoded_tools,
    }
    if version is not None:
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise SignatureError(
                f"{POINTER_FILE}: version must be a positive integer,"
                f" got {version!r} ({type(version).__name__})",
                code="invalid_version",
            )
        payload["version"] = version
    if expires:
        _parse_utc(expires, where=POINTER_FILE)
        payload["expires"] = expires
    return payload


def decode_pointer_payload(
    payload_bytes: bytes, *, where: str = POINTER_FILE
) -> dict[str, Any]:
    """Decode and validate an inner ``pointer.cbor`` CBOR payload mapping.

    Requires ``bstr(32)`` digests on the wire and formats them as
    ``sha256:<hex>`` strings in the returned mapping for callers.
    """
    try:
        raw = cbor.decode(payload_bytes)
    except (ValueError, FormatError) as error:
        raise SignatureError(
            f"{where}: invalid CBOR payload ({error})", code="invalid_payload"
        ) from None
    if not isinstance(raw, dict):
        raise SignatureError(
            f"{where}: payload must be a CBOR map, got {type(raw).__name__}",
            code="invalid_payload",
        )
    if raw.get("schema") != POINTER_SCHEMA:
        raise SignatureError(
            f"{where}: expected schema {POINTER_SCHEMA}, got {raw.get('schema')!r}",
            code="invalid_payload",
        )
    if raw.get("role") != ROLE_POINTER:
        raise SignatureError(
            f"{where}: expected role {ROLE_POINTER!r}, got {raw.get('role')!r}",
            code="invalid_payload",
        )
    algorithm = raw.get("algorithm")
    if algorithm != "sha256":
        raise SignatureError(
            f"{where}: expected algorithm 'sha256', got {algorithm!r}",
            code="unsupported_algorithm",
        )
    raw_tools = raw.get("tools")
    if not isinstance(raw_tools, dict):
        raise SignatureError(
            f"{where}: tools must be a CBOR map, got {type(raw_tools).__name__}",
            code="invalid_payload",
        )
    tools: dict[str, dict[str, str]] = {}
    for name, entry in raw_tools.items():
        if not isinstance(name, str) or not isinstance(entry, dict):
            raise SignatureError(
                f"{where}: tools entry ({name!r}: {type(entry).__name__}) must map"
                " tool name string to CBOR map",
                code="invalid_payload",
            )
        extra = set(entry) - _TOOL_ALLOWED_KEYS
        missing = _TOOL_REQUIRED_KEYS - set(entry)
        if extra or missing:
            parts: list[str] = []
            if missing:
                parts.append(f"missing {sorted(missing)}")
            if extra:
                parts.append(f"unexpected {sorted(extra)}")
            raise SignatureError(
                f"{where}: tools.{name} must have core, record, and optional surface"
                f" ({', '.join(parts)}; got {sorted(entry)})",
                code="invalid_payload",
            )
        row: dict[str, str] = {}
        for field_name in ("core", "record", "surface"):
            if field_name not in entry:
                continue
            val = entry[field_name]
            if type(val) is not bytes or len(val) != 32:
                actual = (
                    f"{len(val)}-byte bstr"
                    if type(val) is bytes
                    else f"{type(val).__name__} ({val!r})"
                )
                raise SignatureError(
                    f"{where}: tools.{name}.{field_name} must be a 32-byte bstr,"
                    f" got {actual}",
                    code="invalid_digest",
                )
            row[field_name] = f"{algorithm}:{val.hex()}"
        tools[name] = row
    out: dict[str, Any] = {
        "schema": POINTER_SCHEMA,
        "role": ROLE_POINTER,
        "algorithm": algorithm,
        "tools": tools,
    }
    if "version" in raw:
        out["version"] = raw["version"]
    if "expires" in raw:
        out["expires"] = raw["expires"]
    return out


def decode_keys_payload(
    payload_bytes: bytes, *, where: str = KEYS_FILE
) -> dict[str, Any]:
    """Decode and validate an inner ``keys.cbor`` CBOR payload mapping."""
    try:
        raw = cbor.decode(payload_bytes)
    except (ValueError, FormatError) as error:
        raise SignatureError(
            f"{where}: invalid CBOR payload ({error})", code="invalid_payload"
        ) from None
    if not isinstance(raw, dict):
        raise SignatureError(
            f"{where}: payload must be a CBOR map, got {type(raw).__name__}",
            code="invalid_payload",
        )
    if raw.get("schema") != KEYS_SCHEMA:
        raise SignatureError(
            f"{where}: expected schema {KEYS_SCHEMA}, got {raw.get('schema')!r}",
            code="invalid_payload",
        )
    if raw.get("role") != ROLE_KEYS:
        raise SignatureError(
            f"{where}: expected role {ROLE_KEYS!r}, got {raw.get('role')!r}",
            code="invalid_payload",
        )
    if not isinstance(raw.get("keys"), list):
        raise SignatureError(
            f"{where}: keys must be a CBOR array, got {type(raw.get('keys')).__name__}",
            code="invalid_payload",
        )
    return raw


def encode_envelope(
    payload: Mapping[str, Any] | bytes,
    signatures: Sequence[Mapping[str, Any]] = (),
) -> bytes:
    """Encode ``[payload_bytes, signatures]`` as deterministic CBOR bytes."""
    if isinstance(payload, bytes):
        payload_bytes = payload
    else:
        payload_bytes = cbor.encode(dict(payload))
    normalized: list[dict[str, Any]] = []
    for idx, entry in enumerate(signatures):
        alg = entry.get("alg")
        kid = entry.get("keyid")
        sig = entry.get("sig")
        if (
            not isinstance(alg, str)
            or not isinstance(kid, str)
            or type(sig) is not bytes
        ):
            raise SignatureError(
                f"signatures[{idx}] must have str alg, str keyid, and bytes sig;"
                f" got alg={type(alg).__name__}, keyid={type(kid).__name__},"
                f" sig={type(sig).__name__}",
                code="invalid_envelope",
            )
        normalized.append({"alg": alg, "keyid": kid, "sig": sig})
    return cbor.encode([payload_bytes, normalized])


def decode_envelope(
    raw: bytes, *, where: str = POINTER_FILE
) -> tuple[bytes, list[dict[str, Any]]]:
    """Decode ``[payload_bytes, signatures]`` without decoding ``payload_bytes``."""
    if type(raw) is not bytes:
        raise SignatureError(
            f"{where}: envelope must be CBOR bytes, got {type(raw).__name__}",
            code="invalid_envelope",
        )
    try:
        outer = cbor.decode(raw)
    except (ValueError, FormatError) as error:
        raise SignatureError(
            f"{where}: malformed CBOR envelope ({error})",
            code="invalid_envelope",
        ) from None
    if not isinstance(outer, list) or len(outer) != 2:
        actual = (
            f"{len(outer)}-element array"
            if isinstance(outer, list)
            else type(outer).__name__
        )
        raise SignatureError(
            f"{where}: envelope must be a 2-element CBOR array [payload, signatures],"
            f" got {actual}",
            code="invalid_envelope",
        )
    payload_bytes, raw_sigs = outer
    if type(payload_bytes) is not bytes:
        raise SignatureError(
            f"{where}: envelope payload must be a CBOR bstr,"
            f" got {type(payload_bytes).__name__}",
            code="invalid_envelope",
        )
    if not isinstance(raw_sigs, list):
        raise SignatureError(
            f"{where}: envelope signatures must be a CBOR array,"
            f" got {type(raw_sigs).__name__}",
            code="invalid_envelope",
        )
    sigs: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_sigs):
        if not isinstance(entry, dict) or set(entry) != _SIG_KEYS:
            actual = (
                f"keys {sorted(entry)}"
                if isinstance(entry, dict)
                else type(entry).__name__
            )
            raise SignatureError(
                f"{where}: signatures[{idx}] must be a map with exact keys"
                f" {sorted(_SIG_KEYS)}, got {actual}",
                code="invalid_envelope",
            )
        alg = entry["alg"]
        kid = entry["keyid"]
        sig = entry["sig"]
        if (
            not isinstance(alg, str)
            or not isinstance(kid, str)
            or type(sig) is not bytes
        ):
            raise SignatureError(
                f"{where}: signatures[{idx}] must have str alg, str keyid, and"
                f" bytes sig; got alg={type(alg).__name__},"
                f" keyid={type(kid).__name__}, sig={type(sig).__name__}",
                code="invalid_envelope",
            )
        sigs.append({"alg": alg, "keyid": kid, "sig": sig})
    return payload_bytes, sigs


def _prepare_envelope(
    document: Mapping[str, Any] | bytes,
    *,
    namespace: str,
    where: str,
) -> tuple[bytes, list[dict[str, Any]]]:
    """Return ``(payload_bytes, existing_sigs)`` from a mapping or CBOR envelope."""
    if type(document) is bytes:
        return decode_envelope(document, where=where)
    assert isinstance(document, Mapping)
    clean = {k: v for k, v in document.items() if k != "signatures"}
    if namespace == SSHSIG_POINTER_NAMESPACE and "tools" in clean:
        payload_map = encode_pointer_payload(
            tools=clean["tools"],
            version=clean.get("version"),
            expires=str(clean.get("expires", "")),
            algorithm=str(clean.get("algorithm", "sha256")),
            schema=clean.get("schema", POINTER_SCHEMA),
            role=str(clean.get("role", ROLE_POINTER)),
        )
    elif namespace == SSHSIG_KEYS_NAMESPACE:
        payload_map = dict(clean)
        payload_map.setdefault("role", ROLE_KEYS)
    else:
        payload_map = clean
    return cbor.encode(payload_map), []


def sign_document(
    document: Mapping[str, Any] | bytes,
    seed: bytes,
    *,
    namespace: str = SSHSIG_POINTER_NAMESPACE,
) -> bytes:
    """Sign *document* with domain-separated Ed25519 and return CBOR bytes."""
    where = KEYS_FILE if namespace == SSHSIG_KEYS_NAMESPACE else POINTER_FILE
    payload_bytes, sigs = _prepare_envelope(document, namespace=namespace, where=where)
    pub = encode_public_key(ed25519_public_key(seed))
    kid = key_id(pub)
    sig_bytes = ed25519_sign(seed, _ed25519_signing_message(namespace, payload_bytes))
    sigs.append({"alg": SIGNATURE_ALG, "keyid": kid, "sig": sig_bytes})
    return encode_envelope(payload_bytes, sigs)


def attach_sshsig(
    document: Mapping[str, Any] | bytes,
    root_public_key: str,
    sshsig: str | bytes,
    *,
    expected_namespace: str = SSHSIG_KEYS_NAMESPACE,
) -> bytes:
    """Verify an OpenSSH ``ssh-ed25519`` or ``sk-ssh-ed25519`` SSHSIG and attach it."""
    where = KEYS_FILE if expected_namespace == SSHSIG_KEYS_NAMESPACE else POINTER_FILE
    payload_bytes, sigs = _prepare_envelope(
        document, namespace=expected_namespace, where=where
    )
    blob = extract_sshsig_blob(sshsig) if isinstance(sshsig, str) else sshsig
    kid = key_id(root_public_key)
    if root_public_key.startswith(SK_KEY_PREFIX):
        raw_pub, app = decode_sk_public_key(root_public_key)
        alg = SK_SIGNATURE_ALG
        ok = verify_sk_sshsig(
            raw_pub, app, payload_bytes, blob, expected_namespace=expected_namespace
        )
    else:
        raw_pub = decode_public_key(root_public_key)
        alg = SSH_SIGNATURE_ALG
        ok = verify_ssh_sshsig(
            raw_pub, payload_bytes, blob, expected_namespace=expected_namespace
        )
    if not ok:
        raise SignatureError(
            f"invalid {alg} signature for {kid}", code="invalid_signature"
        )
    sigs.append({"alg": alg, "keyid": kid, "sig": blob})
    return encode_envelope(payload_bytes, sigs)


def attach_sk_sshsig(
    document: Mapping[str, Any] | bytes,
    root_public_key: str,
    sshsig: str | bytes,
    *,
    expected_namespace: str = SSHSIG_KEYS_NAMESPACE,
) -> bytes:
    """Verify a FIDO2 ``sk-ssh-ed25519`` SSHSIG over *document* and attach it."""
    decode_sk_public_key(root_public_key)
    return attach_sshsig(
        document, root_public_key, sshsig, expected_namespace=expected_namespace
    )


def _parse_utc(timestamp: Any, *, where: str) -> datetime:
    if (
        not isinstance(timestamp, str)
        or len(timestamp) != 20
        or _UTC_Z_RE.fullmatch(timestamp) is None
    ):
        raise SignatureError(
            f"{where}: timestamp {timestamp!r} must be exact 20-byte ASCII"
            " YYYY-MM-DDTHH:MM:SSZ",
            code="invalid_timestamp",
        )
    try:
        return datetime.fromisoformat(timestamp[:-1] + "+00:00")
    except ValueError as error:
        raise SignatureError(
            f"{where}: invalid timestamp {timestamp!r}: {error}",
            code="invalid_timestamp",
        ) from None


@dataclass(frozen=True)
class DelegatedKey:
    """One online signing key delegated by an offline root key in `keys.cbor`."""

    key: str
    expires: str
    role: str = ROLE_POINTER

    def to_json(self) -> dict[str, str]:
        """Serialise this delegated key entry for `keys.cbor`."""
        _parse_utc(self.expires, where=f"{KEYS_FILE} {key_id(self.key)}")
        return {
            "key": self.key,
            "keyid": key_id(self.key),
            "expires": self.expires,
            "role": self.role,
        }


def _parse_version(document: Mapping[str, Any], *, where: str) -> int | None:
    """Read optional positive integer ``version`` from a signed document."""
    if "version" not in document:
        return None
    raw = document["version"]
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise SignatureError(
            f"{where}: version must be a positive integer",
            code="invalid_version",
        )
    return raw


def sign_keys_document(
    root_seed: bytes,
    delegated: Sequence[DelegatedKey],
    *,
    version: int | None = 1,
) -> bytes:
    """Build and sign a `keys.cbor` delegation envelope using *root_seed*.

    *version* defaults to ``1``; pass ``version=None`` only to construct an
    unversioned document for refusal testing.
    """
    doc: dict[str, Any] = {
        "schema": KEYS_SCHEMA,
        "role": ROLE_KEYS,
        "keys": [item.to_json() for item in delegated],
    }
    if version is not None:
        if isinstance(version, bool) or version < 1:
            raise SignatureError(
                f"{KEYS_FILE}: version must be a positive integer",
                code="invalid_version",
            )
        doc["version"] = version
    return sign_document(doc, root_seed, namespace=SSHSIG_KEYS_NAMESPACE)


def _verify_envelope_bytes(
    payload_bytes: bytes,
    sigs: Sequence[Mapping[str, Any]],
    trusted: Mapping[str, str],
    *,
    where: str,
    expected_namespace: str,
    expired_keys: Mapping[str, str] | None = None,
) -> str:
    """Verify at least one signature directly over raw *payload_bytes*."""
    if not sigs:
        raise SignatureError(
            f"{where}: unsigned document (no signatures)",
            code="unsigned_document",
        )
    saw_supported = False
    unsupported_algs: list[str] = []
    seen_kids: list[str] = []
    expired_hits: list[tuple[str, str]] = []
    for entry in sigs:
        alg = entry["alg"]
        kid = str(entry["keyid"])
        sig_bytes = entry["sig"]
        if alg not in (SIGNATURE_ALG, SSH_SIGNATURE_ALG, SK_SIGNATURE_ALG):
            unsupported_algs.append(str(alg))
            continue
        saw_supported = True
        seen_kids.append(kid)
        pub_encoded = trusted.get(kid)
        if pub_encoded is None:
            if expired_keys and kid in expired_keys:
                expired_hits.append((kid, expired_keys[kid]))
            continue
        if alg == SIGNATURE_ALG:
            if pub_encoded.startswith(KEY_PREFIX) and ed25519_verify(
                decode_public_key(pub_encoded),
                _ed25519_signing_message(expected_namespace, payload_bytes),
                sig_bytes,
            ):
                return kid
            raise SignatureError(
                f"{where}: invalid {alg} signature for {kid}",
                code="invalid_signature",
            )
        if alg == SSH_SIGNATURE_ALG:
            if pub_encoded.startswith(KEY_PREFIX) and verify_ssh_sshsig(
                decode_public_key(pub_encoded),
                payload_bytes,
                sig_bytes,
                expected_namespace=expected_namespace,
            ):
                return kid
            raise SignatureError(
                f"{where}: invalid {alg} signature for {kid}",
                code="invalid_signature",
            )
        if pub_encoded.startswith(SK_KEY_PREFIX):
            raw_pub, app = decode_sk_public_key(pub_encoded)
            if verify_sk_sshsig(
                raw_pub,
                app,
                payload_bytes,
                sig_bytes,
                expected_namespace=expected_namespace,
            ):
                return kid
        raise SignatureError(
            f"{where}: invalid {alg} signature for {kid}",
            code="invalid_signature",
        )
    if not saw_supported:
        raise SignatureError(
            f"{where}: no supported signature algorithm found"
            f" (saw {unsupported_algs}; supported: {SIGNATURE_ALG},"
            f" {SSH_SIGNATURE_ALG}, {SK_SIGNATURE_ALG})",
            code="unsupported_algorithm",
        )
    if expired_hits:
        kid, expired_at = expired_hits[0]
        raise SignatureError(
            f"{where}: delegated signing key {kid} expired at {expired_at}"
            " (no signature matches a trusted active key)",
            code="expired_key",
        )
    raise SignatureError(
        f"{where}: no signature matches a trusted active key"
        f" (checked {len(seen_kids)} signature(s) from {seen_kids};"
        f" trusted active: {sorted(trusted)})",
        code="untrusted_signer",
    )


def _verify_keys_with_expired(
    keys_envelope: bytes,
    roots: Sequence[str],
    *,
    now: datetime | None = None,
    min_version: int = 1,
) -> tuple[dict[str, str], dict[str, str]]:
    """Verify `keys.cbor` before decoding payload; return ``(active, expired)``."""
    payload_bytes, sigs = decode_envelope(keys_envelope, where=KEYS_FILE)
    trusted_roots = {key_id(k): k for k in roots}
    _verify_envelope_bytes(
        payload_bytes,
        sigs,
        trusted_roots,
        where=KEYS_FILE,
        expected_namespace=SSHSIG_KEYS_NAMESPACE,
    )
    document = decode_keys_payload(payload_bytes, where=KEYS_FILE)
    doc_version = _parse_version(document, where=KEYS_FILE)
    if min_version > 0:
        if doc_version is None:
            raise SignatureError(
                f"{KEYS_FILE}: unversioned keys document refused"
                f" (minimum required version is {min_version})",
                code="invalid_version",
            )
        if doc_version < min_version:
            raise SignatureError(
                f"{KEYS_FILE}: version rollback refused"
                f" (version {doc_version} < high-water mark {min_version})",
                code="version_rollback",
            )
    entries = document["keys"]
    instant = now or datetime.now(tz=UTC)
    active: dict[str, str] = {}
    expired: dict[str, str] = {}
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise SignatureError(
                f"{KEYS_FILE}: keys[{idx}] must be a CBOR map,"
                f" got {type(entry).__name__} ({entry!r})",
                code="invalid_payload",
            )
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
                f"{KEYS_FILE}: keys[{idx}] must have str key, keyid, expires, and role;"
                f" got key={type(key_str).__name__}, keyid={type(kid).__name__},"
                f" expires={type(expires).__name__}, role={type(role).__name__}",
                code="invalid_payload",
            )
        if key_id(key_str) != kid:
            raise SignatureError(
                f"{KEYS_FILE}: keyid {kid} does not match key",
                code="invalid_public_key",
            )
        exp_dt = _parse_utc(expires, where=f"{KEYS_FILE} {kid}")
        if role == ROLE_POINTER:
            if exp_dt > instant:
                active[kid] = key_str
            else:
                expired[kid] = expires
    return active, expired


def verify_keys_document(
    keys_envelope: bytes,
    root_key: str | Sequence[str],
    *,
    now: datetime | None = None,
    min_version: int = 1,
) -> dict[str, str]:
    """Verify `keys.cbor` against *root_key* (1-of-N) and return active pointer keys.

    Requires a positive integer ``version >= min_version`` (defaulting to ``1``).
    """
    roots = parse_root_keys(root_key)
    active, _expired = _verify_keys_with_expired(
        keys_envelope, roots, now=now, min_version=min_version
    )
    return active


def verify_pointer(
    pointer_envelope: bytes,
    root_key: str | Sequence[str],
    *,
    keys_doc: bytes | None = None,
    now: datetime | None = None,
    min_version: int = 1,
    min_keys_version: int = 1,
) -> str:
    """Verify *pointer_envelope* against *root_key* and optional *keys_doc* bytes.

    Verifies cryptographic signatures over raw ``payload_bytes`` before
    decoding the inner CBOR map. Requires positive monotonic ``version``
    (>= *min_version* / *min_keys_version*, defaulting to ``1``) and a valid
    future 20-byte ASCII ``YYYY-MM-DDTHH:MM:SSZ`` ``expires`` timestamp.
    Returns the verified signing ``keyid``.
    """
    instant = now or datetime.now(tz=UTC)
    roots = parse_root_keys(root_key)
    trusted: dict[str, str] = {key_id(k): k for k in roots}
    expired_delegated: dict[str, str] = {}
    if keys_doc is not None:
        active, expired_delegated = _verify_keys_with_expired(
            keys_doc, roots, now=instant, min_version=min_keys_version
        )
        trusted.update(active)
    payload_bytes, sigs = decode_envelope(pointer_envelope, where=POINTER_FILE)
    verified_kid = _verify_envelope_bytes(
        payload_bytes,
        sigs,
        trusted,
        where=POINTER_FILE,
        expected_namespace=SSHSIG_POINTER_NAMESPACE,
        expired_keys=expired_delegated,
    )
    pointer = decode_pointer_payload(payload_bytes, where=POINTER_FILE)
    ptr_version = _parse_version(pointer, where=POINTER_FILE)
    if min_version > 0:
        if ptr_version is None:
            raise SignatureError(
                f"{POINTER_FILE}: unversioned pointer refused"
                f" (minimum required version is {min_version})",
                code="invalid_version",
            )
        if ptr_version < min_version:
            raise SignatureError(
                f"{POINTER_FILE}: version rollback refused"
                f" (version {ptr_version} < high-water mark {min_version})",
                code="version_rollback",
            )
    if "expires" not in pointer:
        raise SignatureError(
            f"{POINTER_FILE}: missing required expires timestamp",
            code="invalid_timestamp",
        )
    raw_expires = pointer["expires"]
    exp_dt = _parse_utc(raw_expires, where=POINTER_FILE)
    if exp_dt <= instant:
        raise SignatureError(
            f"{POINTER_FILE}: pointer expired at {raw_expires}",
            code="expired_pointer",
        )
    return verified_kid
