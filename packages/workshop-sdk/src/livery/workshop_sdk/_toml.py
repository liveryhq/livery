"""Read one TOML section of a workspace file through the bound host."""

from __future__ import annotations

from typing import Any

from livery.workshop_sdk._errors import SdkError
from livery.workshop_sdk._host import _require_context, read_text
from livery.workshop_sdk._path import normalize_relpath
from livery.workshop_sdk._toml_files import extract_dotted_toml, parse_toml_text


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
    found, value = extract_dotted_toml(parsed, section)
    return value if found else default
