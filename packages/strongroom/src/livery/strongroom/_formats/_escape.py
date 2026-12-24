"""Entry name validation and reversible `%XX` platform escaping."""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from typing import Final, Literal

from livery.strongroom._canonical import FormatError

Profile = Literal["portable", "permissive"]
NAME_BUDGET: Final = 255

_PORTABLE_FORBIDDEN: Final[frozenset[str]] = frozenset('\\:*?"<>|')
_RESERVED_BASES: Final[frozenset[str]] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
        "COM\u00b9",
        "COM\u00b2",
        "COM\u00b3",
        "LPT\u00b9",
        "LPT\u00b2",
        "LPT\u00b3",
    }
)
_HEX_UPPER: Final = frozenset("0123456789ABCDEF")


def _is_windows_reserved(name: str) -> bool:
    stem = name.split(".", 1)[0]
    return stem.upper() in _RESERVED_BASES


def _pct_encode_byte(byte: int) -> str:
    return f"%{byte:02X}"


def _pct_encode_char(ch: str) -> str:
    return "".join(_pct_encode_byte(b) for b in ch.encode("utf-8"))


def validate_name(name: str, *, profile: Profile = "portable") -> str:
    """Validate a single directory entry name under *profile*."""
    if not name:
        raise FormatError("entry name is empty")
    if name in (".", ".."):
        raise FormatError(f"entry name {name!r} is a relative directory marker")
    if "/" in name or "\x00" in name:
        raise FormatError(f"entry name {name!r} contains '/' or NUL")
    if unicodedata.normalize("NFC", name) != name:
        raise FormatError(f"entry name {name!r} is not in Unicode NFC")
    if len(name.encode("utf-8")) > NAME_BUDGET:
        raise FormatError(
            f"entry name {name!r} is longer than {NAME_BUDGET} UTF-8 bytes"
        )
    if profile == "portable":
        for ch in name:
            code = ord(ch)
            if code < 0x20 or code == 0x7F or ch in _PORTABLE_FORBIDDEN:
                raise FormatError(
                    f"entry name {name!r} contains forbidden portable character {ch!r}"
                )
        if name[-1] in (" ", "."):
            raise FormatError(f"entry name {name!r} ends in a space or dot")
        if _is_windows_reserved(name):
            raise FormatError(f"entry name {name!r} is a Windows-reserved device name")
    elif profile != "permissive":
        raise FormatError(f"unknown profile {profile!r}")
    return name


def escape_name(name: str, *, case_collision: bool = False) -> str:
    """Escape *name* into a reversible Windows/POSIX-safe `%XX` form.

    Under `case_collision=True`, every uppercase ASCII letter or character
    whose lowercase differs is encoded as `%XX` so case-insensitive
    filesystems preserve sibling uniqueness.
    """
    validate_name(name, profile="permissive")
    chars = list(name)
    encoded: list[str] = []
    reserved = _is_windows_reserved(name)
    last_index = len(chars) - 1
    for idx, ch in enumerate(chars):
        code = ord(ch)
        must_escape = (
            ch == "%"
            or code < 0x20
            or code == 0x7F
            or ch in _PORTABLE_FORBIDDEN
            or (idx == last_index and ch in (" ", "."))
            or (reserved and idx == 0)
            or (case_collision and ch.lower() != ch)
        )
        if must_escape:
            encoded.append(_pct_encode_char(ch))
        else:
            encoded.append(ch)
    return "".join(encoded)


def unescape_name(escaped: str) -> str:
    """Reverse uppercase `%XX` escaping back into a validated NFC entry name."""
    if not escaped:
        raise FormatError("escaped name is empty")
    out = bytearray()
    idx = 0
    length = len(escaped)
    while idx < length:
        ch = escaped[idx]
        if ch == "%":
            if idx + 2 >= length:
                raise FormatError(f"truncated percent-escape in {escaped!r}")
            hi = escaped[idx + 1]
            lo = escaped[idx + 2]
            if hi not in _HEX_UPPER or lo not in _HEX_UPPER:
                raise FormatError(f"non-uppercase hex escape in {escaped!r}")
            byte = int(hi + lo, 16)
            if byte == 0 or byte == 0x2F:
                raise FormatError(f"forbidden escaped byte %{hi}{lo} in {escaped!r}")
            out.append(byte)
            idx += 3
        else:
            out.extend(ch.encode("utf-8"))
            idx += 1
    try:
        decoded = out.decode("utf-8")
    except UnicodeDecodeError as error:
        raise FormatError(
            f"escaped name {escaped!r} is not valid UTF-8: {error}"
        ) from None
    return validate_name(decoded, profile="permissive")


def escape_siblings(names: Sequence[str]) -> dict[str, str]:
    """Map each sibling entry name to its deterministic escaped filesystem name."""
    counts: dict[str, int] = {}
    for name in names:
        validate_name(name, profile="permissive")
        folded = name.casefold()
        counts[folded] = counts.get(folded, 0) + 1
    return {
        name: escape_name(name, case_collision=counts[name.casefold()] > 1)
        for name in names
    }
