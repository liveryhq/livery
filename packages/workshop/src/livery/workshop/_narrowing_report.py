"""Test narrowing diagnostics: blast-radius, undeclared coupling, and diff explanation.

What ``fm ci.narrowing`` prints. Reads per-item read-sets recorded on
``proved/main/<leg>`` ([livery.workshop._proved.FAMILY][]) alongside
item durations ([livery.workshop._shard.DURATIONS][]) and each package's
declared transitive closure ([livery.workshop._graph.dependencies_closure][]).

Three analyses answer why a change selects the test items it does:

1. Summary: leg analyzed, items with recorded read-sets, summed test
   seconds, median and maximum files read per item, and share of reads
   outside declared package closures.
2. Blast-radius index: inverted map from each opened file or listed
   directory to how many test items and test seconds it invalidates, and
   how many packages read it outside their declared dependency closure.
3. Widest tests: individual test items ranked by undeclared reads,
   files read, and duration.

With ``--diff``, evaluates the current branch's changed paths against
the recorded read-sets to show which test items narrowing would select
and the exact triggering files or directories for each.
"""

from __future__ import annotations

import ast
import json
import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from livery import git
from livery.workshop._ci_context import state_store
from livery.workshop._footprint import digest_piece, workspace_piece_digesters
from livery.workshop._graph import dependencies_closure
from livery.workshop._packages import WORKSPACE_TESTS, Package, discover_packages
from livery.workshop._proved import (
    FAMILY,
    GREEN,
    LOCAL,
    MAIN,
    HermeticDescriptor,
    ItemReadSet,
    ReadSetEntry,
    UnitRow,
    _extract_descriptors_from_rows,
    _installed_distributions,
    _item_read_set_matches_cached,
    _lookup_footprint_in_rows,
    _receipt_tool_aliases,
    diff_hermetic_descriptors,
)
from livery.workshop._shard import DURATIONS, LOOKBACK, NEWEST, platform_leg
from livery.workshop._variants import PYTHON

#: Wall-time threshold (seconds) above which a multi-test file on Ubuntu/Linux
#: triggers a split advisory.
UBUNTU_SPLIT_THRESHOLD = 15.0

#: Wall-time threshold (seconds) above which a multi-test file on Windows
#: triggers a split advisory.
WINDOWS_SPLIT_THRESHOLD = 30.0


def split_threshold_seconds(label: str) -> float | None:
    """Wall-time threshold in seconds for split advisories on *label*, or None.

    Applies to Ubuntu/Linux (15 s) and Windows (30 s) runners or leg labels.
    """
    low = label.lower()
    if "windows" in low:
        return WINDOWS_SPLIT_THRESHOLD
    if "ubuntu" in low or "linux" in low:
        return UBUNTU_SPLIT_THRESHOLD
    return None


def count_file_tests(path: Path) -> int:
    """Count ``test_*`` functions and methods defined in *path*; 0 if unreadable."""
    if path.suffix != ".py" or not path.is_file():
        return 0
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return 0
    return sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name.startswith("test_")
    )


@dataclass(frozen=True)
class SplitCandidate:
    """One multi-test file exceeding its platform's split-advisory wall threshold."""

    item: str
    leg: str
    duration: float
    threshold: float
    tests: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "duration": round(self.duration, 2),
            "item": self.item,
            "leg": self.leg,
            "tests": self.tests,
            "threshold": round(self.threshold, 1),
        }


def find_split_candidates(
    durations: Mapping[str, float],
    *,
    leg: str,
    item_tests: Mapping[str, int] | None = None,
    root: Path | None = None,
) -> tuple[SplitCandidate, ...]:
    """Flag multi-test files (``tests > 1``) exceeding *leg*'s wall threshold."""
    threshold = split_threshold_seconds(leg)
    if threshold is None:
        return ()
    counts = item_tests or {}
    flagged: list[SplitCandidate] = []
    for raw_item, seconds in durations.items():
        if seconds <= threshold:
            continue
        item = _normalize(raw_item)
        recorded = counts.get(item, counts.get(raw_item, 0))
        file_tests = count_file_tests(root / item) if root is not None else 0
        tests = max(recorded, file_tests)
        if tests <= 1:
            continue
        flagged.append(
            SplitCandidate(
                item=item,
                leg=leg,
                duration=round(float(seconds), 2),
                threshold=threshold,
                tests=tests,
            )
        )
    flagged.sort(key=lambda entry: (-entry.duration, entry.item, entry.leg))
    return tuple(flagged)


def render_split_advisory(candidates: Sequence[SplitCandidate]) -> list[str]:
    """Render split-advisory lines for slow multi-test files; empty when none."""
    if not candidates:
        return []
    lines = ["  split advisory (multi-test files over threshold):"]
    for entry in candidates:
        lines.append(
            f"    {entry.item}  ({entry.duration:.1f}s > {entry.threshold:.0f}s"
            f" on {entry.leg}, {entry.tests} tests)"
        )
    return lines


@dataclass(frozen=True)
class RecordedItem:
    """One test item's selected green read-set and recorded duration."""

    item: str
    unit: str
    step: str
    owner: str
    duration: float
    read_set: ItemReadSet
    tests: int = 0
    hermetic_fp: bytes = b""
    hermetic_descriptor: HermeticDescriptor | None = None


@dataclass(frozen=True)
class BlastEntry:
    """One file or directory in the inverted blast-radius index."""

    kind: str
    path: str
    items_hit: int
    pct_of_items: float
    total_seconds: float
    undeclared_items_hit: int
    undeclared_seconds: float
    undeclared_packages: tuple[str, ...]

    @property
    def undeclared_packages_hit(self) -> int:
        """Distinct packages reading this path outside their declared closure."""
        return len(self.undeclared_packages)

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "items_hit": self.items_hit,
            "kind": self.kind,
            "path": self.path,
            "pct_of_items": round(self.pct_of_items, 2),
            "total_seconds": round(self.total_seconds, 2),
            "undeclared_items_hit": self.undeclared_items_hit,
            "undeclared_packages": list(self.undeclared_packages),
            "undeclared_packages_hit": self.undeclared_packages_hit,
            "undeclared_seconds": round(self.undeclared_seconds, 2),
        }


@dataclass(frozen=True)
class WidestTest:
    """One test item ranked by its read-set width and out-of-closure coupling."""

    item: str
    owner: str
    duration: float
    files_read: int
    dirs_read: int
    undeclared_reads: int
    undeclared_packages_touched: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "dirs_read": self.dirs_read,
            "duration": round(self.duration, 2),
            "files_read": self.files_read,
            "item": self.item,
            "owner": self.owner,
            "undeclared_packages_touched": self.undeclared_packages_touched,
            "undeclared_reads": self.undeclared_reads,
        }


@dataclass(frozen=True)
class NarrowingSummary:
    """High-level summary metrics for one leg's recorded read-sets."""

    leg: str
    items: int
    total_seconds: float
    durations_available: bool
    median_files: float
    max_files: int
    total_reads: int
    undeclared_reads: int
    undeclared_read_pct: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "durations_available": self.durations_available,
            "items": self.items,
            "leg": self.leg,
            "max_files": self.max_files,
            "median_files": round(self.median_files, 1),
            "total_reads": self.total_reads,
            "total_seconds": round(self.total_seconds, 2),
            "undeclared_read_pct": round(self.undeclared_read_pct, 2),
            "undeclared_reads": self.undeclared_reads,
        }


@dataclass(frozen=True)
class NarrowingReport:
    """Full narrowing blast-radius and widest-test report for one leg."""

    summary: NarrowingSummary
    blast_radius: tuple[BlastEntry, ...]
    widest_tests: tuple[WidestTest, ...]
    undeclared_only: bool = False
    split_candidates: tuple[SplitCandidate, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "blast_radius": [entry.to_dict() for entry in self.blast_radius],
            "split_candidates": [entry.to_dict() for entry in self.split_candidates],
            "summary": self.summary.to_dict(),
            "undeclared_only": self.undeclared_only,
            "widest_tests": [entry.to_dict() for entry in self.widest_tests],
        }


@dataclass(frozen=True)
class DiffSelectionItem:
    """One test item triggered by the current branch's diff."""

    item: str
    owner: str
    duration: float
    triggers: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "duration": round(self.duration, 2),
            "item": self.item,
            "owner": self.owner,
            "triggers": list(self.triggers),
        }


@dataclass(frozen=True)
class DiffReport:
    """Branch diff narrowing explanation against recorded read-sets."""

    leg: str
    base: str
    changed_paths: tuple[str, ...]
    total_items: int
    total_seconds: float
    selected_items: int
    selected_seconds: float
    durations_available: bool
    selected: tuple[DiffSelectionItem, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "base": self.base,
            "changed_paths": list(self.changed_paths),
            "durations_available": self.durations_available,
            "leg": self.leg,
            "selected": [entry.to_dict() for entry in self.selected],
            "selected_items": self.selected_items,
            "selected_seconds": round(self.selected_seconds, 2),
            "total_items": self.total_items,
            "total_seconds": round(self.total_seconds, 2),
        }


@dataclass(frozen=True)
class HotspotEntry:
    """One file ranked by historical ``change_rate * blast_radius``."""

    path: str
    kind: str
    commits_changed: int
    change_rate: float
    readers: int
    pct_of_items: float
    blast_seconds: float
    hotspot_score: float
    hotspot_seconds: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "blast_seconds": round(self.blast_seconds, 2),
            "change_rate": round(self.change_rate, 4),
            "commits_changed": self.commits_changed,
            "hotspot_score": round(self.hotspot_score, 3),
            "hotspot_seconds": round(self.hotspot_seconds, 2),
            "kind": self.kind,
            "path": self.path,
            "pct_of_items": round(self.pct_of_items, 2),
            "readers": self.readers,
        }


@dataclass(frozen=True)
class SelectivityStats:
    """Average and median selection ratios across replayed commits."""

    mean_items: float
    mean_item_pct: float
    median_item_pct: float
    mean_seconds: float
    mean_second_pct: float
    median_second_pct: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "mean_item_pct": round(self.mean_item_pct, 2),
            "mean_items": round(self.mean_items, 2),
            "mean_second_pct": round(self.mean_second_pct, 2),
            "mean_seconds": round(self.mean_seconds, 2),
            "median_item_pct": round(self.median_item_pct, 2),
            "median_second_pct": round(self.median_second_pct, 2),
        }


@dataclass(frozen=True)
class ReplayReport:
    """Historical selectivity comparison and hotspot ranking over recent commits."""

    leg: str
    requested_commits: int
    commits_analyzed: int
    total_items: int
    total_seconds: float
    durations_available: bool
    package_grain: SelectivityStats
    footprint_grain: SelectivityStats
    piece_grain: SelectivityStats
    hotspots: tuple[HotspotEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "commits_analyzed": self.commits_analyzed,
            "durations_available": self.durations_available,
            "footprint_grain": self.footprint_grain.to_dict(),
            "hotspots": [entry.to_dict() for entry in self.hotspots],
            "leg": self.leg,
            "package_grain": self.package_grain.to_dict(),
            "piece_grain": self.piece_grain.to_dict(),
            "requested_commits": self.requested_commits,
            "total_items": self.total_items,
            "total_seconds": round(self.total_seconds, 2),
        }


def _normalize(path: str) -> str:
    """Normalize *path* to forward slashes without leading ``./`` or ``/``."""
    norm = path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    return norm or "."


def owner_of_path(path: str, packages: Sequence[Package]) -> str:
    """Longest matching package path for *path*, ``tests``, or ``.``."""
    norm = _normalize(path)
    best = ""
    for pkg in packages:
        if (norm == pkg.path or norm.startswith(pkg.path + "/")) and len(
            pkg.path
        ) > len(best):
            best = pkg.path
    if best:
        return best
    if norm == WORKSPACE_TESTS or norm.startswith(WORKSPACE_TESTS + "/"):
        return WORKSPACE_TESTS
    return "."


def package_closures(packages: tuple[Package, ...]) -> dict[str, frozenset[str]]:
    """Map each package path to its declared transitive dependency closure paths."""
    return {
        pkg.path: frozenset(p.path for p in dependencies_closure(packages, {pkg.path}))
        for pkg in packages
    }


def _is_file_in_closure(
    file_path: str,
    owner: str,
    packages: Sequence[Package],
    closures: Mapping[str, frozenset[str]],
) -> bool:
    """Whether *file_path* lies inside *owner*'s declared closure or root pins."""
    if owner in (".", WORKSPACE_TESTS):
        return True
    file_owner = owner_of_path(file_path, packages)
    if file_owner == ".":
        # Single-segment root files (root configs and lock pins) are in closure;
        # files inside non-package subdirectories (docs/, notes/, etc.) are not.
        return "/" not in _normalize(file_path)
    return file_owner in closures.get(owner, frozenset({owner}))


def _is_dir_in_closure(
    dir_path: str,
    owner: str,
    packages: Sequence[Package],
    closures: Mapping[str, frozenset[str]],
) -> bool:
    """Whether directory listing *dir_path* lies inside *owner*'s declared closure."""
    if owner in (".", WORKSPACE_TESTS):
        return True
    dir_owner = owner_of_path(dir_path, packages)
    if dir_owner == ".":
        return False
    return dir_owner in closures.get(owner, frozenset({owner}))


def pick_default_leg(legs: Sequence[str]) -> str:
    """Pick the default main leg: Linux/Ubuntu check leg first, then any check leg."""
    if not legs:
        return ""
    ordered = sorted(dict.fromkeys(legs))

    def _rank(name: str) -> tuple[int, str]:
        low = name.lower()
        is_check = low.startswith("test-")
        is_linux = "ubuntu" in low or "linux" in low
        if is_check and is_linux:
            return (0, name)
        if is_check:
            return (1, name)
        if is_linux:
            return (2, name)
        return (3, name)

    return min(ordered, key=_rank)


def _read_leg_duration_stats(
    store: git.StateStore, leg: str
) -> tuple[dict[str, float], dict[str, int]]:
    """Read median item durations and latest test counts for *leg* from `DURATIONS`."""
    base_leg = platform_leg(leg)
    candidates = [DURATIONS.at(base_leg)]
    slugged = DURATIONS.series(base_leg)
    if slugged.ref != candidates[0].ref:
        candidates.append(slugged)

    for series in candidates:
        found = series.rows(store)
        if found.failed or not found.rows:
            continue
        seen: dict[str, list[float]] = defaultdict(list)
        test_counts: dict[str, int] = {}
        for row in found.rows[:LOOKBACK]:
            held: Any = row.data.get("items")
            if isinstance(held, dict):
                for name, seconds in held.items():
                    if isinstance(seconds, int | float) and not isinstance(
                        seconds, bool
                    ):
                        values = seen[_normalize(str(name))]
                        if len(values) < NEWEST:
                            values.append(max(0.0, float(seconds)))
            counted: Any = row.data.get("item_tests")
            if isinstance(counted, dict):
                for name, count in counted.items():
                    if (
                        isinstance(count, int)
                        and not isinstance(count, bool)
                        and count > 0
                    ):
                        test_counts.setdefault(_normalize(str(name)), count)
        if seen:
            durations = {
                name: round(statistics.median(values), 2)
                for name, values in sorted(seen.items())
            }
            return durations, test_counts
    return {}, {}


def _read_leg_durations(store: git.StateStore, leg: str) -> dict[str, float]:
    """Read median item durations for *leg* from `DURATIONS`; empty when unavailable."""
    durations, _counts = _read_leg_duration_stats(store, leg)
    return durations


def _extract_recorded_items(
    found: git.Rows,
    *,
    packages: Sequence[Package],
    durations: Mapping[str, float],
    item_tests: Mapping[str, int] | None = None,
    root: Path | None = None,
) -> tuple[RecordedItem, ...]:
    """Decode each item row's best green `ItemReadSet` from *found*.

    When *root* is provided, green entries whose read-set matches the current
    workspace tree at *root* take precedence over stale entries (breaking ties
    by newest ``entry.when``). When no green entry matches *root* (or *root* is
    ``None``), falls back to the newest green ``entry.when``.
    """
    by_item: dict[str, tuple[bool, str, RecordedItem]] = {}
    blob_cache: dict[str, ItemReadSet | None] = {}
    file_cache: dict[str, str] = {}
    dir_cache: dict[str, str] = {}
    installed_dists: dict[str, str] | None = None
    descs_by_fp = _extract_descriptors_from_rows(found)

    def _decode(digest: str) -> ItemReadSet | None:
        if digest not in blob_cache:
            blob_cache[digest] = _lookup_footprint_in_rows(found, digest)
        return blob_cache[digest]

    def _matches_root(entry: ReadSetEntry, read_set: ItemReadSet) -> bool:
        nonlocal installed_dists
        if root is None:
            return False
        need_inline_h = entry._bound_descriptor is not None
        if need_inline_h and read_set.dists and installed_dists is None:
            installed_dists = _installed_distributions()
        ok, _ = _item_read_set_matches_cached(
            read_set,
            root,
            file_cache=file_cache,
            dir_cache=dir_cache,
            installed_dists=installed_dists,
            check_missing_dists=False,
            check_hermetic=need_inline_h,
        )
        return ok

    for raw in found.rows:
        row = UnitRow.from_dict(raw.data, descriptors=descs_by_fp)
        item_path = _normalize(row.target)
        if root is not None and not (root / item_path).exists():
            continue
        candidates: list[tuple[ReadSetEntry, ItemReadSet]] = []
        for entry in row.entries:
            if not entry.read_set or entry.counts.get(GREEN, 0) <= 0:
                continue
            read_set = _decode(entry.read_set)
            if read_set is not None:
                candidates.append((entry, read_set))
        if not candidates:
            continue
        candidates.sort(key=lambda pair: pair[0].when, reverse=True)
        best_entry, best_read_set = candidates[0]
        matched = False
        if root is not None:
            for entry, read_set in candidates:
                if _matches_root(entry, read_set):
                    best_entry, best_read_set = entry, read_set
                    matched = True
                    break
        item_path = _normalize(row.target)
        prev = by_item.get(item_path)
        if prev is not None and (prev[0], prev[1]) >= (matched, best_entry.when):
            continue
        recorded_tests = (item_tests or {}).get(item_path, 0)
        file_tests = count_file_tests(root / item_path) if root is not None else 0
        by_item[item_path] = (
            matched,
            best_entry.when,
            RecordedItem(
                item=item_path,
                unit=row.unit,
                step=row.step,
                owner=owner_of_path(item_path, packages),
                duration=float(durations.get(item_path, 0.0)),
                read_set=best_read_set,
                tests=max(recorded_tests, file_tests),
                hermetic_fp=best_entry.hermetic_fp,
                hermetic_descriptor=row.resolve_descriptor(best_entry.hermetic_fp),
            ),
        )
    return tuple(entry[2] for _, entry in sorted(by_item.items()))


def load_leg_items(
    root: Path,
    *,
    leg: str = "",
    store: git.StateStore | None = None,
) -> tuple[str, tuple[RecordedItem, ...], bool, str]:
    """Load recorded items and durations for *leg* (or default main leg).

    Tries a live `remote_snapshot` first (fetching only ``proved/main/`` and
    ``durations/`` so durations are available), and falls back cleanly to the
    offline mirror (`fetched_snapshot`) and finally `LOCAL` when origin is
    unreachable.

    Returns ``(chosen_leg, items, durations_available, error_reason)``.
    """
    target_store = state_store(root) if store is None else store
    try:
        packages = discover_packages(root)
    except ValueError:
        packages = ()

    leg_filter = leg.strip()
    leg_slug = git.slug(leg_filter) if leg_filter else ""

    def _resolve_leg(available: Sequence[str]) -> tuple[str, str]:
        if not available:
            return "", ""
        if not leg_filter:
            return pick_default_leg(available), ""
        for candidate in available:
            if candidate == leg_filter or git.slug(candidate) == leg_slug:
                return candidate, ""
        choices = ", ".join(sorted(available))
        return "", f"no proved rows for leg {leg_filter!r}; available: {choices}"

    # 1. Online / bare-origin snapshot: gets proved/main/<leg> + durations/<leg>.
    fetch_prefixes = (
        (f"{FAMILY.name}/{MAIN}/{leg_slug}", f"{DURATIONS.name}/{leg_slug}")
        if leg_slug
        else (f"{FAMILY.name}/{MAIN}/", f"{DURATIONS.name}/")
    )
    with git.remote_snapshot(target_store, fetch=fetch_prefixes):
        listed = FAMILY.listed(target_store, MAIN)
        if listed is not None:
            available = [leg_name for _base, leg_name in listed]
            chosen, why = _resolve_leg(available)
            if why:
                return "", (), False, why
            if chosen:
                found = FAMILY.at(MAIN, chosen).rows(target_store)
                if found.failed:
                    return chosen, (), False, found.reason
                durations, item_tests = _read_leg_duration_stats(target_store, chosen)
                items = _extract_recorded_items(
                    found,
                    packages=packages,
                    durations=durations,
                    item_tests=item_tests,
                    root=root,
                )
                return chosen, items, bool(durations), ""

    # 2. Offline mirror fallback: reads mirrored refs/workshop-origin/proved/main/*.
    if listed is None:
        with git.fetched_snapshot(target_store):
            mirrored = FAMILY.listed(target_store, MAIN)
            if mirrored is not None:
                available = [leg_name for _base, leg_name in mirrored]
                chosen, why = _resolve_leg(available)
                if why:
                    return "", (), False, why
                if chosen:
                    found = FAMILY.at(MAIN, chosen).rows(target_store)
                    if found.failed:
                        return chosen, (), False, found.reason
                    items = _extract_recorded_items(
                        found, packages=packages, durations={}, root=root
                    )
                    return chosen, items, False, ""

    # 3. Local proved-local fallback when no main rows exist yet.
    if not leg_filter or leg_filter == "local":
        local_found = LOCAL.rows(target_store)
        if not local_found.failed and local_found.rows:
            items = _extract_recorded_items(
                local_found, packages=packages, durations={}, root=root
            )
            if items:
                return "local", items, False, ""

    return leg_filter, (), False, ""


def analyze_narrowing(
    items: Sequence[RecordedItem],
    packages: tuple[Package, ...],
    *,
    leg: str,
    top: int = 20,
    undeclared_only: bool = False,
    durations_available: bool = True,
) -> NarrowingReport:
    """Build blast-radius and widest-test analytics from *items* and *packages*."""
    closures = package_closures(packages)
    pkg_paths = frozenset(pkg.path for pkg in packages)
    total_items = len(items)
    total_seconds = sum(rec.duration for rec in items)
    file_counts = [len(rec.read_set.files) for rec in items]
    median_files = float(statistics.median(file_counts)) if file_counts else 0.0
    max_files = max(file_counts) if file_counts else 0

    all_items_by_key: dict[tuple[str, str], list[RecordedItem]] = defaultdict(list)
    undecl_items_by_key: dict[tuple[str, str], list[RecordedItem]] = defaultdict(list)
    undecl_pkgs_by_key: dict[tuple[str, str], set[str]] = defaultdict(set)

    total_reads = 0
    total_undeclared_reads = 0
    widest_list: list[WidestTest] = []

    for rec in items:
        item_undeclared = 0
        touched_out_pkgs: set[str] = set()

        seen_files: set[str] = set()
        for raw_file in rec.read_set.files:
            path = _normalize(raw_file)
            seen_files.add(path)
            key = ("file", path)
            all_items_by_key[key].append(rec)
            total_reads += 1
            if not _is_file_in_closure(path, rec.owner, packages, closures):
                total_undeclared_reads += 1
                item_undeclared += 1
                undecl_items_by_key[key].append(rec)
                undecl_pkgs_by_key[key].add(rec.owner)
                f_owner = owner_of_path(path, packages)
                if f_owner in pkg_paths or f_owner == WORKSPACE_TESTS:
                    touched_out_pkgs.add(f_owner)

        for raw_piece_path, _piece_key in rec.read_set.pieces:
            path = _normalize(raw_piece_path)
            if path in seen_files:
                continue
            seen_files.add(path)
            key = ("file", path)
            all_items_by_key[key].append(rec)
            total_reads += 1
            if not _is_file_in_closure(path, rec.owner, packages, closures):
                total_undeclared_reads += 1
                item_undeclared += 1
                undecl_items_by_key[key].append(rec)
                undecl_pkgs_by_key[key].add(rec.owner)
                f_owner = owner_of_path(path, packages)
                if f_owner in pkg_paths or f_owner == WORKSPACE_TESTS:
                    touched_out_pkgs.add(f_owner)

        for raw_dir in rec.read_set.dirs:
            path = _normalize(raw_dir)
            key = ("dir", path)
            all_items_by_key[key].append(rec)
            total_reads += 1
            if not _is_dir_in_closure(path, rec.owner, packages, closures):
                total_undeclared_reads += 1
                item_undeclared += 1
                undecl_items_by_key[key].append(rec)
                undecl_pkgs_by_key[key].add(rec.owner)
                d_owner = owner_of_path(path, packages)
                if d_owner in pkg_paths or d_owner == WORKSPACE_TESTS:
                    touched_out_pkgs.add(d_owner)

        widest_list.append(
            WidestTest(
                item=rec.item,
                owner=rec.owner,
                duration=rec.duration,
                files_read=len(rec.read_set.files),
                dirs_read=len(rec.read_set.dirs),
                undeclared_reads=item_undeclared,
                undeclared_packages_touched=len(touched_out_pkgs),
            )
        )

    blast_entries: list[BlastEntry] = []
    for (kind, path), hit_recs in all_items_by_key.items():
        undecl_recs = undecl_items_by_key.get((kind, path), [])
        undecl_pkgs = tuple(sorted(undecl_pkgs_by_key.get((kind, path), set())))
        if undeclared_only and not undecl_recs:
            continue
        active_recs = undecl_recs if undeclared_only else hit_recs
        hits = len(active_recs)
        secs = sum(r.duration for r in active_recs)
        pct = (hits / total_items * 100.0) if total_items else 0.0
        blast_entries.append(
            BlastEntry(
                kind=kind,
                path=path,
                items_hit=hits,
                pct_of_items=pct,
                total_seconds=secs,
                undeclared_items_hit=len(undecl_recs),
                undeclared_seconds=sum(r.duration for r in undecl_recs),
                undeclared_packages=undecl_pkgs,
            )
        )

    blast_entries.sort(key=lambda e: (-e.items_hit, -e.total_seconds, e.kind, e.path))
    if undeclared_only:
        widest_list = [w for w in widest_list if w.undeclared_reads > 0]
    widest_list.sort(
        key=lambda w: (-w.undeclared_reads, -w.files_read, -w.duration, w.item)
    )

    cap = top if top > 0 else None
    undeclared_pct = (
        (total_undeclared_reads / total_reads * 100.0) if total_reads else 0.0
    )
    summary = NarrowingSummary(
        leg=leg,
        items=total_items,
        total_seconds=total_seconds,
        durations_available=durations_available,
        median_files=median_files,
        max_files=max_files,
        total_reads=total_reads,
        undeclared_reads=total_undeclared_reads,
        undeclared_read_pct=undeclared_pct,
    )
    split_candidates = (
        find_split_candidates(
            {rec.item: rec.duration for rec in items},
            leg=leg,
            item_tests={rec.item: rec.tests for rec in items},
        )
        if durations_available
        else ()
    )
    return NarrowingReport(
        summary=summary,
        blast_radius=tuple(blast_entries[:cap]),
        widest_tests=tuple(widest_list[:cap]),
        undeclared_only=undeclared_only,
        split_candidates=tuple(split_candidates[:cap]),
    )


def structural_changed_dirs(
    root: Path, changed_paths: Sequence[str], *, base: str
) -> dict[str, tuple[str, ...]]:
    """Map directories whose direct child list changed to the triggering paths.

    Only paths added (including untracked) or deleted relative to *base* alter a
    directory listing; in-place edits of existing files leave directory listings
    untouched.
    """
    if not changed_paths:
        return {}
    base_files: set[str] | None = None
    base_dirs: set[str] = {"."}
    try:
        since = git.merge_base(root, base)
    except git.GitError:
        since = ""
    if since:
        listed = git.call(root, "ls-tree", "-r", "--name-only", since)
        if listed.code == 0:
            base_files = set()
            for raw in listed.stdout.splitlines():
                norm = _normalize(raw.strip())
                if not norm or norm == ".":
                    continue
                base_files.add(norm)
                parent = norm.rpartition("/")[0]
                while parent:
                    base_dirs.add(parent)
                    parent = parent.rpartition("/")[0]

    changed_dirs: dict[str, set[str]] = defaultdict(set)
    for raw_path in changed_paths:
        path = _normalize(raw_path)
        if path == ".":
            continue
        exists_now = (root / path).exists()
        if base_files is not None:
            existed_then = path in base_files
            if exists_now == existed_then:
                continue
        else:
            # Without a merge-base tree, only deletions are provably structural.
            if exists_now:
                continue
        parent = path.rpartition("/")[0] or "."
        changed_dirs[parent].add(path)
        if exists_now and base_files is not None:
            cur = parent
            while cur != "." and cur not in base_dirs:
                anc = cur.rpartition("/")[0] or "."
                changed_dirs[anc].add(path)
                cur = anc
        elif not exists_now:
            cur = parent
            while cur != "." and not (root / cur).is_dir():
                anc = cur.rpartition("/")[0] or "."
                changed_dirs[anc].add(path)
                cur = anc
    return {d: tuple(sorted(paths)) for d, paths in sorted(changed_dirs.items())}


def explain_diff(
    items: Sequence[RecordedItem],
    *,
    leg: str,
    base: str,
    changed_paths: Sequence[str],
    changed_dirs: Mapping[str, Sequence[str]],
    durations_available: bool = True,
    root: Path | None = None,
    current_descriptor: HermeticDescriptor | None = None,
) -> DiffReport:
    """Compute which recorded *items* would be selected by *changed_paths* and why."""
    norm_changed = tuple(sorted({_normalize(p) for p in changed_paths if p}))
    changed_set = set(norm_changed)
    dir_map = {
        _normalize(d): tuple(sorted({_normalize(p) for p in paths if p}))
        for d, paths in changed_dirs.items()
    }
    piece_cache: dict[tuple[str, str], str] = {}
    digesters = (
        workspace_piece_digesters(root)
        if root is not None and any(r.read_set.pieces for r in items)
        else {}
    )
    aliases: Mapping[str, str] | None = None

    selected: list[DiffSelectionItem] = []
    for rec in items:
        triggers: list[str] = []
        if rec.read_set.unrecorded:
            triggers.append("unrecorded")
        for raw_file in sorted(rec.read_set.files):
            path = _normalize(raw_file)
            if path in changed_set:
                triggers.append(path)
        for (raw_piece_path, piece_name), expected_dig in sorted(
            rec.read_set.pieces.items()
        ):
            p_path = _normalize(raw_piece_path)
            if p_path in changed_set:
                if root is not None:
                    p_key = (p_path, piece_name)
                    actual_dig = piece_cache.get(p_key)
                    if actual_dig is None:
                        actual_dig = digest_piece(
                            root, p_path, piece_name, digesters=digesters
                        )
                        piece_cache[p_key] = actual_dig
                    if actual_dig != expected_dig:
                        triggers.append(f"{p_path}#{piece_name}")
                else:
                    triggers.append(f"{p_path}#{piece_name}")
        for raw_absent in sorted(rec.read_set.absent):
            path = _normalize(raw_absent)
            if path in changed_set:
                triggers.append(f"absent:{path}")
        for raw_dir in sorted(rec.read_set.dirs):
            dir_path = _normalize(raw_dir)
            if dir_path in dir_map:
                children = dir_map[dir_path]
                if children:
                    sample = ", ".join(children[:3])
                    if len(children) > 3:
                        sample += f", +{len(children) - 3} more"
                    triggers.append(f"[dir] {dir_path} ({sample})")
                else:
                    triggers.append(f"[dir] {dir_path}")
        if (
            current_descriptor is not None
            and rec.hermetic_fp
            and rec.hermetic_fp != current_descriptor.hermetic_fp
        ):
            if rec.hermetic_descriptor is None:
                triggers.append("hermetic descriptor evicted")
            else:
                if aliases is None and root is not None:
                    aliases = _receipt_tool_aliases(root)
                h_diffs = diff_hermetic_descriptors(
                    rec.hermetic_descriptor,
                    current_descriptor,
                    touched_dists=rec.read_set.dists,
                    touched_tools=rec.read_set.native_tools,
                    touched_env_keys=rec.read_set.env_keys,
                    tool_aliases=aliases,
                    exact_image=False,
                    variants=(PYTHON,),
                )
                triggers.extend(h_diffs)
        if triggers:
            selected.append(
                DiffSelectionItem(
                    item=rec.item,
                    owner=rec.owner,
                    duration=rec.duration,
                    triggers=tuple(triggers),
                )
            )

    selected.sort(key=lambda s: (-s.duration, s.item))
    total_seconds = sum(rec.duration for rec in items)
    selected_seconds = sum(s.duration for s in selected)
    return DiffReport(
        leg=leg,
        base=base,
        changed_paths=norm_changed,
        total_items=len(items),
        total_seconds=total_seconds,
        selected_items=len(selected),
        selected_seconds=selected_seconds,
        durations_available=durations_available,
        selected=tuple(selected),
    )


def render_narrowing_report(report: NarrowingReport) -> list[str]:
    """Render *report* into crisp human-readable lines."""
    s = report.summary
    secs_text = (
        f"{s.total_seconds:.1f}s"
        if s.durations_available
        else f"{s.total_seconds:.1f}s (durations unavailable)"
    )
    lines = [
        f"  narrowing ({s.leg}): {s.items} item(s), {secs_text}",
        (
            f"  files/item: median {s.median_files:.0f}, max {s.max_files};"
            f" undeclared reads: {s.undeclared_reads}/{s.total_reads}"
            f" ({s.undeclared_read_pct:.1f}%)"
        ),
    ]

    heading = (
        "  top undeclared blast-radius files & directories:"
        if report.undeclared_only
        else "  top blast-radius files & directories:"
    )
    lines.append("")
    lines.append(heading)
    if not report.blast_radius:
        lines.append("    (none)")
    else:
        for entry in report.blast_radius:
            label = f"[dir] {entry.path}" if entry.kind == "dir" else entry.path
            pkgs = entry.undeclared_packages_hit
            tag = ""
            if pkgs:
                unit_word = "pkg" if pkgs == 1 else "pkgs"
                tag = f"  [undeclared: {pkgs} {unit_word}]"
            secs = f"{entry.total_seconds:6.1f}s" if s.durations_available else ""
            secs_col = f"  {secs}" if secs else ""
            lines.append(
                f"    {entry.items_hit:4d} ({entry.pct_of_items:5.1f}%)"
                f"{secs_col}  {label}{tag}"
            )

    lines.append("")
    lines.append("  top widest tests:")
    if not report.widest_tests:
        lines.append("    (none)")
    else:
        for test in report.widest_tests:
            dur = f"{test.duration:.1f}s, " if s.durations_available else ""
            pkg_word = "pkg" if test.undeclared_packages_touched == 1 else "pkgs"
            lines.append(
                f"    {test.item}"
                f"  ({dur}{test.files_read} files, {test.dirs_read} dirs,"
                f" {test.undeclared_reads} undeclared,"
                f" {test.undeclared_packages_touched} out-of-closure {pkg_word})"
            )
    if report.split_candidates:
        lines.append("")
        lines.extend(render_split_advisory(report.split_candidates))
    return lines


def render_diff_report(report: DiffReport, *, top: int = 0) -> list[str]:
    """Render *report* into crisp human-readable lines."""
    pct = (
        (report.selected_items / report.total_items * 100.0)
        if report.total_items
        else 0.0
    )
    if report.durations_available and report.total_seconds > 0.0:
        sec_pct = report.selected_seconds / report.total_seconds * 100.0
        secs_summary = (
            f", {report.selected_seconds:.1f}/{report.total_seconds:.1f}s"
            f" ({sec_pct:.1f}%)"
        )
    else:
        secs_summary = ""
    lines = [
        (
            f"  narrowing diff ({report.leg} vs {report.base}):"
            f" {len(report.changed_paths)} changed path(s)"
        ),
        (
            f"  selected: {report.selected_items}/{report.total_items} item(s)"
            f" ({pct:.1f}%){secs_summary}"
        ),
    ]
    has_hermetic_triggers = any(
        t.startswith(("platform.", "tool:", "dist:", "env:", "hermetic "))
        for item in report.selected
        for t in item.triggers
    )
    if not report.changed_paths and not has_hermetic_triggers:
        lines.append("  no changed paths vs base")
        return lines
    if not report.selected:
        lines.append("  no recorded test items triggered by these changes")
        return lines
    shown = report.selected[:top] if top > 0 else report.selected
    for entry in shown:
        dur = f" ({entry.duration:.1f}s)" if report.durations_available else ""
        causes = ", ".join(entry.triggers[:4])
        if len(entry.triggers) > 4:
            causes += f", +{len(entry.triggers) - 4} more"
        lines.append(f"    {entry.item}{dur} <- {causes}")
    extra = len(report.selected) - len(shown)
    if extra > 0:
        lines.append(f"    ... and {extra} more item(s)")
    return lines


def _parse_replay_commits(
    log_text: str,
) -> list[tuple[str, str, list[tuple[str, tuple[str, ...]]]]]:
    """Parse ``git log --first-parent --name-status --format=COMMIT:%H:%P`` output."""
    commits: list[tuple[str, str, list[tuple[str, tuple[str, ...]]]]] = []
    cur_sha = ""
    cur_parent = ""
    cur_entries: list[tuple[str, tuple[str, ...]]] = []

    def _flush() -> None:
        if cur_sha and cur_parent and cur_entries:
            commits.append((cur_sha, cur_parent, list(cur_entries)))

    for raw_line in log_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("COMMIT:"):
            _flush()
            _tag, _, rest = line.partition(":")
            sha, _, parents = rest.partition(":")
            cur_sha = sha.strip()
            parent_tokens = parents.split()
            cur_parent = parent_tokens[0] if parent_tokens else ""
            cur_entries = []
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status = parts[0][:1].upper()
        paths = tuple(_normalize(p) for p in parts[1:] if p.strip())
        if paths:
            cur_entries.append((status, paths))
    _flush()
    return commits


def _selectivity_stats(
    item_counts: Sequence[int],
    second_counts: Sequence[float],
    *,
    total_items: int,
    total_seconds: float,
) -> SelectivityStats:
    """Summarize mean/median item and duration selectivity across replayed commits."""
    if not item_counts:
        return SelectivityStats(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    mean_items = float(statistics.fmean(item_counts))
    mean_secs = float(statistics.fmean(second_counts))
    item_pcts = [
        (count / total_items * 100.0) if total_items else 0.0 for count in item_counts
    ]
    sec_pcts = [
        (secs / total_seconds * 100.0) if total_seconds > 0.0 else 0.0
        for secs in second_counts
    ]
    return SelectivityStats(
        mean_items=mean_items,
        mean_item_pct=float(statistics.fmean(item_pcts)),
        median_item_pct=float(statistics.median(item_pcts)),
        mean_seconds=mean_secs,
        mean_second_pct=float(statistics.fmean(sec_pcts)),
        median_second_pct=float(statistics.median(sec_pcts)),
    )


def _read_blob_bytes(
    root: Path, rev: str, rel_path: str, cache: dict[tuple[str, str], bytes | None]
) -> bytes | None:
    """Read raw file bytes at *rev*:*rel_path* via git, memoized per replay."""
    key = (rev, rel_path)
    if key in cache:
        return cache[key]
    res = git.call(root, "show", f"{rev}:{rel_path}")
    data: bytes | None = res.stdout.encode("utf-8") if res.code == 0 else None
    cache[key] = data
    return data


def replay_narrowing(
    root: Path,
    items: Sequence[RecordedItem],
    packages: tuple[Package, ...],
    *,
    leg: str,
    commits: int,
    top: int = 20,
    durations_available: bool = True,
) -> ReplayReport:
    """Replay the last *commits* first-parent commits against *items*."""
    total_items = len(items)
    total_seconds = sum(rec.duration for rec in items)
    if commits <= 0:
        empty = SelectivityStats(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        return ReplayReport(
            leg=leg,
            requested_commits=max(0, commits),
            commits_analyzed=0,
            total_items=total_items,
            total_seconds=total_seconds,
            durations_available=durations_available,
            package_grain=empty,
            footprint_grain=empty,
            piece_grain=empty,
            hotspots=(),
        )

    listed = git.call(
        root,
        "log",
        "--first-parent",
        f"-n{commits}",
        "--name-status",
        "--format=COMMIT:%H:%P",
    )
    parsed = _parse_replay_commits(listed.stdout) if listed.code == 0 else []

    closures = package_closures(packages)
    reverse_closures: dict[str, set[str]] = defaultdict(set)
    for pkg in packages:
        for dep in closures.get(pkg.path, frozenset({pkg.path})):
            reverse_closures[dep].add(pkg.path)

    items_by_owner: dict[str, set[int]] = defaultdict(set)
    root_test_indices: set[int] = set()
    file_readers: dict[str, set[int]] = defaultdict(set)
    dir_readers: dict[str, set[int]] = defaultdict(set)
    piece_only_file_readers: dict[str, set[int]] = defaultdict(set)
    pieces_by_path: dict[str, list[tuple[int, str]]] = defaultdict(list)
    all_readers: dict[str, set[int]] = defaultdict(set)
    unrecorded_indices: set[int] = set()

    for idx, rec in enumerate(items):
        if rec.owner in (".", WORKSPACE_TESTS):
            root_test_indices.add(idx)
        else:
            items_by_owner[rec.owner].add(idx)
        if rec.read_set.unrecorded:
            unrecorded_indices.add(idx)
        for raw_file in rec.read_set.files:
            path = _normalize(raw_file)
            file_readers[path].add(idx)
            all_readers[path].add(idx)
        for raw_absent in rec.read_set.absent:
            path = _normalize(raw_absent)
            file_readers[path].add(idx)
            all_readers[path].add(idx)
        for raw_dir in rec.read_set.dirs:
            dpath = _normalize(raw_dir)
            dir_readers[dpath].add(idx)
        for raw_piece_path, piece_key in rec.read_set.pieces:
            path = _normalize(raw_piece_path)
            if idx not in file_readers.get(path, ()):
                piece_only_file_readers[path].add(idx)
            pieces_by_path[path].append((idx, piece_key))
            all_readers[path].add(idx)

    digesters = workspace_piece_digesters(root) if pieces_by_path else {}
    blob_cache: dict[tuple[str, str], bytes | None] = {}
    change_counts: dict[str, int] = defaultdict(int)

    pkg_counts: list[int] = []
    pkg_secs: list[float] = []
    fp_counts: list[int] = []
    fp_secs: list[float] = []
    piece_counts: list[int] = []
    piece_secs: list[float] = []
    all_item_indices = set(range(total_items))

    for sha, parent_sha, status_entries in parsed:
        changed_paths: set[str] = set()
        statuses_by_path: dict[str, str] = {}
        structural_dirs: set[str] = set()
        for status, paths in status_entries:
            for path in paths:
                changed_paths.add(path)
                statuses_by_path[path] = status
                if status in ("A", "D", "R"):
                    structural_dirs.add(path.rpartition("/")[0] or ".")
        for path in changed_paths:
            change_counts[path] += 1

        # 1. Package grain.
        owners_touched = {owner_of_path(path, packages) for path in changed_paths}
        if not packages or "." in owners_touched or WORKSPACE_TESTS in owners_touched:
            pkg_hit = set(all_item_indices)
        else:
            pkg_hit = set(root_test_indices)
            affected_pkgs: set[str] = set()
            for owner in owners_touched:
                affected_pkgs.add(owner)
                affected_pkgs.update(reverse_closures.get(owner, ()))
            for pkg_path in affected_pkgs:
                pkg_hit.update(items_by_owner.get(pkg_path, ()))

        # 2. Whole-file footprint grain.
        fp_hit = set(unrecorded_indices)
        for path in changed_paths:
            fp_hit.update(file_readers.get(path, ()))
            fp_hit.update(piece_only_file_readers.get(path, ()))
        for dpath in structural_dirs:
            fp_hit.update(dir_readers.get(dpath, ()))

        # 3. Piece + footprint grain.
        piece_hit = set(unrecorded_indices)
        for path in changed_paths:
            piece_hit.update(file_readers.get(path, ()))
            piece_entries = pieces_by_path.get(path)
            if not piece_entries:
                continue
            status = statuses_by_path.get(path, "M")
            if status in ("A", "D"):
                for idx, _piece_key in piece_entries:
                    piece_hit.add(idx)
                continue
            before_bytes = _read_blob_bytes(root, parent_sha, path, blob_cache)
            after_bytes = _read_blob_bytes(root, sha, path, blob_cache)
            if before_bytes is None or after_bytes is None:
                for idx, _piece_key in piece_entries:
                    piece_hit.add(idx)
                continue
            digest_cache: dict[str, bool] = {}
            for idx, piece_key in piece_entries:
                if piece_key not in digest_cache:
                    before_dig = digest_piece(
                        root,
                        path,
                        piece_key,
                        content=before_bytes,
                        digesters=digesters,
                    )
                    after_dig = digest_piece(
                        root,
                        path,
                        piece_key,
                        content=after_bytes,
                        digesters=digesters,
                    )
                    digest_cache[piece_key] = before_dig != after_dig
                if digest_cache[piece_key]:
                    piece_hit.add(idx)
        for dpath in structural_dirs:
            piece_hit.update(dir_readers.get(dpath, ()))

        pkg_counts.append(len(pkg_hit))
        pkg_secs.append(sum(items[i].duration for i in pkg_hit))
        fp_counts.append(len(fp_hit))
        fp_secs.append(sum(items[i].duration for i in fp_hit))
        piece_counts.append(len(piece_hit))
        piece_secs.append(sum(items[i].duration for i in piece_hit))

    analyzed = len(parsed)
    hotspots: list[HotspotEntry] = []
    for path in set(change_counts) | set(all_readers):
        commits_changed = change_counts.get(path, 0)
        if commits_changed <= 0:
            continue
        reader_set = all_readers.get(path, set())
        readers = len(reader_set)
        if readers <= 0:
            continue
        change_rate = commits_changed / analyzed if analyzed else 0.0
        blast_seconds = sum(items[i].duration for i in reader_set)
        pct = (readers / total_items * 100.0) if total_items else 0.0
        hotspots.append(
            HotspotEntry(
                path=path,
                kind="file",
                commits_changed=commits_changed,
                change_rate=change_rate,
                readers=readers,
                pct_of_items=pct,
                blast_seconds=blast_seconds,
                hotspot_score=change_rate * readers,
                hotspot_seconds=change_rate * blast_seconds,
            )
        )
    hotspots.sort(
        key=lambda e: (-e.hotspot_score, -e.hotspot_seconds, -e.commits_changed, e.path)
    )
    cap = top if top > 0 else None
    return ReplayReport(
        leg=leg,
        requested_commits=commits,
        commits_analyzed=analyzed,
        total_items=total_items,
        total_seconds=total_seconds,
        durations_available=durations_available,
        package_grain=_selectivity_stats(
            pkg_counts,
            pkg_secs,
            total_items=total_items,
            total_seconds=total_seconds,
        ),
        footprint_grain=_selectivity_stats(
            fp_counts,
            fp_secs,
            total_items=total_items,
            total_seconds=total_seconds,
        ),
        piece_grain=_selectivity_stats(
            piece_counts,
            piece_secs,
            total_items=total_items,
            total_seconds=total_seconds,
        ),
        hotspots=tuple(hotspots[:cap]),
    )


def render_replay_report(report: ReplayReport) -> list[str]:
    """Render a `ReplayReport` into crisp human-readable lines."""
    secs_text = (
        f"{report.total_seconds:.1f}s"
        if report.durations_available
        else f"{report.total_seconds:.1f}s (durations unavailable)"
    )
    lines = [
        (
            f"  narrowing replay ({report.leg}):"
            f" {report.commits_analyzed}/{report.requested_commits} commit(s),"
            f" {report.total_items} item(s), {secs_text}"
        ),
        "",
        "  selectivity comparison (mean / median % of suite):",
    ]
    for label, stats in (
        ("package grain      ", report.package_grain),
        ("footprint grain    ", report.footprint_grain),
        ("piece+footprint    ", report.piece_grain),
    ):
        sec_part = (
            f"  secs {stats.mean_second_pct:5.1f}% / {stats.median_second_pct:5.1f}%"
            if report.durations_available
            else ""
        )
        lines.append(
            f"    {label}  items {stats.mean_item_pct:5.1f}%"
            f" / {stats.median_item_pct:5.1f}%{sec_part}"
        )
    lines.append("")
    lines.append("  top hotspots (change_rate * blast_radius):")
    if not report.hotspots:
        lines.append("    (none)")
        return lines
    for entry in report.hotspots:
        lines.append(
            f"    {entry.hotspot_score:6.2f}"
            f"  ({entry.commits_changed:3d} chg {entry.change_rate * 100:5.1f}%,"
            f" {entry.readers:4d} readers {entry.pct_of_items:5.1f}%)"
            f"  {entry.path}"
        )
    return lines


def narrowing_data(
    root: Path,
    *,
    leg: str = "",
    top: int = 20,
    undeclared: bool = False,
    diff: bool = False,
    base: str = "main",
    replay: int = 0,
    store: git.StateStore | None = None,
) -> tuple[list[str], dict[str, Any] | None, str]:
    """Run the narrowing diagnostic and return ``(human_lines, payload, error)``."""
    if top < 0:
        return [], None, "top must be non-negative"
    if replay < 0:
        return [], None, "replay must be non-negative"
    if replay > 0 and diff:
        return [], None, "cannot combine --replay and --diff"
    chosen_leg, items, durations_available, why = load_leg_items(
        root, leg=leg, store=store
    )
    if why:
        return [], None, why
    if not items:
        if replay > 0:
            empty_stats = SelectivityStats(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
            empty_replay = ReplayReport(
                leg=chosen_leg,
                requested_commits=replay,
                commits_analyzed=0,
                total_items=0,
                total_seconds=0.0,
                durations_available=False,
                package_grain=empty_stats,
                footprint_grain=empty_stats,
                piece_grain=empty_stats,
                hotspots=(),
            )
            return (
                ["  narrowing: no proved item rows recorded"],
                empty_replay.to_dict(),
                "",
            )
        empty_payload: dict[str, Any] = (
            {
                "base": base,
                "changed_paths": [],
                "durations_available": False,
                "leg": chosen_leg,
                "selected": [],
                "selected_items": 0,
                "selected_seconds": 0.0,
                "total_items": 0,
                "total_seconds": 0.0,
            }
            if diff
            else {
                "blast_radius": [],
                "split_candidates": [],
                "summary": {
                    "durations_available": False,
                    "items": 0,
                    "leg": chosen_leg,
                    "max_files": 0,
                    "median_files": 0.0,
                    "total_reads": 0,
                    "total_seconds": 0.0,
                    "undeclared_read_pct": 0.0,
                    "undeclared_reads": 0,
                },
                "undeclared_only": undeclared,
                "widest_tests": [],
            }
        )
        return ["  narrowing: no proved item rows recorded"], empty_payload, ""

    if replay > 0:
        try:
            packages = discover_packages(root)
        except ValueError:
            packages = ()
        replay_report = replay_narrowing(
            root,
            items,
            packages,
            leg=chosen_leg,
            commits=replay,
            top=top,
            durations_available=durations_available,
        )
        return render_replay_report(replay_report), replay_report.to_dict(), ""

    if diff:
        try:
            changed = git.changed_paths(root, base)
        except git.GitError as error:
            return [], None, f"cannot diff against {base!r}: {error}"
        changed_dirs = structural_changed_dirs(root, changed, base=base)
        diff_report = explain_diff(
            items,
            leg=chosen_leg,
            base=base,
            changed_paths=changed,
            changed_dirs=changed_dirs,
            durations_available=durations_available,
            root=root,
            current_descriptor=HermeticDescriptor.capture(root),
        )
        return render_diff_report(diff_report, top=top), diff_report.to_dict(), ""

    try:
        packages = discover_packages(root)
    except ValueError:
        packages = ()
    report = analyze_narrowing(
        items,
        packages,
        leg=chosen_leg,
        top=top,
        undeclared_only=undeclared,
        durations_available=durations_available,
    )
    return render_narrowing_report(report), report.to_dict(), ""


def narrowing_flow(
    root: Path,
    *,
    leg: str = "",
    top: int = 20,
    undeclared: bool = False,
    diff: bool = False,
    base: str = "main",
    replay: int = 0,
    as_json: bool = False,
    store: git.StateStore | None = None,
) -> tuple[list[str], str]:
    """Run the narrowing diagnostic and return ``(output_lines, error_reason)``."""
    lines, payload, why = narrowing_data(
        root,
        leg=leg,
        top=top,
        undeclared=undeclared,
        diff=diff,
        base=base,
        replay=replay,
        store=store,
    )
    if why:
        return [], why
    if as_json:
        return [json.dumps(payload, indent=1, sort_keys=True)], ""
    return lines, ""
