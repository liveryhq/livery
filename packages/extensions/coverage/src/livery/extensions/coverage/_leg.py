"""The check leg's half of coverage: each suite's parts, left for the leg's write.

A check leg's tests run measured. At the leg's end the coverage
extension's entry, ``coverage.leg``, first runs the suites no record
can supply at their current closure, when the gate ran narrowed or
skipped (`top_up`). Then it gathers the parts of every suite the leg
ran (`gather_leg`): the parts a native suite's measurer left in the
workspace, and the parts the listed reductions make of the data the
run left, once for each suite, each holding the files of the suite's
closure. It leaves them in the line format's stored form, with the
fixed facts they name and the scope the leg measured, for the leg's
one write, which puts them on the leg's per-run ref beside its timing
row, and it prints each suite's size as a record stores it, what ran
and its fixed facts, raw and gzipped, with the share of what ran that
names the tests that reached each line.
"""

from __future__ import annotations

import gzip
import json
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from livery import git
from livery.extensions.coverage._format import (
    DecodeCache,
    Part,
    PartError,
    decode,
    facts_text,
    stored,
)
from livery.extensions.coverage._record import recorded as _DEFAULT_RECORDED
from livery.footman import fail
from livery.workshop import WORKSPACE_TESTS

if TYPE_CHECKING:
    from livery.extensions.coverage._record import Record, Unit
    from livery.workshop import LegScope, Package, RunContext


#: The scope a leg's file names when the gate proved the tree or
#: judged nothing, and the leg then ran the named suites for their
#: parts alone: no record held them at their current closure.
MEASURED = "measured"


@dataclass(frozen=True)
class CoverageUnit:
    """One coverage record unit: either a package suite or a single test item."""

    path: str
    owner: Package
    item: bool = False
    step: str = ""


def expand_units(
    root: Path, units: Sequence[Package], *, leg: str = ""
) -> tuple[CoverageUnit, ...]:
    """Expand ``selection = "on"`` suites into per-item units; keep others whole."""
    from livery.extensions.coverage._parts import native
    from livery.workshop import TEST_ITEMS, answer, filter_test_files_for_leg

    needs_items = any(
        unit.test_selection == "on" and not native(unit) for unit in units
    )
    listers = answer(root, TEST_ITEMS) if needs_items else {}
    out: list[CoverageUnit] = []
    for unit in units:
        if unit.test_selection == "on" and not native(unit) and listers:
            discovered: list[tuple[str, str]] = []
            seen: set[str] = set()
            for step_name, lister in sorted(listers.items()):
                for item in lister(unit):
                    if item not in seen:
                        seen.add(item)
                        discovered.append((item, step_name))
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
    """The recorded units: every package's suite, then the workspace's own tests.

    The workspace's own tests are a unit while a test step runs them
    (`own_tests`).
    """
    return suites_of(packages) + own_tests(root)


def leg_units_of(
    root: Path, packages: tuple[Package, ...], *, leg: str = ""
) -> tuple[Package, ...]:
    """The recorded units targeting *leg* (or all units when *leg* is empty)."""
    from livery.workshop import filter_packages_for_leg, suite_runs_on_leg

    suites = suites_of(packages)
    if not leg:
        return suites + own_tests(root)
    kept = filter_packages_for_leg(root, suites, leg=leg, include_test_routes=True)
    own = own_tests(root) if suite_runs_on_leg(root, leg=leg) else ()
    return kept + own


def own_tests(root: Path) -> tuple[Package, ...]:
    """The workspace's own tests, as a unit a test step runs; none otherwise.

    The unit ([livery.workshop.workspace_suite][]) holds the root's
    set, and a test step runs it while that set holds an extension the
    step names ([livery.workshop.tested][]), the rule the test step
    itself asks ([livery.workshop.scoped_suite][]). A root whose set
    holds no such extension runs none of its own tests, so no leg
    leaves a part for them and no record holds them.
    """
    from livery.workshop import tested, workspace_suite

    unit = workspace_suite(root)
    return tested((unit,)) if unit is not None else ()


def suites_that_ran(
    marker: LegScope, root: Path, packages: tuple[Package, ...]
) -> tuple[Package, ...]:
    """The units the leg ran, by its scope marker and its shard's record.

    Every suite after a full gate, the named packages' suites after a
    narrowed or a measured one, none after a skip; the workspace's
    own tests whenever any suite ran and a test step runs them
    (`own_tests`), since every leg that runs a suite runs them then.
    On a shard of a sharded leg, those among them with a test file in
    the shard's share (`on_this_shard`). The marker decides, never the
    data's contexts: a suite whose tests reach no line that collection
    had not already reached leaves no context of its own under a
    first-hit tracer, and still ran.
    """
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
    from livery.workshop import read_shard

    record, why = read_shard(root)
    if why:
        fail(
            f"coverage: {why}; a sharded leg's parts are judged by the test files"
            " its shard ran, and this leg's record does not read"
        )
    if record is None or record.shard.count == 1:
        return units
    partitioned = set(record.suites)
    item_set = set(record.items)
    return tuple(
        unit
        for unit in units
        if (
            (
                unit.path in item_set
                if unit.item
                else any(_of_unit(unit.owner, name) for name in record.items)
            )
            if unit.owner.path in partitioned
            else (record.shard.first or _sharded_native_suite(root, unit.owner))
        )
    )


def on_this_shard(root: Path, units: tuple[Package, ...]) -> tuple[Package, ...]:
    """*units* less those that did not run on this shard; all on one shard of one.

    A sharded check leg's test step runs each suite's share of its test
    files and records them as the items it ran, with the suites it
    partitioned ([livery.workshop.read_shard][]). A suite the record
    names ran here where a file of it is among the items; one with no
    file among them ran on another shard, whose parts the gate job
    folds in before the union reads. Pure-Rust suites measured by
    ``nextest`` run partitioned across every shard, so every shard
    expects their parts; other unpartitioned native suites run whole
    on the first shard, so the first shard expects their parts and
    every other shard does not. Without a record, or on one shard of
    one, every unit ran whole here.

    Raises:
        Failed: When the record does not read, naming why: a sharded
            leg's parts are judged by the files its shard ran.
    """
    kept = on_this_shard_units(root, tuple(CoverageUnit(u.path, u) for u in units))
    return tuple(unit.owner for unit in kept)


def _of_unit(unit: Package, name: str) -> bool:
    """Whether the test file *name*, root-relative, is one of *unit*'s own tests."""
    base = unit.path if unit.path == WORKSPACE_TESTS else f"{unit.path}/tests"
    return name.startswith(f"{base}/")


def request(packages: tuple[Package, ...], unit: Package) -> dict[str, Any]:
    """What a reduction is asked for *unit*: its tests' contexts and its closure.

    A package's own tests are the node ids under its ``tests/``
    directory, as the pytest extension's plugin names each test's
    context; the workspace's own tests are every node id under
    ``tests/``, and their closure is every file.
    """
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
    """*unit* as a record stores it: its row's bytes, the tests' share, its facts'.

    Each raw, then gzipped at zlib's default level, the level git
    stores an object at: the row; what the tests that reached each
    line add to it, the row's size less its size without its parts'
    contexts and each file's ``reached``; and the fixed facts, one
    file each as the record keeps them.
    """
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
    """*count* bytes as a line shows them: ``1.3 MB``, ``412.0 KB``.

    The unit is chosen on the rounded figure, so a size that rounds to
    a thousand kilobytes shows as ``1.0 MB``.
    """
    kilobytes = f"{count / 1_000:.1f}"
    if float(kilobytes) >= 1_000:
        return f"{count / 1_000_000:.1f} MB"
    return f"{kilobytes} KB"


def _leave_leg(
    root: Path,
    marker: LegScope,
    units: dict[str, Unit],
    *,
    item_keys: Mapping[str, str] | None = None,
) -> None:
    """Leave the leg's scope and *units* for its one write; red when it cannot.

    Outside CI nothing is left and the line says so. Inside CI a leg
    that cannot leave its parts is red: the union would otherwise lack
    a suite, and a smaller union never passes. The file goes to the
    leg's spool ([livery.workshop.leave_leg_file][]), and the leg's
    last entry, ``ci.leg``, puts it on its per-run ref beside its
    timing row. The lines name the size as
    stored, raw and gzipped: the leg's whole file, its fixed facts each
    once, then each unit's row and the fixed facts it names.
    """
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
    """The parts the measurers left in the workspace; one off the format is red.

    A part a measurer wrote is the leg's measurement of a suite: one
    that does not read is red, naming its file and the key at fault,
    since leaving it out would store a suite without its lines.
    """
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
    """The parts the listed reductions make of the leg's data, for *units*.

    Each reduction is asked once, for every unit at once, and answers
    one part per unit, in the order asked; a reduction that refuses,
    that answers another number of parts or another unit's part, or
    whose part is off the format, is red by name.
    """
    from livery.extensions.coverage._parts import MEASURERS, reduced
    from livery.workshop import answer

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


def gather_leg(
    root: Path,
    packages: tuple[Package, ...],
    *,
    marker: LegScope | None = None,
) -> None:
    """Gather the parts of every suite the leg ran and leave them for its write.

    The parts are the ones a native suite's measurer left in the
    workspace and the ones the listed reductions make of the data the
    run left, asked for every other suite the leg ran; each suite's
    parts hold the files of its closure, and they ride the leg's
    per-run ref under the suite's closure identity, with the scope the
    leg measured, its size printed raw and gzipped. *marker* is the
    scope the leg measured, the gate's own marker when absent. A leg
    whose gate skipped (a tree already proved, or nothing affected)
    ran no suite, says so, and leaves its scope alone, so the union
    knows the leg skipped rather than died. A workspace with no
    packages (a project just born) runs its own tests unmetered, and
    they reach no package source; that leg leaves its units with no
    parts, so the union finds what the leg ran. A suite that ran and
    has no part is named and left out, and the union names it again;
    a leg whose suites ran and has no part of any is red, since nothing
    was measured. Only a CI run leaves the parts.
    """
    from livery.extensions.coverage._parts import native
    from livery.extensions.coverage._record import Unit, closure_id, unit_keys
    from livery.workshop import ci_run, leg_scope, read_ran_items

    marker = leg_scope(root) if marker is None else marker
    scope = marker.scope
    run = ci_run()
    active_leg = marker.leg or (run.leg if run is not None else "")
    ran_state = read_ran_items(root)
    item_paths = (
        {
            unit.path
            for unit in expand_units(
                root, leg_units_of(root, packages, leg=active_leg), leg=active_leg
            )
            if unit.item
        }
        if ran_state.skipped
        else set()
    )
    item_keys: dict[str, str] = {
        k: v for k, v in ran_state.skipped.items() if v or k not in item_paths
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
        if not (unit.path in ran_state.skipped and unit.path not in ran_state.ran)
    )
    if not ran:
        print(
            f"  coverage: the gate ran {scope!r}; every item was proved, nothing to"
            " gather"
        )
        _leave_leg(root, marker, {}, item_keys=item_keys)
        return
    if not packages:
        # The workspace's own tests ran, unmetered, and reached no
        # package source: each unit the leg ran is left with no parts,
        # so the union finds what ran and judges nothing.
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
    by_unit: dict[str, list[Part]] = {}
    left = _left_parts(root)
    reduced = _reduced_parts(
        root, packages, [unit for unit in ran if not native(unit.owner)]
    )
    for part in (*left, *reduced):
        by_unit.setdefault(part.unit, []).append(part)
    if not any(by_unit.get(unit.path) for unit in ran):
        fail(
            f"this leg ran {scope!r} and no measurer left a part of any suite it"
            " ran: nothing was measured. A measurer leaves its parts while"
            " coverage is listed and it measures for coverage, so a leg that ran"
            " its suites and left none ran no measured suite, and there is"
            " nothing to union."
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
            key = ran_state.ran.get(unit.path) or ""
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


def _shard_bound(root: Path, run: RunContext) -> datetime | None:
    """Return ``checkout_time(root)`` on sharded legs so shards share one snapshot."""
    from livery.workshop import checkout_time

    if run.shard.count <= 1:
        return None
    try:
        return checkout_time(root)
    except git.GitError:
        return None


def _load_records(
    root: Path, run: RunContext, bases: tuple[str, ...]
) -> dict[str, Record]:
    """Load *bases*'s coverage records on *run*'s leg without parsing facts blobs."""
    from livery.extensions.coverage import _record

    bound = _shard_bound(root, run)
    unpatched = _record.recorded is _DEFAULT_RECORDED
    out: dict[str, Record] = {}
    for base in bases:
        kwargs: dict[str, Any] = {"leg": run.leg, "base": base}
        if bound is not None:
            kwargs["before"] = bound
        if unpatched:
            kwargs["load_facts"] = False
        out[base] = _record.recorded(root, **kwargs)
    return out


def _missing_states(
    held: Mapping[str, Record], bases: tuple[str, ...], path: str, key: str
) -> list[str] | None:
    """None when a record in *bases* holds *path* at *key*; else each base's state."""
    states: list[str] = []
    for base in bases:
        record = held[base]
        if record.failed:
            states.append(f"{base}'s record could not be read ({record.reason})")
            continue
        row = record.units.get(path)
        if row is not None and row.closure == key:
            return None
        states.append(
            f"{base}'s record holds it at closure {row.closure[:12]}, not {key[:12]}"
            if row is not None
            else f"{base}'s record holds no measurement of it"
        )
    return states


def _unrecorded_items(
    root: Path,
    run: RunContext,
    items: Sequence[CoverageUnit],
    *,
    bases: tuple[str, ...],
    known_keys: Mapping[str, str],
    held: Mapping[str, Record],
    packages: tuple[Package, ...] = (),
    planning: bool = False,
    quiet: bool = False,
) -> tuple[list[CoverageUnit], dict[str, str]]:
    """Of item *items*, return ``(missing, carried_keys)`` against *held* records.

    Decides reuse strictly from the unified item validity key resolved from
    bounded ``proved/<base>/<leg>`` records via [livery.workshop.proved_item_keys][],
    using the same ``checkout_time`` bound on sharded legs as `_load_records`.
    """
    from livery.workshop import proved_item_keys

    resolved: dict[str, str] = {k: v for k, v in known_keys.items() if v}
    to_query: dict[str, list[str]] = {}
    for unit in items:
        if unit.path not in resolved:
            to_query.setdefault(unit.step, []).append(unit.path)
    if to_query:
        bound = _shard_bound(root, run)
        file_cache: dict[str, str] = {}
        dir_cache: dict[str, str] = {}
        for step_name, paths in sorted(to_query.items()):
            keys, _why = proved_item_keys(
                root,
                paths,
                step=step_name,
                run=run,
                bases=bases,
                before=bound,
                planning=planning,
                file_cache=file_cache,
                dir_cache=dir_cache,
                packages=packages or None,
            )
            resolved.update(keys)
    missing: list[CoverageUnit] = []
    carried: dict[str, str] = {}
    for unit in items:
        key = resolved.get(unit.path, "")
        states: list[str] | None = None
        if key:
            states = _missing_states(held, bases, unit.path, key)
            if states is None:
                carried[unit.path] = key
                continue
        if not quiet:
            if states is not None:
                print(
                    f"  coverage store: {unit.path} runs, nothing to reuse (on this leg"
                    f" {', '.join(states)})"
                )
            else:
                print(
                    f"  coverage store: {unit.path} runs, nothing to reuse"
                    " (item is not proved)"
                )
        missing.append(unit)
    return missing, carried


def unrecorded(
    root: Path,
    run: RunContext,
    packages: tuple[Package, ...],
    units: tuple[Package, ...],
    *,
    bases: tuple[str, ...],
    quiet: bool = False,
) -> tuple[Package, ...]:
    """Of *units*, those no record in *bases* can supply on this leg; each says why.

    One read per record. A unit a record holds at its current closure
    identity is supplied, the branch's record asked before main's; a
    unit every record lacks or holds at another closure, an unreadable
    record, a leg without a label, or a closure git cannot identify
    runs the suite fresh and says why, so the union never lacks a
    suite and the records need no backfill.
    """
    from livery.extensions.coverage._record import closure_id
    from livery.workshop import proved_unit_keys

    if not units:
        return ()
    if not run.leg:
        if not quiet:
            for unit in units:
                print(
                    f"  coverage store: {unit.path} runs, nothing to reuse (this leg"
                    " has no label)"
                )
        return units
    held = _load_records(root, run, bases)
    proved_keys = proved_unit_keys(root, packages, [unit.path for unit in units])
    out: list[Package] = []
    for unit in units:
        try:
            key = proved_keys[unit.path] or closure_id(root, packages, unit)
        except git.GitError as error:
            if not quiet:
                print(
                    f"  coverage store: {unit.path} runs, nothing to reuse (its closure"
                    f" has no identity: {error})"
                )
            out.append(unit)
            continue
        states = _missing_states(held, bases, unit.path, key)
        if states is not None:
            if not quiet:
                print(
                    f"  coverage store: {unit.path} runs, nothing to reuse (on this leg"
                    f" {', '.join(states)})"
                )
            out.append(unit)
    return tuple(out)


def _batch_extra_bases(root: Path, run: RunContext) -> tuple[str, ...]:
    """Extra coverage record bases from `BatchProvenance` on ``livery-queue/*`` runs."""
    from livery.workshop import (
        QUEUE_BATCHES,
        is_queue_branch,
        read_batch_provenance,
        state_store,
    )

    if run.is_fork_pr:
        return ()
    branch = run.head_ref or run.ref.removeprefix("refs/heads/")
    if not is_queue_branch(branch):
        return ()
    with git.remote_snapshot(state_store(root), fetch=(QUEUE_BATCHES.name,)):
        prov, why = read_batch_provenance(root, branch)
    return prov.lookup_bases() if not why and prov is not None else ()


def with_unstored_suites(
    root: Path,
    run: RunContext,
    packages: tuple[Package, ...],
    subset: tuple[Package, ...],
) -> tuple[Package, ...]:
    """*subset* plus every suite no record can supply for this leg.

    A leg skips a suite only when its branch's record or main's holds
    the suite's parts at its current closure on this leg; the rest run
    fresh, and the line says why.
    """
    from livery.extensions.coverage._record import record_bases
    from livery.workshop import filter_packages_for_leg, is_queue_branch

    kept = {package.path for package in subset}
    leg_suites = (
        filter_packages_for_leg(
            root, suites_of(packages), leg=run.leg, include_test_routes=True
        )
        if run.leg
        else suites_of(packages)
    )
    skipped = tuple(package for package in leg_suites if package.path not in kept)
    branch = (
        ""
        if run.is_fork_pr
        else (
            run.head_ref
            or (run.ref.removeprefix("refs/heads/") if is_queue_branch(run.ref) else "")
        )
    )
    extra_bases = _batch_extra_bases(root, run)
    bases = record_bases(branch, extra_bases=extra_bases)
    extra = {
        unit.path for unit in unrecorded(root, run, packages, skipped, bases=bases)
    }
    if not extra:
        return subset
    # The workspace's own tests ride the subset as a unit of their own,
    # outside the packages, and stay in it.
    unit = tuple(package for package in subset if package.path == WORKSPACE_TESTS)
    return tuple(package for package in packages if package.path in kept | extra) + unit


def top_up(root: Path, packages: tuple[Package, ...], marker: LegScope) -> LegScope:
    """Run the suites or items no record can supply on this leg; the measured scope.

    Inside CI alone, after the gate: a full gate ran every package suite
    (checking any live-skipped test items for missing coverage parts),
    and a machine's run has no record to read. A narrowed gate
    (``affected``) ran the suites its marker names, and every other
    suite (plus any live-skipped item of a ran suite) is asked of the
    branch's record and main's; a gate that judged nothing (``nothing``)
    asks the same of every suite; a gate that skipped a proved tree
    (``verified``) asks it of every unit a listed test step runs, the
    workspace's own tests among them, the record of the branch the
    verified row names first. Missing units run through the test phase's
    steps ([livery.workshop.run_phase_over][]), measured, and the scope
    names them. A leg with nothing to run keeps its scope.
    """
    from livery.workshop import ci_run, read_ran_items, record_ran_items, state_store

    run = ci_run()
    scope = marker.scope
    if run is None or scope not in ("full", "affected", "nothing", "verified"):
        return marker
    from livery.extensions.coverage._record import record_bases, record_prefixes
    from livery.git import remote_snapshot
    from livery.workshop import is_queue_branch, tested

    ran_state = read_ran_items(root)
    named = set(marker.packages)
    queue_branch = (
        run.ref.removeprefix("refs/heads/")
        if not run.is_fork_pr and is_queue_branch(run.ref)
        else ""
    )
    active_leg = marker.leg or run.leg
    leg_units = leg_units_of(root, packages, leg=active_leg)
    if scope == "full":
        if not ran_state.skipped:
            return marker
        expanded = expand_units(root, leg_units, leg=active_leg)
        item_candidates = tuple(
            unit
            for unit in expanded
            if unit.item
            and unit.path in ran_state.skipped
            and unit.path not in ran_state.ran
        )
        if not item_candidates:
            return marker
        pkg_candidates: tuple[Package, ...] = ()
        branch = marker.branch or run.head_ref or queue_branch
    elif scope == "verified":
        expanded = expand_units(root, tested(leg_units), leg=active_leg)
        pkg_candidates = tuple(unit.owner for unit in expanded if not unit.item)
        item_candidates = tuple(unit for unit in expanded if unit.item)
        branch = _proving_branch(root)
    else:
        expanded = expand_units(root, leg_units, leg=active_leg)
        pkg_candidates = tuple(
            unit.owner
            for unit in expanded
            if not unit.item
            and (
                (unit.owner.path not in named and unit.owner.path != WORKSPACE_TESTS)
                or (unit.path in ran_state.skipped and unit.path not in ran_state.ran)
            )
        )
        item_candidates = tuple(
            unit
            for unit in expanded
            if unit.item
            and (
                unit.owner.path not in named
                or (unit.path in ran_state.skipped and unit.path not in ran_state.ran)
            )
        )
        branch = marker.branch or run.head_ref or queue_branch

    if not pkg_candidates and not item_candidates:
        return marker
    from livery.extensions.coverage._record import record_series
    from livery.workshop import platform_leg

    extra_bases = _batch_extra_bases(root, run)
    effective_branch = "" if run.is_fork_pr else branch
    bases = record_bases(effective_branch, extra_bases=extra_bases)
    if run.leg:
        leg_slug = git.slug(platform_leg(run.leg))
        part_fetches = tuple(record_series(run.leg, base).ref for base in bases)
        proved_fetches: tuple[str, ...] = (
            tuple(f"proved/{git.slug(base)}/{leg_slug}" for base in bases)
            if item_candidates
            else ()
        )
    else:
        part_fetches = record_prefixes(effective_branch, extra_bases=extra_bases)
        proved_fetches = (
            tuple(f"proved/{git.slug(base)}/" for base in bases)
            if item_candidates
            else ()
        )
    missing_pkgs: tuple[Package, ...] = ()
    missing_items: list[CoverageUnit] = []
    with remote_snapshot(
        state_store(root),
        fetch=(*proved_fetches, *part_fetches),
    ):
        missing_pkgs = unrecorded(root, run, packages, pkg_candidates, bases=bases)
        if item_candidates:
            if not run.leg:
                for unit in item_candidates:
                    print(
                        f"  coverage store: {unit.path} runs, nothing to reuse"
                        " (this leg has no label)"
                    )
                missing_items = list(item_candidates)
            else:
                held = _load_records(root, run, bases)
                missing_items, carried_keys = _unrecorded_items(
                    root,
                    run,
                    item_candidates,
                    bases=bases,
                    known_keys=ran_state.skipped,
                    held=held,
                    packages=packages,
                )
                if carried_keys:
                    record_ran_items(root, skipped=carried_keys)
    if not missing_pkgs and not missing_items:
        return marker
    from livery.workshop import run_phase_over

    tests_by_pkg: dict[str, list[str]] = {}
    for unit in missing_items:
        tests_by_pkg.setdefault(unit.owner.path, []).append(unit.path)
    missing_paths = {pkg.path for pkg in missing_pkgs} | set(tests_by_pkg)
    target_pkgs = tuple(pkg for pkg in packages if pkg.path in missing_paths) + tuple(
        unit for unit in own_tests(root) if unit.path in missing_paths
    )
    names = ", ".join(
        [*(pkg.path for pkg in missing_pkgs), *(unit.path for unit in missing_items)]
    )
    proved = "; the gate is proved" if scope == "verified" else ""
    print(f"  measuring: {names} run for their lines alone{proved}")
    # run_phase_over disables live per-item selection in-process via
    # without_item_selection() so missing coverage parts are not re-skipped.
    if missing_pkgs:
        record_ran_items(root, ran={pkg.path: "" for pkg in missing_pkgs})
    if tests_by_pkg:
        run_phase_over(
            "test",
            target_pkgs,
            tests={path: tuple(items) for path, items in tests_by_pkg.items()},
        )
    else:
        run_phase_over("test", target_pkgs)
    if scope == "full":
        return marker
    if scope == "affected":
        kept_paths = named | missing_paths
        ordered = tuple(pkg.path for pkg in packages if pkg.path in kept_paths) + tuple(
            unit.path for unit in own_tests(root) if unit.path in kept_paths
        )
        extra_named = tuple(sorted(named - set(ordered)))
        return replace(marker, packages=ordered + extra_named)
    return replace(
        marker, scope=MEASURED, packages=tuple(pkg.path for pkg in target_pkgs)
    )


def _proving_branch(root: Path) -> str:
    """The branch the verified row names for this checkout's tree; empty when none.

    An unreadable row, or a tree git cannot name, says why, and main's
    record alone is read.
    """
    from livery.workshop import verified_branch

    proving = verified_branch(root)
    if proving.reason:
        print(
            f"  coverage store: the verified row is unread ({proving.reason});"
            " main's record alone"
        )
    return proving.branch


def planned_top_up_items(
    root: Path,
    *,
    leg: str,
    suites: tuple[Package, ...],
    selected: frozenset[str],
    skipped_fingerprints: Mapping[str, str],
    scope: str,
    scope_packages: tuple[str, ...],
    run: RunContext | None,
    extra_bases: tuple[str, ...],
) -> tuple[str, ...]:
    """Return suites/items `top_up` will measure on *leg* beyond *selected*.

    Used by ``ci.plan`` via ``ci.leg.extra-items`` so a leg with uncached
    coverage work keeps both its shard count and its required tool subset.
    """
    from livery.extensions.coverage._record import record_bases
    from livery.workshop import is_queue_branch

    if run is None or not leg:
        return ()
    packages = tuple(suite for suite in suites if suite.path != WORKSPACE_TESTS)
    expanded = expand_units(root, leg_units_of(root, packages, leg=leg), leg=leg)
    named = set(scope_packages)
    pkg_candidates = (
        ()
        if scope == "full"
        else tuple(
            unit.owner
            for unit in expanded
            if not unit.item
            and unit.owner.path not in named
            and unit.owner.path != WORKSPACE_TESTS
        )
    )
    item_candidates = tuple(
        unit for unit in expanded if unit.item and unit.path not in selected
    )
    if not pkg_candidates and not item_candidates:
        return ()
    leg_run = replace(run, leg=leg)
    branch = (
        ""
        if leg_run.is_fork_pr
        else (
            leg_run.head_ref
            or (
                leg_run.ref.removeprefix("refs/heads/")
                if is_queue_branch(leg_run.ref)
                else ""
            )
        )
    )
    bases = record_bases(branch, extra_bases=extra_bases)
    missing_pkgs = (
        unrecorded(root, leg_run, packages, pkg_candidates, bases=bases, quiet=True)
        if pkg_candidates
        else ()
    )
    if item_candidates:
        held = _load_records(root, leg_run, bases)
        missing_items, _carried = _unrecorded_items(
            root,
            leg_run,
            item_candidates,
            bases=bases,
            known_keys=skipped_fingerprints,
            held=held,
            packages=packages,
            planning=True,
            quiet=True,
        )
    else:
        missing_items = []
    return (
        *(pkg.path for pkg in missing_pkgs),
        *(unit.path for unit in missing_items),
    )


def extra_items_providers(root: Path) -> dict[str, Callable[..., tuple[str, ...]]]:
    """Answer ``ci.leg.extra-items`` with `planned_top_up_items`."""
    from livery.extensions.coverage._record import EXTENSION

    del root
    return {EXTENSION: planned_top_up_items}
