"""Shared structural field validators for strongroom CBOR codecs."""

from __future__ import annotations

from livery.strongroom import cbor
from livery.strongroom._errors import FormatError
from livery.strongroom._formats._blake3 import DIGEST_SIZE


def check_digest(value: object, where: str) -> bytes:
    """Validate that *value* is a raw `DIGEST_SIZE`-byte digest."""
    if type(value) is not bytes or len(value) != DIGEST_SIZE:
        got = f"{len(value)} bytes" if type(value) is bytes else type(value).__name__
        raise FormatError(
            f"{where} must be a {DIGEST_SIZE}-byte digest (got {got})",
            code="invalid_digest",
        )
    return value


def check_uint(value: object, where: str) -> int:
    """Validate that *value* is an exact non-negative integer."""
    if type(value) is not int or value < 0:
        raise FormatError(
            f"{where} must be a non-negative integer (got {value!r})",
            code="invalid_format",
        )
    return value


def check_pos_int(value: object, where: str) -> int:
    """Validate that *value* is an exact integer >= 1."""
    if type(value) is not int or value < 1:
        raise FormatError(
            f"{where} must be a positive integer (got {value!r})",
            code="invalid_format",
        )
    return value


def check_str(value: object, where: str, *, allow_empty: bool = False) -> str:
    """Validate that *value* is an exact `str`, non-empty unless *allow_empty*."""
    if type(value) is not str:
        raise FormatError(
            f"{where} must be a string (got {type(value).__name__})",
            code="invalid_format",
        )
    if not allow_empty and not value:
        raise FormatError(f"{where} is empty", code="invalid_format")
    return value


def decode_map(
    data: bytes,
    required: set[str],
    where: str,
    *,
    allowed: set[str] | None = None,
) -> dict[str, cbor.Value]:
    """Decode deterministic CBOR bytes into a map with validated keys."""
    try:
        raw = cbor.decode(data)
    except cbor.CodecError as error:
        raise FormatError(
            f"{where} CBOR is invalid: {error}", code="invalid_cbor"
        ) from None
    if type(raw) is not dict:
        raise FormatError(
            f"{where} must be a CBOR map (got {type(raw).__name__})",
            code="invalid_format",
        )
    permitted = required if allowed is None else allowed
    keys = set(raw)
    if not required.issubset(keys) or not keys.issubset(permitted):
        missing = sorted(required - keys)
        extra = sorted(keys - permitted)
        raise FormatError(
            f"{where} has invalid keys (missing={missing}, extra={extra})",
            code="invalid_key",
        )
    return raw
