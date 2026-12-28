"""The `[toolroom]` table a directory configures its tools in, and its schema.

Every key of the table is toolroom's: the catalogue, local records and
overrides, the supported hosts, the requirements, the host allowances,
the modes and the mirrors. A workspace the workshop manages keeps the
table in its `workshop.toml`; a directory without one keeps it in
`toolroom.toml`, under the same name, so the store reads one shape
whoever else reads the directory.

The table's schema ships beside this module as the keys it declares
in each contract, in the grammar a workshop extension declares its own
keys in; the workshop composes it into every workspace's schema, and
[livery.toolroom.read_table][] validates against it directly so
standalone `toolroom.toml` gets the same unknown-key and wrong-type
refusals.

Reach for [livery.toolroom.read_table][] to read a directory's
table, [livery.toolroom.parse_hosts][] for its supported hosts,
and [livery.toolroom.SCHEMA_FRAGMENT][] for its schema.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

from livery.toolroom._record import HOSTS
from livery.toolroom._requirement import Scope, SpecError

TABLE = "toolroom"
"""The table every contract keeps the tool configuration under."""

CONFIG_FILES = ("workshop.toml", "toolroom.toml")
"""The files a directory's table is read from; at most one may exist."""

SCHEMA_FRAGMENT = Path(__file__).with_name("contract.toml")
"""The table's schema: its keys in the root, package and extension contracts."""

KNOWN_STUB_TARGETS: tuple[str, ...] = ("python",)
"""Supported stub renderer targets configurable under `[toolroom.stubs]`."""


class TableError(ValueError):
    """A configuration file the table cannot be read from; the message names it."""


@lru_cache(maxsize=1)
def _root_schema() -> dict[str, dict[str, Any]]:
    """The root `[toolroom]` table schema loaded from `contract.toml`."""
    raw = tomllib.loads(SCHEMA_FRAGMENT.read_text(encoding="utf-8"))
    section = raw["contract"]["root"][TABLE]
    return {
        key: value
        for key, value in section.items()
        if isinstance(value, dict) and "types" in value
    }


def _validate_value(value: object, spec: dict[str, Any], *, where: str) -> None:
    """Validate *value* against one schema entry from `contract.toml`."""
    types = cast("list[str]", spec.get("types", ()))
    if "str" in types:
        if not isinstance(value, str):
            raise TableError(f"{where} is {type(value).__name__}; it must be a string")
        allowed = spec.get("values")
        if isinstance(allowed, list) and value not in allowed:
            raise TableError(
                f"{where} is {value!r}; expected one of {', '.join(allowed)}"
            )
        return
    if "strs" in types:
        if not isinstance(value, list) or not all(
            isinstance(item, str) for item in value
        ):
            raise TableError(f"{where} must be a list of strings")
        return
    if not isinstance(value, dict):
        raise TableError(f"{where} is {type(value).__name__}; it must be a table")
    wildcard = spec.get("*")
    if isinstance(wildcard, dict):  # pragma: no branch - contract tables declare "*"
        for child_key, child_value in value.items():
            _validate_value(child_value, wildcard, where=f"{where}.{child_key}")


def validate_table(
    table: Mapping[str, object], *, where: str = f"[{TABLE}]"
) -> dict[str, object]:
    """Validate *table* against the root `[toolroom]` schema.

    Raises:
        TableError: for an unknown key or a value whose type or allowed
            choices violate `contract.toml`, naming *where* and the key.
    """
    schema = _root_schema()
    known = ", ".join(sorted(schema))
    for key, value in table.items():
        spec = schema.get(key)
        if spec is None:
            raise TableError(f"{where}: unknown key {key!r}; valid keys are {known}")
        _validate_value(value, spec, where=f"{where} {key}")
    if "stubs" in table:
        parse_stub_targets(table, where=f"{where} stubs")
    return dict(table)


def read_table(directory: Path, *, path: Path | None = None) -> dict[str, object]:
    """The validated `[toolroom]` table of *directory*; empty when it declares none.

    When *path* is omitted, reads from `workshop.toml` or `toolroom.toml`
    in *directory*; when both files exist in *directory*, refuses naming
    both so two configurations cannot silently shadow each other. When
    *path* is given explicitly (for example via ``--config``), reads that
    file directly.

    Raises:
        TableError: when both config files exist, *path* does not exist,
            the file is not TOML, `toolroom` is not a table, or any key
            or value violates the `[toolroom]` schema.
    """
    if path is not None:
        target = path
        if not target.is_file():
            raise TableError(f"{target}: configuration file not found")
    else:
        present = [
            directory / name for name in CONFIG_FILES if (directory / name).is_file()
        ]
        if len(present) > 1:
            names = " and ".join(found.name for found in present)
            raise TableError(f"{directory}: both {names} exist; keep [{TABLE}] in one")
        if not present:
            return {}
        target = present[0]
    try:
        data = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise TableError(f"{target}: not TOML: {error}") from error
    table: object = data.get(TABLE, {})
    if not isinstance(table, dict):
        raise TableError(
            f"{target}: [{TABLE}] is {type(table).__name__}; it must be a table"
        )
    return validate_table(
        cast("dict[str, object]", table), where=f"{target}: [{TABLE}]"
    )


def parse_hosts(
    table: Mapping[str, object],
    *,
    where: str = f"[{TABLE}] hosts",
    every: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """The hosts *table* supports and locks for, in host-key order.

    Reads ``hosts`` in requirement scope tokens: a platform (`macos`), a
    host key (`linux-arm`), and either with ``!`` to remove it, a list of
    removals alone starting from every host. Absent, returns *every* (or
    [livery.toolroom.HOSTS][] when *every* is empty).

    Raises:
        TableError: for an empty list, a non-string token, an unknown
            host token, or a list that leaves no host.
    """
    universe = every or HOSTS
    declared = table.get("hosts")
    if declared is None:
        return universe
    if not isinstance(declared, list) or not all(
        isinstance(item, str) for item in declared
    ):
        raise TableError(f"{where} must be a list of strings")
    if not declared:
        raise TableError(
            f"{where} is empty; name the hosts, or drop the key for every host"
        )
    try:
        scope = Scope.parse(",".join(declared), where=where, spelled=str(declared))
    except SpecError as error:
        raise TableError(str(error)) from None
    hosts = scope.hosts(universe)
    if not hosts:
        raise TableError(f"{where} {declared} leaves no host; name at least one host")
    return hosts


_DURATION_RE = re.compile(r"^(?P<count>[0-9]+)(?P<unit>[a-z]+)$")
_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_DURATION_UNITS: dict[str, timedelta] = {
    "h": timedelta(hours=1),
    "d": timedelta(days=1),
    "w": timedelta(weeks=1),
}


def parse_exclude_newer(
    value: str,
    *,
    now: datetime | None = None,
    where: str = f"[{TABLE}] exclude-newer",
) -> datetime:
    """Resolve an `exclude-newer` cooldown or timestamp to a UTC cutoff datetime.

    Accepts a positive relative duration (`<N>h`, `<N>d`, `<N>w`, for
    example ``"30d"`` or ``"4w"``), an ISO calendar date
    (``"YYYY-MM-DD"``, interpreted as midnight UTC), or an RFC 3339
    timestamp with an explicit timezone (for example
    ``"2026-11-01T00:00:00Z"``).

    Raises:
        TableError: when *value* is empty, zero, negative, uses an
            unsupported unit, or is not a valid date/timestamp.
    """
    raw = value.strip()
    if not raw:
        raise TableError(
            f"{where}: empty value; use a duration like '30d', '4w', '72h',"
            " a date like '2026-11-01', or an RFC 3339 timestamp"
        )
    lower = raw.lower()
    match = _DURATION_RE.match(lower)
    if match is not None:
        count = int(match.group("count"))
        unit = match.group("unit")
        if unit not in _DURATION_UNITS:
            raise TableError(
                f"{where}: unsupported duration unit {unit!r} in {raw!r};"
                " use 'h' (hours), 'd' (days), or 'w' (weeks)"
            )
        if count <= 0:
            raise TableError(f"{where}: duration {raw!r} must be positive")
        anchor = (now or datetime.now(tz=UTC)).astimezone(UTC)
        return anchor - (_DURATION_UNITS[unit] * count)
    if _DATE_RE.match(raw):
        try:
            parsed_date = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError as error:
            raise TableError(f"{where}: invalid date {raw!r}: {error}") from None
        return parsed_date
    try:
        iso = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        parsed_dt = datetime.fromisoformat(iso)
    except ValueError:
        raise TableError(
            f"{where}: invalid value {raw!r}; use a duration like '30d', '4w',"
            " '72h', a date like '2026-11-01', or an RFC 3339 timestamp"
        ) from None
    if parsed_dt.tzinfo is None:
        raise TableError(
            f"{where}: timestamp {raw!r} must include a timezone (for example"
            " 'Z' or '+00:00')"
        )
    return parsed_dt.astimezone(UTC)


def normalize_stub_relpath(raw: str, *, where: str) -> str:
    """Validate and normalize a `[toolroom.stubs]` directory relative to the root.

    An empty string `""` returns `""` to disable an extension's default for
    that target. Backslashes are normalized to forward slashes and redundant
    `.` or empty segments are collapsed.

    Raises:
        TableError: for whitespace-only strings, absolute paths (POSIX,
            Windows drive, or backslash-rooted), `..` traversal, or paths
            that collapse to the project root (for example `.` or `./`).
    """
    if raw == "":
        return ""
    if not raw.strip():
        raise TableError(f"{where}: stub directory must not be whitespace-only")
    if (
        raw.startswith("/")
        or raw.startswith("\\")
        or (len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":")
    ):
        raise TableError(f"{where}: {raw!r} must be relative to the project root")
    segments = raw.replace("\\", "/").split("/")
    if ".." in segments:
        raise TableError(f"{where}: {raw!r} must not traverse outside the project root")
    parts = [part for part in segments if part and part != "."]
    if not parts:
        raise TableError(
            f"{where}: {raw!r} must name a subdirectory under the project root"
        )
    return "/".join(parts)


def parse_stub_targets(
    table: Mapping[str, object],
    *,
    where: str = f"[{TABLE}.stubs]",
) -> dict[str, str]:
    """Return validated `{target: relpath}` entries from `[toolroom.stubs]`.

    Returns `{}` when `"stubs"` is absent from *table*.

    Raises:
        TableError: when `"stubs"` is not a table, names an unknown target,
            uses a non-string value, or gives an invalid output path.
    """
    if "stubs" not in table:
        return {}
    raw = table["stubs"]
    if not isinstance(raw, Mapping):
        raise TableError(f"{where} is {type(raw).__name__}; it must be a table")
    known = ", ".join(KNOWN_STUB_TARGETS)
    out: dict[str, str] = {}
    for target, value in raw.items():
        if not isinstance(target, str) or target not in KNOWN_STUB_TARGETS:
            raise TableError(
                f"{where}: unknown stub target {target!r};"
                f" supported targets are {known}"
            )
        if not isinstance(value, str):
            raise TableError(
                f"{where}.{target} is {type(value).__name__}; it must be a string"
            )
        out[target] = normalize_stub_relpath(value, where=f"{where}.{target}")
    return out
