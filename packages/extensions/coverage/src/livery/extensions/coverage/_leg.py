"""The check leg's half of coverage: each suite's parts, left for the leg's write.

``plan`` computes the final `RunPlan` unit list requiring both a green
verdict and required ``coverage`` parts, so ``check`` executes every
unproved or missing-part unit once and records compact CBOR
``UnitResult.parts["coverage"]``. At the leg's end ``coverage.leg``
(`gather_leg`) combines spooled ``UnitResult.parts["coverage"]`` with
any workspace parts left by native measurers or reductions and writes
one compact CBOR bundle (`coverage.cbor`) for the leg's per-run ref.
"""

from __future__ import annotations

import gzip
import json
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

from livery import git
from livery.extensions.coverage._format import (
    DecodeCache,
    Part,
    PartError,
    decode,
    facts_text,
    stored,
)
from livery.extensions.coverage._record import _host_parts_op
from livery.footman import fail
from livery.workshop import WORKSPACE_TESTS, answer

if TYPE_CHECKING:
    from livery.extensions.coverage._record import Unit
    from livery.workshop import Package


#: The scope a leg's file names when the leg measured suites for their parts.
MEASURED = "measured"


class ScopeMarker(Protocol):
    """Structural protocol for a leg scope marker (`scope`, `packages`, `leg`)."""

    @property
    def scope(self) -> str: ...

    @property
    def packages(self) -> tuple[str, ...]: ...

    @property
    def leg(self) -> str: ...


@dataclass(frozen=True)
class CoverageUnit:
    """One coverage record unit: either a package suite or a single test item."""

    path: str
    owner: Package
    item: bool = False
    step: str = ""


def _scan_suite_test_items(suite: Package) -> tuple[str, ...]:
    """Fallback test-file discovery for synthetic suites without a mounted contract."""
    is_ws = suite.path == WORKSPACE_TESTS
    base = suite.directory if is_ws else (suite.directory / "tests")
    prefix = suite.path if is_ws else f"{suite.path}/tests"
    if not base.is_dir():
        return ()
    return tuple(
        sorted(
            f"{prefix}/{path.relative_to(base).as_posix()}"
            for path in base.rglob("*.py")
            if path.is_file()
            and (path.name.startswith("test_") or path.name.endswith("_test.py"))
        )
    )


def expand_units(
    root: Path, units: Sequence[Package], *, leg: str = ""
) -> tuple[CoverageUnit, ...]:
    """Expand ``selection = "on"`` suites into per-item units; keep others whole."""
    from livery.extensions.coverage._parts import native
    from livery.workshop import filter_test_files_for_leg

    needs_items = any(
        unit.test_selection == "on" and not native(unit) for unit in units
    )
    step_map: dict[str, dict[str, list[str]]] = {}
    if needs_items and (root / "workshop.toml").is_file():
        raw_map = _host_parts_op(root, "discover-units:test", {"leg": leg})
        if isinstance(raw_map, Mapping):
            step_map = {
                str(step_name): {
                    str(sp): [str(it) for it in items]
                    for sp, items in by_s.items()
                    if isinstance(items, list)
                }
                for step_name, by_s in raw_map.items()
                if isinstance(by_s, Mapping)
            }

    out: list[CoverageUnit] = []
    for unit in units:
        if unit.test_selection == "on" and not native(unit):
            discovered: list[tuple[str, str]] = []
            seen: set[str] = set()
            if step_map:
                for step_name, by_suite in sorted(step_map.items()):
                    for item in by_suite.get(unit.path, ()):
                        if item != unit.path and item not in seen:
                            seen.add(item)
                            discovered.append((item, step_name))
            else:
                for item in _scan_suite_test_items(unit):
                    if item not in seen:
                        seen.add(item)
                        discovered.append((item, "test.pytest"))
            if discovered:
                kept = (
                    set(
                        filter_test_files_for_leg(
                            root, unit, [item for item, _ in discovered], leg=leg
                        )[0]
                    )
                    if leg
                    else None
                )
                out.extend(
                    CoverageUnit(path=item, owner=unit, item=True, step=step_name)
                    for item, step_name in discovered
                    if kept is None or item in kept
                )
                continue
        out.append(CoverageUnit(path=unit.path, owner=unit))
    return tuple(out)


def suites_of(packages: tuple[Package, ...]) -> tuple[Package, ...]:
    """The measurable packages with a test directory or Cargo crate."""
    from livery.extensions.coverage._parts import (
        is_measurable_package,
        is_python_package,
        is_rust_package,
    )

    return tuple(
        package
        for package in packages
        if is_measurable_package(package)
        and (
            (package.directory / "tests").is_dir()
            or (
                is_rust_package(package)
                and not is_python_package(package)
                and (
                    (package.directory / "Cargo.toml").is_file()
                    or (package.directory / "crates").is_dir()
                )
            )
        )
    )


def units_of(root: Path, packages: tuple[Package, ...]) -> tuple[Package, ...]:
    """The recorded units: every package's suite, then the workspace's own tests."""
    return suites_of(packages) + own_tests(root)


def leg_units_of(
    root: Path, packages: tuple[Package, ...], *, leg: str = ""
) -> tuple[Package, ...]:
    """The recorded units targeting *leg* (or all units when *leg* is empty)."""
    suites = suites_of(packages)
    if not leg or not (root / "workshop.toml").is_file():
        return suites + own_tests(root)
    resp = _host_parts_op(
        root,
        "leg-suites",
        {
            "leg": leg,
            "suites": [p.path for p in suites],
            "include_test_routes": True,
        },
    )
    if not isinstance(resp, Mapping):
        return suites + own_tests(root)
    kept_set = {str(p) for p in (resp.get("kept") or ())}
    kept = tuple(p for p in suites if p.path in kept_set)
    own = own_tests(root) if bool(resp.get("suite_runs_on_leg", True)) else ()
    return kept + own


def own_tests(root: Path) -> tuple[Package, ...]:
    """The workspace's own tests, as a unit a test step runs; none otherwise."""
    from livery.workshop import workspace_suite

    unit = workspace_suite(root)
    if unit is None:
        return ()
    if not (root / "workshop.toml").is_file():
        return (unit,) if unit.extensions else ()
    resp = _host_parts_op(
        root,
        "leg-suites",
        {"leg": "", "suites": [], "include_test_routes": True},
    )
    if isinstance(resp, Mapping) and WORKSPACE_TESTS in {
        str(x) for x in (resp.get("own_tests") or ())
    }:
        return (unit,)
    return ()


def suites_that_ran(
    marker: ScopeMarker, root: Path, packages: tuple[Package, ...]
) -> tuple[Package, ...]:
    """The units the leg ran, by its scope marker and its shard's record."""
    scope = marker.scope
    leg = marker.leg
    if scope == "full":
        return on_this_shard(root, leg_units_of(root, packages, leg=leg))
    if scope in ("affected", MEASURED):
        named = set(marker.packages)
        leg_units = leg_units_of(root, packages, leg=leg)
        ran = tuple(
            unit
            for unit in leg_units
            if unit.path in named or unit.path == WORKSPACE_TESTS
        )
        return on_this_shard(root, ran)
    return ()


def _sharded_native_suite(root: Path, unit: Package) -> bool:
    """Whether *unit* is a pure-Rust suite partitioned across shards by ``nextest``."""
    from livery.extensions.coverage._parts import is_python_package, is_rust_package
    from livery.workshop import contributions_for

    return (
        is_rust_package(unit)
        and not is_python_package(unit)
        and (root / "workshop.toml").is_file()
        and "nextest" in contributions_for("coverage", root)
    )


def on_this_shard_units(
    root: Path, units: tuple[CoverageUnit, ...]
) -> tuple[CoverageUnit, ...]:
    """*units* less those that did not run on this shard; all on one shard of one."""
    resp = _host_parts_op(root, "shard-info")
    if isinstance(resp, Mapping) and resp.get("error"):
        why = str(resp["error"])
        fail(
            f"coverage: {why}; a sharded leg's parts are judged by the test files"
            " its shard ran, and this leg's record does not read"
        )
    rec = resp.get("record") if isinstance(resp, Mapping) else None
    if not isinstance(rec, Mapping):
        return units
    shard_tbl = rec.get("shard")
    shard_cnt = int(shard_tbl.get("count", 1)) if isinstance(shard_tbl, Mapping) else 1
    if shard_cnt == 1:
        return units
    shard_first = (
        bool(shard_tbl.get("first", False)) if isinstance(shard_tbl, Mapping) else False
    )
    partitioned = {str(s) for s in (rec.get("suites") or ())}
    raw_items = tuple(str(x) for x in (rec.get("items") or ()))
    item_set = set(raw_items)
    return tuple(
        unit
        for unit in units
        if (
            (
                unit.path in item_set
                if unit.item
                else any(_of_unit(unit.owner, name) for name in raw_items)
            )
            if unit.owner.path in partitioned
            else (shard_first or _sharded_native_suite(root, unit.owner))
        )
    )


def on_this_shard(root: Path, units: tuple[Package, ...]) -> tuple[Package, ...]:
    """*units* less those that did not run on this shard; all on one shard of one."""
    kept = on_this_shard_units(root, tuple(CoverageUnit(u.path, u) for u in units))
    return tuple(unit.owner for unit in kept)


def _of_unit(unit: Package, name: str) -> bool:
    """Whether the test file *name*, root-relative, is one of *unit*'s own tests."""
    base = unit.path if unit.path == WORKSPACE_TESTS else f"{unit.path}/tests"
    return name.startswith(f"{base}/")


def request(packages: tuple[Package, ...], unit: Package) -> dict[str, Any]:
    """What a reduction is asked for *unit*: its tests' contexts and its closure."""
    from livery.extensions.coverage._record import closure

    if unit.path == WORKSPACE_TESTS:
        return {"unit": unit.path, "tests": f"{unit.path}/"}
    return {
        "unit": unit.path,
        "tests": f"{unit.path}/tests/",
        "within": [f"{member.path}/" for member in closure(packages, unit)],
    }


def request_for(packages: tuple[Package, ...], unit: CoverageUnit) -> dict[str, Any]:
    """What a reduction is asked for *unit* (package suite or single test item)."""
    if not unit.item:
        return request(packages, unit.owner)
    from livery.extensions.coverage._record import closure

    req: dict[str, Any] = {"unit": unit.path, "tests": f"{unit.path}::"}
    if unit.owner.path != WORKSPACE_TESTS:
        req["within"] = [f"{member.path}/" for member in closure(packages, unit.owner)]
    return req


def _has_recorded_tests(parts: Sequence[Mapping[str, Any]]) -> bool:
    """Whether any part in *parts* carries recorded test contexts or ``reached``."""
    for part in parts:
        if part.get("contexts"):
            return True
        entries: Mapping[str, Any] = part.get("files") or {}
        for entry in entries.values():
            if isinstance(entry, dict) and "reached" in entry:
                return True
    return False


def sizes(
    unit: Unit,
    *,
    facts_sizes: MutableMapping[str, tuple[int, int]] | None = None,
) -> tuple[int, int, int, int, int, int]:
    """*unit* as a record stores it: its row's bytes, the tests' share, its facts'."""
    row = json.dumps(list(unit.parts), sort_keys=True).encode("utf-8")
    packed = _gzipped(row)
    if _has_recorded_tests(unit.parts):
        bare = json.dumps(
            [_without_tests(part) for part in unit.parts], sort_keys=True
        ).encode("utf-8")
        tests_raw = len(row) - len(bare)
        tests_packed = max(0, packed - _gzipped(bare))
    else:
        tests_raw = 0
        tests_packed = 0
    cache: MutableMapping[str, tuple[int, int]] = (
        facts_sizes if facts_sizes is not None else {}
    )
    facts_raw = 0
    facts_packed = 0
    for name in unit.named:
        if name not in unit.facts:
            continue
        cached = cache.get(name)
        if cached is None:
            blob = facts_text(unit.facts[name]).encode("utf-8")
            cached = (len(blob), _gzipped(blob))
            cache[name] = cached
        facts_raw += cached[0]
        facts_packed += cached[1]
    return (
        len(row),
        packed,
        tests_raw,
        tests_packed,
        facts_raw,
        facts_packed,
    )


def _without_tests(part: Mapping[str, Any]) -> dict[str, Any]:
    """*part*, as a row holds it, without the tests that reached each line."""
    files: object = part.get("files")
    held = cast("dict[str, Any]", files) if isinstance(files, dict) else {}
    return {
        **part,
        "contexts": [],
        "files": {
            name: {
                key: value
                for key, value in cast("dict[str, Any]", entry).items()
                if key != "reached"
            }
            if isinstance(entry, dict)
            else entry
            for name, entry in held.items()
        },
    }


def _gzipped(content: bytes) -> int:
    """How many bytes *content* takes gzipped at zlib's default level."""
    return len(gzip.compress(content, compresslevel=6, mtime=0))


def shown_sizes(
    unit: Unit,
    *,
    facts_sizes: MutableMapping[str, tuple[int, int]] | None = None,
) -> str:
    """*unit*'s size as a line shows it: what ran, its fixed facts, the tests' share."""
    row, packed, tests, tests_packed, facts, facts_packed = sizes(
        unit, facts_sizes=facts_sizes
    )
    share = (
        f"; the tests that reached each line take {shown_size(tests)} raw,"
        f" {shown_size(tests_packed)} gzipped of what ran"
        if tests
        else ""
    )
    return (
        f"{shown_size(row)} raw, {shown_size(packed)} gzipped, and its fixed facts"
        f" {shown_size(facts)} raw, {shown_size(facts_packed)} gzipped{share}"
    )


def shown_size(count: int) -> str:
    """*count* bytes as a line shows them: ``1.3 MB``, ``412.0 KB``."""
    kilobytes = f"{count / 1_000:.1f}"
    if float(kilobytes) >= 1_000:
        return f"{count / 1_000_000:.1f} MB"
    return f"{kilobytes} KB"


def _leave_leg(
    root: Path,
    marker: ScopeMarker,
    units: dict[str, Unit],
    *,
    item_keys: Mapping[str, str] | None = None,
) -> None:
    """Leave the leg's scope and *units* as compact CBOR; red when it cannot."""
    from livery.extensions.coverage._record import leave_run, unit_fields, units_facts
    from livery.workshop import ci_run

    run = ci_run()
    leg = marker.leg
    if run is None:
        print(
            f"  coverage store: {len(units)} unit(s) measured; outside CI nothing"
            " is stored"
        )
        return
    extra: dict[str, Any] = {"item_keys": item_keys} if item_keys else {}
    why = leave_run(
        root,
        run,
        leg=leg,
        scope=marker.scope,
        packages=marker.packages,
        units=units,
        **extra,
    )
    if why:
        fail(
            f"the leg's parts could not be left for its per-run ref ({why}): a"
            " leg that measured a suite and cannot store its parts is red, never"
            " a smaller union"
        )
    whole = json.dumps(
        {
            "units": [unit_fields(unit) for unit in units.values()],
            "facts": units_facts(units.values()),
        },
        sort_keys=True,
    ).encode("utf-8")
    print(
        f"  coverage store: {len(units)} unit(s) for the run's ref of"
        f" {leg or 'an unlabelled leg'} ({marker.scope}),"
        f" {shown_size(len(whole))} raw, {shown_size(_gzipped(whole))} gzipped"
    )
    facts_sizes: dict[str, tuple[int, int]] = {}
    for path, unit in units.items():
        print(
            f"  coverage store: {path} stored for closure {unit.closure[:12]} on"
            f" {leg} ({len(unit.files)} files,"
            f" {shown_sizes(unit, facts_sizes=facts_sizes)})"
        )


def _left_parts(root: Path) -> list[Part]:
    """The parts the measurers left in the workspace; one off the format is red."""
    from livery.extensions.coverage._parts import part_files, read_part

    found: list[Part] = []
    for path in part_files(root):
        try:
            found.append(read_part(path, root))
        except PartError as error:
            fail(f"coverage: {error}")
    return found


def _reduced_parts(
    root: Path, packages: tuple[Package, ...], units: Sequence[CoverageUnit]
) -> list[Part]:
    """The parts the listed reductions make of the leg's data, for *units*."""
    from livery.extensions.coverage._parts import MEASURERS, reduced

    if not units:
        return []
    asked = [request_for(packages, unit) for unit in units]
    found: list[Part] = []
    for name, reduction in sorted(answer(root, MEASURERS).items()):
        source = f"the {name} reduction of this leg's data"
        raw = reduced(partial(reduction.leg, root, asked), source)
        if len(raw) != len(asked):
            fail(
                f"coverage: {source} returned {len(raw)} part(s) for {len(asked)}"
                " suite(s); it returns one part per suite"
            )
        decode_cache = DecodeCache()
        for unit, item in zip(units, raw, strict=True):
            try:
                part = decode(
                    item,
                    source=f"the {name} reduction of {unit.path}",
                    cache=decode_cache,
                )
            except PartError as error:
                fail(f"coverage: {error}")
            if part.unit != unit.path:
                fail(
                    f"coverage: {source} answered a part of {part.unit} for"
                    f" {unit.path}; it answers one part per suite, in the order"
                    " asked"
                )
            found.append(part)
    return found


def _within(part: Part, packages: tuple[Package, ...], unit: Package) -> Part:
    """*part* with the files of *unit*'s closure alone."""
    from livery.extensions.coverage._record import in_closure

    files = {
        name: entry
        for name, entry in part.files.items()
        if in_closure(packages, unit, name)
    }
    return Part(part.unit, part.measurer, files, part.contexts)


def _stored_unit(
    parts: Sequence[Part],
    path: str,
    closure: str,
    run: str,
    sha: str,
    *,
    facts_cache: MutableMapping[tuple[Any, ...], tuple[str, dict[str, Any]]]
    | None = None,
) -> Unit:
    """The unit at *path* holding *parts* in the stored form, with their facts."""
    from livery.extensions.coverage._record import Unit

    held: list[dict[str, Any]] = []
    facts: dict[str, Any] = {}
    for part in parts:
        kept, named = stored(part, facts_cache=facts_cache)
        held.append(kept)
        facts.update(named)
    return Unit(path, closure, run, sha, tuple(held), facts)


def _spooled_engine_units(
    root: Path,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Read spooled compact CBOR ``UnitResult.parts['coverage']`` if present."""
    raw = _host_parts_op(root, "spooled-leg:coverage")
    if not isinstance(raw, Mapping):
        return {}, {}
    raw_units = raw.get("units")
    raw_facts = raw.get("facts")
    units = (
        {
            str(k): dict(v)
            for k, v in raw_units.items()
            if isinstance(v, Mapping) and isinstance(v.get("parts"), list)
        }
        if isinstance(raw_units, Mapping)
        else {}
    )
    facts = dict(raw_facts) if isinstance(raw_facts, Mapping) else {}
    return units, facts


def gather_leg(
    root: Path,
    packages: tuple[Package, ...],
    *,
    marker: ScopeMarker | None = None,
) -> None:
    """Gather the parts of every suite the leg ran and leave them for its write."""
    from livery.extensions.coverage._parts import native
    from livery.extensions.coverage._record import (
        EXTENSION,
        Unit,
        closure_id,
        unit_keys,
    )
    from livery.workshop import ci_run, leg_scope

    marker = leg_scope(root) if marker is None else marker
    scope = marker.scope
    run = ci_run()
    active_leg = marker.leg or (run.leg if run is not None else "")
    ran_resp = _host_parts_op(root, "ran-items")
    ran_map: dict[str, str] = {}
    skipped_map: dict[str, str] = {}
    if isinstance(ran_resp, Mapping):
        raw_ran = ran_resp.get("ran")
        if isinstance(raw_ran, Mapping):
            ran_map = {str(k): str(v) for k, v in raw_ran.items()}
        raw_skip = ran_resp.get("skipped")
        if isinstance(raw_skip, Mapping):
            skipped_map = {str(k): str(v) for k, v in raw_skip.items()}

    item_paths = (
        {
            unit.path
            for unit in expand_units(
                root, leg_units_of(root, packages, leg=active_leg), leg=active_leg
            )
            if unit.item
        }
        if skipped_map
        else set()
    )
    item_keys: dict[str, str] = {
        k: v for k, v in skipped_map.items() if v or k not in item_paths
    }
    if scope == "full":
        base_suites = leg_units_of(root, packages, leg=active_leg)
    elif scope in ("affected", MEASURED):
        named = set(marker.packages)
        base_suites = tuple(
            unit
            for unit in leg_units_of(root, packages, leg=active_leg)
            if unit.path in named or unit.path == WORKSPACE_TESTS
        )
    else:
        base_suites = ()
    expanded = (
        on_this_shard_units(root, expand_units(root, base_suites, leg=active_leg))
        if base_suites
        else ()
    )
    if not expanded:
        print(f"  coverage: the gate ran {scope!r}; no suite ran, nothing to gather")
        _leave_leg(root, marker, {}, item_keys=item_keys)
        return
    ran = tuple(
        unit
        for unit in expanded
        if not (unit.path in skipped_map and unit.path not in ran_map)
    )
    if not ran:
        print(
            f"  coverage: the gate ran {scope!r}; every item was proved, nothing to"
            " gather"
        )
        _leave_leg(root, marker, {}, item_keys=item_keys)
        return
    if not packages:
        print(
            "  coverage: the workspace has no packages to measure; its own"
            " tests ran unmetered"
        )
        empty: dict[str, Unit] = {}
        if run is not None:
            empty_keys = unit_keys(root, (), [u.owner for u in ran])
            for unit in ran:
                empty[unit.path] = Unit(
                    unit.path,
                    empty_keys[unit.path],
                    run.run_id,
                    git.head_sha(root),
                )
        _leave_leg(root, marker, empty)
        return

    spooled_units, spooled_facts = _spooled_engine_units(root)
    unspooled = [unit for unit in ran if unit.path not in spooled_units]

    by_unit: dict[str, list[Part]] = {}
    if unspooled:
        left = _left_parts(root)
        unspooled_py = [unit for unit in unspooled if not native(unit.owner)]
        reduced = _reduced_parts(root, packages, unspooled_py) if unspooled_py else []
        for part in (*left, *reduced):
            by_unit.setdefault(part.unit, []).append(part)

    has_any_part = any(
        unit.path in spooled_units or bool(by_unit.get(unit.path)) for unit in ran
    )
    if not has_any_part:
        fail(
            f"this leg ran {scope!r} and no measurer left a part of any suite it"
            f" ran: nothing was measured. A measurer leaves its parts while"
            f" {EXTENSION} is listed and it measures for {EXTENSION}, so a leg"
            " that ran its suites and left none ran no measured suite, and there"
            " is nothing to union."
        )
    measured: dict[str, Unit] = {}
    pkg_units = [unit.owner for unit in ran if not unit.item]
    keys = (
        unit_keys(root, packages, pkg_units) if (run is not None and pkg_units) else {}
    )
    owner_closures: dict[str, str] = {}
    stored_facts_cache: dict[tuple[Any, ...], tuple[str, dict[str, Any]]] = {}
    desk_facts_sizes: dict[str, tuple[int, int]] = {}
    head_sha = git.head_sha(root) if run is not None else ""
    for unit in ran:
        if unit.path in spooled_units:
            sp_entry = spooled_units[unit.path]
            raw_parts = tuple(
                dict(p) for p in (sp_entry.get("parts") or ()) if isinstance(p, Mapping)
            )
            if run is None:
                found_sp = Unit(unit.path, "", "", "", raw_parts, spooled_facts)
                print(
                    f"  coverage store: {unit.path} measured ({len(found_sp.files)}"
                    f" files, {shown_sizes(found_sp, facts_sizes=desk_facts_sizes)});"
                    " outside CI nothing is stored"
                )
                continue
            if unit.item:
                key = ran_map.get(unit.path) or str(sp_entry.get("closure") or "")
                if not key or key == "unkeyed":
                    owner_path = unit.owner.path
                    if owner_path not in owner_closures:
                        owner_closures[owner_path] = closure_id(
                            root, packages, unit.owner
                        )
                    key = owner_closures[owner_path]
                item_keys[unit.path] = key
            else:
                key = keys[unit.path]
            measured[unit.path] = Unit(
                unit.path,
                key,
                run.run_id,
                head_sha,
                raw_parts,
                spooled_facts,
            )
            continue

        parts = by_unit.get(unit.path)
        if not parts:
            print(
                f"  coverage store: {unit.path} ran without a measurement; nothing"
                " to store for it"
            )
            continue
        held = [_within(part, packages, unit.owner) for part in parts]
        if run is None:
            found = _stored_unit(
                held, unit.path, "", "", "", facts_cache=stored_facts_cache
            )
            print(
                f"  coverage store: {unit.path} measured ({len(found.files)} files,"
                f" {shown_sizes(found, facts_sizes=desk_facts_sizes)});"
                " outside CI nothing is stored"
            )
            continue
        if unit.item:
            key = ran_map.get(unit.path) or ""
            if not key:
                owner_path = unit.owner.path
                if owner_path not in owner_closures:
                    owner_closures[owner_path] = closure_id(root, packages, unit.owner)
                key = owner_closures[owner_path]
            item_keys[unit.path] = key
        else:
            key = keys[unit.path]
        measured[unit.path] = _stored_unit(
            held,
            unit.path,
            key,
            run.run_id,
            head_sha,
            facts_cache=stored_facts_cache,
        )
    if run is not None:
        _leave_leg(root, marker, measured, item_keys=item_keys)
