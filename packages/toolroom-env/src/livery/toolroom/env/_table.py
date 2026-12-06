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
[livery.toolroom.env.read_table][] validates against it directly so
standalone `toolroom.toml` gets the same unknown-key and wrong-type
refusals.

Reach for [livery.toolroom.env.read_table][] to read a directory's
table, [livery.toolroom.env.parse_hosts][] for its supported hosts,
and [livery.toolroom.env.SCHEMA_FRAGMENT][] for its schema.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

from livery.toolroom.env._record import HOSTS
from livery.toolroom.env._requirement import Scope, SpecError

TABLE = "toolroom"
"""The table every contract keeps the tool configuration under."""

CONFIG_FILES = ("workshop.toml", "toolroom.toml")
"""The files a directory's table is read from; at most one may exist."""

SCHEMA_FRAGMENT = Path(__file__).with_name("contract.toml")
"""The table's schema: its keys in the root, package and extension contracts."""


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
    if "table" in types:
        if not isinstance(value, dict):
            raise TableError(f"{where} is {type(value).__name__}; it must be a table")
        wildcard = spec.get("*")
        if isinstance(wildcard, dict):
            for child_key, child_value in value.items():
                _validate_value(child_value, wildcard, where=f"{where}.{child_key}")
        return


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
    [livery.toolroom.env.HOSTS][] when *every* is empty).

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
