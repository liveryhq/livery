"""The installed entry points, every group, scanned once per process.

Reading entry points re-reads every installed distribution's
``entry_points.txt`` on each call, whatever the group asked for, so a
process that asks for several groups pays for several scans. This
module scans once, on first use, and answers every group from that
scan: footman's plugin loader, its built-in rungs and ``--plugins``,
and anything built on footman, the workshop's extensions among them.

``importlib.metadata`` is imported on first use alone: the completion
hot path never asks, and never pays for it.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from importlib.metadata import EntryPoint

_SCAN: tuple[EntryPoint, ...] | None = None
_FROM_SCAN: tuple[EntryPoint, ...] | None = None
_SCAN_SYS_PATH: list[str] | None = None
_INDEXED_SCAN: tuple[EntryPoint, ...] | None = None
_BY_GROUP: dict[str, tuple[EntryPoint, ...]] = {}
_OFFERED_BY: dict[tuple[str, str, str], str] = {}
_STDLIB_DISTRIBUTIONS: object | None = None
_STDLIB_ENTRY_POINTS: object | None = None


def _is_stdlib_attr(
    module: object, attr: str, expected: object | None
) -> tuple[bool, object | None]:
    """Whether *module*.*attr* is still the unpatched standard library function."""
    current = getattr(module, attr, None)
    if expected is not None:
        return (current is expected), expected
    is_real = (
        getattr(current, "__module__", None) == "importlib.metadata"
        and getattr(current, "__qualname__", None) == attr
    )
    return is_real, (current if is_real else None)


def _metadata_patch_state() -> tuple[bool, bool]:
    """Return ``(distributions_patched, entry_points_patched)`` without importing."""
    global _STDLIB_DISTRIBUTIONS, _STDLIB_ENTRY_POINTS
    meta = sys.modules.get("importlib.metadata")
    if meta is None:
        return False, False
    dists_ok, _STDLIB_DISTRIBUTIONS = _is_stdlib_attr(
        meta, "distributions", _STDLIB_DISTRIBUTIONS
    )
    eps_ok, _STDLIB_ENTRY_POINTS = _is_stdlib_attr(
        meta, "entry_points", _STDLIB_ENTRY_POINTS
    )
    return (not dists_ok), (not eps_ok)


def _index_groups(scan: tuple[EntryPoint, ...]) -> dict[str, tuple[EntryPoint, ...]]:
    """Index *scan* by entry-point group once per distinct scan tuple."""
    global _INDEXED_SCAN, _BY_GROUP
    if scan is not _INDEXED_SCAN:
        grouped: dict[str, list[EntryPoint]] = {}
        for entry in scan:
            grouped.setdefault(entry.group, []).append(entry)
        _BY_GROUP = {key: tuple(items) for key, items in grouped.items()}
        _INDEXED_SCAN = scan
    return _BY_GROUP


def installed_entry_points(group: str | None = None) -> tuple[EntryPoint, ...]:
    """The installed entry points of *group*, or of every group when None.

    The first call scans every installed distribution; later calls answer
    from the cached scan indexed by group while ``sys.path`` is unchanged.
    When ``importlib.metadata.distributions`` or
    ``importlib.metadata.entry_points`` is monkeypatched, the cache is
    bypassed so patched metadata is visible immediately. A process that
    installs a distribution and must see it calls
    [livery.footman.rescan_entry_points][] first.
    """
    global _SCAN, _FROM_SCAN, _SCAN_SYS_PATH
    if _SCAN is not None and _SCAN is not _FROM_SCAN:
        scan = _SCAN
    else:
        dists_patched, eps_patched = _metadata_patch_state()
        if eps_patched and not dists_patched:
            import importlib.metadata

            if group is None:
                all_found = importlib.metadata.entry_points()
                return cast("tuple[EntryPoint, ...]", tuple(all_found))
            return tuple(importlib.metadata.entry_points(group=group))
        if dists_patched:
            scan = _scan()
            if group is None:
                return scan
            return tuple(entry for entry in scan if entry.group == group)
        if _SCAN is None or sys.path != _SCAN_SYS_PATH:
            _SCAN = _scan()
            _FROM_SCAN = _SCAN
            _SCAN_SYS_PATH = list(sys.path)
        scan = _SCAN
    if group is None:
        return scan
    return _index_groups(scan).get(group, ())


def _scan() -> tuple[EntryPoint, ...]:
    """Every installed distribution's entry points, the first of each name on the path.

    Walked through the distributions rather than ``entry_points()``,
    whose no-argument form on Python 3.11 returns groups by name: the
    same entry points on every supported Python. A distribution
    installed twice is read once, the copy earlier on the path, as the
    standard library reads it.
    """
    global _STDLIB_DISTRIBUTIONS, _STDLIB_ENTRY_POINTS
    import importlib.metadata
    import re

    _, _STDLIB_DISTRIBUTIONS = _is_stdlib_attr(
        importlib.metadata, "distributions", _STDLIB_DISTRIBUTIONS
    )
    _, _STDLIB_ENTRY_POINTS = _is_stdlib_attr(
        importlib.metadata, "entry_points", _STDLIB_ENTRY_POINTS
    )

    seen: set[str] = set()
    found: list[EntryPoint] = []
    _OFFERED_BY.clear()
    for dist in importlib.metadata.distributions():
        given = dist.metadata["Name"] or ""
        name = re.sub(r"[-_.]+", "-", given).lower()
        if name in seen:
            continue
        seen.add(name)
        for entry in dist.entry_points:
            found.append(entry)
            _OFFERED_BY.setdefault((entry.group, entry.name, entry.value), given)
    return tuple(found)


def distribution_of(entry: EntryPoint) -> str:
    """The name of the distribution that offers *entry*; empty when none is known.

    The scan reads each name when it reads the entry points. An entry
    point reads its distribution's metadata later, from the directory
    the scan found it in. A sync in another process that re-installs
    an editable distribution at a new version moves that directory,
    and the later read then finds no name. An entry point the scan did
    not make answers from its own distribution.
    """
    found = _OFFERED_BY.get((entry.group, entry.name, entry.value))
    if found is not None:
        return found
    dist = getattr(entry, "dist", None)
    return (getattr(dist, "name", "") or "") if dist is not None else ""


def clear_entry_points_cache() -> None:
    """Clear every cached entry-point scan and group index in this process."""
    global _SCAN, _FROM_SCAN, _SCAN_SYS_PATH, _INDEXED_SCAN, _BY_GROUP
    _SCAN = None
    _FROM_SCAN = None
    _SCAN_SYS_PATH = None
    _INDEXED_SCAN = None
    _BY_GROUP = {}
    _OFFERED_BY.clear()


def rescan_entry_points() -> None:
    """Forget the scan, so the next question reads the installed metadata again."""
    clear_entry_points_cache()
