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

import os
import re
import sys
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Iterator
    from importlib.metadata import Distribution, EntryPoint

    _PathStamp = tuple[int, int, int] | None
    _PathStamps = tuple[_PathStamp, ...]
    _Offer = tuple[str, tuple[EntryPoint, ...]]
    _ScanRecord = tuple[
        _PathStamps,
        tuple[EntryPoint, ...],
        dict[tuple[str, str, str], str],
        dict[str, tuple[EntryPoint, ...]],
    ]

_SCAN: tuple[EntryPoint, ...] | None = None
_FROM_SCAN: tuple[EntryPoint, ...] | None = None
_SCAN_SYS_PATH: list[str] | None = None
_INDEXED_SCAN: tuple[EntryPoint, ...] | None = None
_BY_GROUP: dict[str, tuple[EntryPoint, ...]] = {}
_OFFERED_BY: dict[tuple[str, str, str], str] = {}
_SCANS_BY_PATH: dict[tuple[str, ...], _ScanRecord] = {}
_MAX_PATH_SCANS = 32

#: What each directory on the path offers, with the stamp it was read at:
#: every distribution's name and entry points. A task run puts its project's
#: directory on the path, and the installed distributions stay as they were.
#: A directory that offers none is left out, since reading it again is cheap.
_OFFERED_IN: dict[str, tuple[_PathStamp, tuple[_Offer, ...]]] = {}

#: The header that names a distribution, which its metadata has once.
_NAME_HEADER = re.compile(r"^Name:[ \t]*(\S.*?)[ \t]*$", re.IGNORECASE | re.MULTILINE)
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


def _build_group_index(
    scan: tuple[EntryPoint, ...],
) -> dict[str, tuple[EntryPoint, ...]]:
    """Group *scan* by entry-point group name."""
    grouped: dict[str, list[EntryPoint]] = {}
    for entry in scan:
        grouped.setdefault(entry.group, []).append(entry)
    return {key: tuple(items) for key, items in grouped.items()}


def _index_groups(scan: tuple[EntryPoint, ...]) -> dict[str, tuple[EntryPoint, ...]]:
    """Index *scan* by entry-point group once per distinct scan tuple."""
    global _INDEXED_SCAN, _BY_GROUP
    if scan is not _INDEXED_SCAN:
        _BY_GROUP = _build_group_index(scan)
        _INDEXED_SCAN = scan
    return _BY_GROUP


def _sys_path_stamps(path_key: tuple[str, ...]) -> _PathStamps:
    """Stat stamps for every entry in *path_key* so added dists invalidate cache."""
    return tuple(_path_stamp(entry) for entry in path_key)


def _path_stamp(entry: str) -> _PathStamp:
    """The stat stamp of one path *entry*; None when nothing is there."""
    try:
        found = os.stat(entry or os.curdir)
    except OSError:
        return None
    return found.st_dev, found.st_ino, found.st_mtime_ns


def installed_entry_points(group: str | None = None) -> tuple[EntryPoint, ...]:
    """The installed entry points of *group*, or of every group when None.

    Scans are cached per ``tuple(sys.path)`` and validated against each
    path entry's directory stat so temporary ``sys.path`` edits (such as
    loading a workspace ``tasks.py``) and restoring ``sys.path`` reuse prior
    scans without re-walking ``site-packages``, while new distributions
    installed into an existing directory invalidate automatically. A path
    this process has not seen reads only the directories it has not read. When
    ``importlib.metadata.distributions`` or ``importlib.metadata.entry_points``
    is monkeypatched, the cache is bypassed so patched metadata is visible
    immediately. A process that installs a distribution and must see it calls
    [livery.footman.rescan_entry_points][] first.
    """
    global _SCAN, _FROM_SCAN, _SCAN_SYS_PATH, _INDEXED_SCAN, _BY_GROUP
    if _SCAN is not None and _SCAN is not _FROM_SCAN:
        scan = _SCAN
        if group is None:
            return scan
        return _index_groups(scan).get(group, ())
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
    if _SCAN is None and _FROM_SCAN is not None:
        clear_entry_points_cache()
    if _SCAN is not None and sys.path == _SCAN_SYS_PATH:
        if group is None:
            return _SCAN
        return _BY_GROUP.get(group, ())
    path_key = tuple(sys.path)
    stamps = _sys_path_stamps(path_key)
    cached = _SCANS_BY_PATH.get(path_key)
    if cached is not None and cached[0] == stamps:
        _stamps, scan, offered, by_group = cached
        _SCAN = scan
        _FROM_SCAN = scan
        _SCAN_SYS_PATH = list(path_key)
        _INDEXED_SCAN = scan
        _BY_GROUP = by_group
        _OFFERED_BY.clear()
        _OFFERED_BY.update(offered)
    else:
        scan = _scan()
        offered = dict(_OFFERED_BY)
        by_group = _build_group_index(scan)
        if len(_SCANS_BY_PATH) >= _MAX_PATH_SCANS and path_key not in _SCANS_BY_PATH:
            _SCANS_BY_PATH.pop(next(iter(_SCANS_BY_PATH)))
        _SCANS_BY_PATH[path_key] = (stamps, scan, offered, by_group)
        _SCAN = scan
        _FROM_SCAN = scan
        _SCAN_SYS_PATH = list(path_key)
        _INDEXED_SCAN = scan
        _BY_GROUP = by_group
    if group is None:
        return scan
    return by_group.get(group, ())


def _scan() -> tuple[EntryPoint, ...]:
    """Every installed distribution's entry points, the first of each name on the path.

    Walked through the distributions rather than ``entry_points()``,
    whose no-argument form on Python 3.11 returns groups by name: the
    same entry points on every supported Python. A distribution
    installed twice is read once, the copy earlier on the path, as the
    standard library reads it. A directory an earlier scan read, and that has
    not changed, answers from that scan.
    """
    global _STDLIB_DISTRIBUTIONS, _STDLIB_ENTRY_POINTS
    import importlib.metadata

    _, _STDLIB_DISTRIBUTIONS = _is_stdlib_attr(
        importlib.metadata, "distributions", _STDLIB_DISTRIBUTIONS
    )
    _, _STDLIB_ENTRY_POINTS = _is_stdlib_attr(
        importlib.metadata, "entry_points", _STDLIB_ENTRY_POINTS
    )

    seen: set[str] = set()
    found: list[EntryPoint] = []
    _OFFERED_BY.clear()
    for given, entries in _offers():
        name = re.sub(r"[-_.]+", "-", given).lower()
        if name in seen:
            continue
        seen.add(name)
        for entry in entries:
            found.append(entry)
            _OFFERED_BY.setdefault((entry.group, entry.name, entry.value), given)
    return tuple(found)


def _offers() -> Iterator[_Offer]:
    """Each installed distribution's name and entry points, in path order.

    The path is read one directory at a time, so a directory that has not
    changed is read once per process. That holds while the path alone says
    what is installed: with another finder of distributions in place, or with
    ``distributions`` patched, everything is asked each time.
    """
    import importlib.metadata
    from importlib.machinery import PathFinder

    finders = [
        finder
        for finder in sys.meta_path
        if getattr(finder, "find_distributions", None) is not None
    ]
    if _metadata_patch_state()[0] or finders != [PathFinder]:
        for dist in importlib.metadata.distributions():
            yield dist.metadata["Name"] or "", tuple(dist.entry_points)
        return
    for entry in dict.fromkeys(sys.path):
        stamp = _path_stamp(entry)
        held = _OFFERED_IN.get(entry)
        if held is not None and held[0] == stamp:
            yield from held[1]
            continue
        _OFFERED_IN.pop(entry, None)
        if stamp is None:
            continue
        offers = tuple(
            (_name_of(dist), tuple(dist.entry_points))
            for dist in importlib.metadata.distributions(path=[entry])
        )
        if offers:
            _OFFERED_IN[entry] = (stamp, offers)
        yield from offers


def _name_of(dist: Distribution) -> str:
    """The name *dist*'s metadata gives it; empty when it gives none.

    Read from the header's own line: ``dist.metadata`` parses the whole file,
    the long description included, as an e-mail message, and a scan asks it of
    every installed distribution.
    """
    text = dist.read_text("METADATA") or ""
    named = _NAME_HEADER.search(text.partition("\n\n")[0])
    return named[1] if named else dist.metadata["Name"] or ""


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


def forget_scans() -> None:
    """Forget every scan, and keep what each unchanged directory offers.

    What a test session calls between two tests: a scan one test faked, or
    made on a path of its own, never answers for the next, and the installed
    distributions are still read once per process. A directory that changed
    is read again, since each is held with its stamp.
    """
    global _SCAN, _FROM_SCAN, _SCAN_SYS_PATH, _INDEXED_SCAN, _BY_GROUP
    _SCAN = None
    _FROM_SCAN = None
    _SCAN_SYS_PATH = None
    _INDEXED_SCAN = None
    _BY_GROUP = {}
    _OFFERED_BY.clear()
    _SCANS_BY_PATH.clear()


def clear_entry_points_cache() -> None:
    """Forget every scan, and what each directory on the path offers."""
    forget_scans()
    _OFFERED_IN.clear()


def rescan_entry_points() -> None:
    """Forget the scan, so the next question reads the installed metadata again."""
    clear_entry_points_cache()
