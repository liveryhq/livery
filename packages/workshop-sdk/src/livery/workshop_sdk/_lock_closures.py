"""The resolved dependency closure of each workspace member in a ``uv.lock``."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, TypeAlias, cast

from livery.workshop_sdk._footprint import clean_relpath
from livery.workshop_sdk._toml_files import TOMLDecodeError, parse_toml_text


def parse_lock(text: str) -> dict[str, Any] | None:
    """The parsed lock, or None when there is none or it does not parse."""
    if not text:
        return None
    try:
        return parse_toml_text(text)
    except TOMLDecodeError:
        return None


LockEntry: TypeAlias = tuple[str, str, str]
"""One locked distribution: its name, its version, and its source as JSON."""


def distribution_key(name: str) -> str:
    """Normalize a distribution name to lowercase-hyphen form."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _node(entry: Mapping[str, Any]) -> LockEntry:
    """Locked entry identity: name, version, and canonical source JSON."""
    source = json.dumps(entry.get("source") or {}, sort_keys=True)
    return (str(entry.get("name", "")), str(entry.get("version", "")), source)


def _edges(entry: Mapping[str, Any]) -> list[str]:
    """Direct dependency distribution names across runtime, optional, and dev groups."""
    named = list(cast("list[dict[str, Any]]", entry.get("dependencies") or []))
    for section in ("optional-dependencies", "dev-dependencies"):
        groups = cast("dict[str, list[dict[str, Any]]]", entry.get(section) or {})
        for entries in groups.values():
            named.extend(entries)
    return [str(item.get("name", "")) for item in named]


def _traverse_closure(
    starts: Iterable[Mapping[str, Any]],
    by_name: Mapping[str, list[dict[str, Any]]],
) -> frozenset[LockEntry]:
    """Transitive closure of locked entries reachable from *starts*."""
    stack = list(starts)
    seen = {_node(entry) for entry in stack}
    while stack:
        for name in _edges(stack.pop()):
            for entry in by_name.get(distribution_key(name), []):
                key = _node(entry)
                if key not in seen:
                    seen.add(key)
                    stack.append(entry)
    return frozenset(seen)


def _entries_by_name(lock: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Every locked entry under its distribution's key."""
    by_name: dict[str, list[dict[str, Any]]] = {}
    for entry in cast("list[dict[str, Any]]", lock.get("package") or []):
        key = distribution_key(str(entry.get("name", "")))
        by_name.setdefault(key, []).append(entry)
    return by_name


def locked_closures(
    lock: dict[str, Any],
) -> tuple[dict[str, frozenset[LockEntry]], frozenset[LockEntry]]:
    """Each workspace member's resolved closure, by package path, and the root's."""
    entries = cast("list[dict[str, Any]]", lock.get("package") or [])
    by_name = _entries_by_name(lock)

    members: dict[str, frozenset[LockEntry]] = {}
    root: frozenset[LockEntry] = frozenset()
    for entry in entries:
        source = cast("dict[str, Any]", entry.get("source") or {})
        if "editable" in source:
            path = clean_relpath(str(source["editable"]))
            members[path] = _traverse_closure((entry,), by_name)
        elif "virtual" in source:
            root = _traverse_closure((entry,), by_name)
    return members, root


@dataclass(frozen=True)
class LockClosures:
    """Parsed ``uv.lock`` resolution settings and per-member/dist closures."""

    settings: Mapping[str, Any]
    members: Mapping[str, frozenset[LockEntry]]
    root: frozenset[LockEntry]
    _by_name: Mapping[str, list[dict[str, Any]]]

    def dist_closure(self, dist_name: str) -> frozenset[LockEntry] | None:
        """Resolved lock closure starting at distribution *dist_name*, or ``None``."""
        if not dist_name:
            return None
        starts = self._by_name.get(distribution_key(dist_name))
        if not starts:
            return None
        return _traverse_closure(starts, self._by_name)


def parse_lock_closures(text: str) -> LockClosures | None:
    """Parse ``uv.lock`` text into resolution settings and per-member closures."""
    lock = parse_lock(text)
    if lock is None:
        return None
    settings = {
        key: lock[key] for key in sorted(lock) if key not in ("package", "manifest")
    }
    members, root = locked_closures(lock)
    return LockClosures(
        settings=settings,
        members=members,
        root=root,
        _by_name=_entries_by_name(lock),
    )
