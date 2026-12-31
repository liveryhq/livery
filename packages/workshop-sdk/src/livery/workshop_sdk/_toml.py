"""In-memory and VFS-backed TOML parsing helpers for ``livery.workshop_sdk``."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from typing import Any

from livery.workshop_sdk._errors import SdkError
from livery.workshop_sdk._host import _require_context, read_text
from livery.workshop_sdk._path import normalize_relpath

TOMLDecodeError = tomllib.TOMLDecodeError
"""Exception raised when TOML text cannot be decoded."""


def _extract_section(data: Mapping[str, Any], section: str) -> tuple[bool, Any]:
    cur: Any = data
    rem = section
    while rem:
        if not isinstance(cur, Mapping):
            return False, None
        if rem in cur:
            return True, cur[rem]
        parts = rem.split(".")
        matched_head = ""
        matched_tail = ""
        for end in range(len(parts) - 1, 0, -1):
            candidate = ".".join(parts[:end])
            if candidate in cur:
                matched_head = candidate
                matched_tail = ".".join(parts[end:])
                break
        if not matched_head:
            return False, None
        cur = cur[matched_head]
        rem = matched_tail
    return True, cur


def parse_toml_text(text: str) -> dict[str, Any]:
    """Parse UTF-8 TOML *text* in memory without touching the filesystem.

    Args:
        text: TOML document text.

    Returns:
        Parsed top-level TOML dictionary.

    Raises:
        SdkError: With ``code="invalid_payload"`` when *text* is not a ``str``.
        TOMLDecodeError: When *text* is not valid TOML syntax.
    """
    if not isinstance(text, str):
        raise SdkError(
            f"parse_toml_text requires a string, got {type(text).__name__}",
            code="invalid_payload",
        )
    return tomllib.loads(text)


def read_toml_section(
    relpath: str,
    section: str = "",
    *,
    default: Any = None,
) -> Any:
    """Read and parse a TOML file or dotted *section* via the bound VFS.

    Reads *relpath* exclusively through [livery.workshop_sdk.read_text][] so
    sparse checkouts and host ``Footprint`` recording remain transparent.

    Args:
        relpath: Workspace-relative TOML file path.
        section: Optional dotted key path (for example ``"build-system"`` or
            ``"tool.uv.sources"``); empty returns the full parsed table.
        default: Fallback value returned when *relpath* or *section* is absent.

    Returns:
        Parsed TOML value at *section*, or *default* when absent.

    Raises:
        SdkError: Propagated from ``read_text`` or when *section* is not a
            ``str``.
        TOMLDecodeError: When the file exists and contains invalid TOML.
    """
    if not isinstance(section, str):
        raise SdkError(
            f"read_toml_section section must be a string, got {type(section).__name__}",
            code="invalid_payload",
        )
    host = _require_context().host
    section_reader = getattr(host, "read_toml_section", None)
    if callable(section_reader):
        norm = normalize_relpath(relpath)
        if norm == ".":
            raise SdkError(
                "read_file requires a file path, not workspace root '.'",
                code="invalid_path",
            )
        return section_reader(norm, section, default=default)
    text = read_text(relpath)
    if text is None:
        return default
    parsed = parse_toml_text(text)
    if not section:
        return parsed
    found, value = _extract_section(parsed, section)
    return value if found else default
