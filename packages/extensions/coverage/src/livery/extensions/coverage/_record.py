"""The coverage record: main's and each branch's parts per leg, and the parts in flight.

Coverage stays global under the affected mode. A record holds, per
check leg, one row per unit (a package's test suite, or the
workspace's own tests): the unit's parts in the line format, one per
measurer that measured the suite, each holding the files of the
suite's closure it reached, and the identity of the closure it was
measured at. Main has a record, and so does every branch with a pull
request run, under the same family with the branch as the base part.
A check leg skips a suite when its branch's record or main's holds the
unit at the suite's current closure identity, and runs it otherwise. A
leg that ran a suite leaves the suite's parts, with the scope its gate
ran, for the leg's one write, which puts them on its per-run ref beside
its timing half; the run's gate job unions the per-run refs with the
rows it carries from the records, judges the floors on that union, and
writes the union back: a pull request's run onto its branch's record,
main's run onto main's, each replaced in place, the units that no
longer exist removed. A row a write replaces at another closure, or
removes, stays for a day under the moment it was kept and its
closure's name: a run whose leg skipped a suite on it, while another
run moved the record on, still unions it. At the merge main's run finds its
tree on the verified record, which names the branch, and copies the
branch's rows into main's without measuring; a squash of a stale
branch has another tree, and main pays the full gate. A unit neither
record holds is measured on the spot, never red.

The unit is the suite that ran, never the package covered: a suite
executes lines across packages (a dependant's tests run its
dependencies), so a unit's parts hold the files of the suite's closure
alone, the files whose identity the key names. A row keeps its parts in
the line format's stored form: what ran, each file's fixed facts named
by their own digest. The facts are files of their own beside the rows
(`FACTS`), each kept once however many rows, legs and writes name it,
and a write drops the facts no row names any more. A python suite's
row names the tests that reached each line, and its numbering of them
lives in the row: each write numbers them as the row it replaces did,
so a test keeps its index from run to run, a new test takes the next,
and a test that is gone keeps its index, reached by no line (the line
format's `numbering`). Two rows of a unit a run apart then keep a
line's set of tests byte for byte wherever the same tests reached it.
One run's writes append the same tests on every leg (`run_contexts`),
so a test has one index in its unit's rows on every leg, and the legs'
rows keep a line's set alike wherever the same tests reached it. Reach
for
`recorded` to read a record on a leg, `leave_run` to leave a leg's
parts for its write, `fold_leg` to fold the files a platform's shards
left into the platform leg's one, `run_legs` to read them in the gate
job, and `put_record` to write the record. A read of a record parses its
current rows and the facts they name alone, and names its kept rows,
reading one only when the union asks for it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from operator import attrgetter
from pathlib import Path
from typing import Any, cast

from livery import git
from livery.extensions.coverage._format import (
    FORMAT,
    PartError,
    facts_names,
    facts_text,
    numbered,
    numbering,
)
from livery.workshop import (
    WORKSPACE_TESTS,
    Package,
    RunContext,
    platform_leg,
    proved_parts_prefixes,
    proved_parts_series,
    proved_unit_keys,
    state_store,
)

#: Extension key under which coverage keeps its parts in the proved-parts family.
EXTENSION = "coverage"

#: The rows' shape: 4 holds a unit's parts in the line format's stored
#: form, a python suite's naming the tests that reached each line. A
#: row of another schema is skipped and named, so a row written before
#: the rows held the tests is a miss and the unit is measured afresh.
SCHEMA = 4

#: The directory of a record's fixed facts, beside its rows under the
#: proved-parts blobs prefix: one file per facts' name, holding the facts
#: as the line format's `facts_text` writes them, so the name is the file's
#: own git blob id and one file's facts are one object however many rows,
#: legs and writes name them.
FACTS = "blobs/facts/"

#: The record every leg reads last and main's run alone writes: the
#: measurement of main's tree. A branch's record has the branch's
#: name as its base instead, written by that branch's own runs.
MAIN = "main"

#: The file a check leg leaves for its one write, which puts it on the
#: leg's per-run ref beside its timing half: the scope its gate ran and
#: the parts of every suite it ran.
RUN_FILE = "coverage.json"

#: The root files whose identity every suite's key carries: a pin
#: change is a dependency change for every suite, whichever package
#: the closure walks.
ROOT_PINS = ("pyproject.toml", "uv.lock")


def record_series(leg: str, base: str = MAIN) -> git.Series:
    """The proved-parts series holding *base*'s coverage parts on *leg*."""
    return proved_parts_series(EXTENSION, base, leg, schema=SCHEMA)


def facts_file(name: str) -> str:
    """The record's file for the fixed facts named *name*."""
    return f"{FACTS}{name}.json"


#: How long a record keeps a row a write replaced at another closure, or
#: removed. A leg skips a suite on the row it read, and the run's union
#: reads the record minutes later, after main's run for another merge
#: may have moved the row on or dropped its unit; a kept row is found
#: at the closure the leg skipped on. A run that outlives the window
#: refuses in its union, and a run of the full gate measures again.
KEPT_FOR = timedelta(days=1)


#: How a kept row's name spells the moment its write kept it, in UTC.
KEPT_STAMP = "%Y%m%dT%H%M%SZ"


def kept_name(path: str, closure: str, when: datetime) -> str:
    """The record's file for a kept row: the unit at *path*, measured at *closure*.

    The name carries the moment *when* the write kept it, so a reader
    tells a kept row's age from its name and reads no kept row for it.
    It ends in the unit's own row name (`row_name`), the moment and the
    closure before it: git chooses which files to store as the
    difference from another by the last sixteen characters of their
    names, so a kept row can be stored against its unit's other rows,
    of every leg and every run, where the stable numbering of the tests
    keeps that difference small.
    """
    moment = f"{when.astimezone(UTC):{KEPT_STAMP}}"
    return f"{moment}.{closure}.{row_name(path)}"


def _current_row(name: str) -> bool:
    """Whether the file *name* is a current row: a unit's slug alone.

    A slug holds no dot, so a current row's name holds one and a kept
    row's, which adds its closure and its moment, holds three; the
    fixed facts live in a directory of their own.
    """
    return name.count(".") == 1 and "/" not in name


@dataclass(frozen=True)
class Unit:
    """One unit's measurement: the parts its suite's measurers made within its closure.

    Attributes:
        path: The unit's path (``packages/forge``, or ``tests``).
        closure: The closure identity the measurement is keyed by.
        run: The run that measured it.
        sha: The commit that run checked out.
        parts: The unit's parts in the line format's stored form, as
            JSON holds them: one for each measurer that measured the
            suite, each holding the files of the suite's closure it
            reached. A suite that ran unmeasured has none.
        facts: The fixed facts the parts name, by name; the units of
            one record share the record's. Two units with the same parts
            are equal whatever else their tables hold, since a part names
            its facts by their content.
        owner_closure: For per-item units, the owning package's closure
            identity (`closure_id`) when measured; empty for package-level
            units and legacy rows. Lets untouched proved packages reuse
            per-item coverage even when an item's dynamic read-set touched
            an unrelated changed file.
    """

    path: str
    closure: str
    run: str
    sha: str
    parts: tuple[dict[str, Any], ...] = ()
    facts: Mapping[str, Any] = field(default_factory=dict, compare=False, repr=False)
    since: str = field(default="", compare=False, repr=False)
    owner_closure: str = ""

    @property
    def files(self) -> tuple[str, ...]:
        """The files the unit's parts hold, by their path from the root, sorted."""
        found: set[str] = set()
        for part in self.parts:
            named = part.get("files")
            if isinstance(named, dict):
                found.update(str(name) for name in named)
        return tuple(sorted(found))

    @property
    def named(self) -> dict[str, str]:
        """The fixed facts the parts name, each with the digest of a file naming it."""
        found: dict[str, str] = {}
        for part in self.parts:
            for name, content in facts_names(part).items():
                found.setdefault(name, content)
        return found


@dataclass(frozen=True)
class Leg:
    """What one check leg put on its per-run ref.

    Attributes:
        key: The leg's part of the per-run key, as its ref spells it.
        label: The leg's label (``check-ubuntu-latest-3.14``), the key
            of its record.
        scope: The scope the leg's gate ran, as its marker named it.
        packages: The packages whose suites a narrowed leg ran.
        units: The suites the leg measured, by the unit's path.
        why: Why the ref carries no readable file, when it does not.
        item_keys: Resolved proved item fingerprints for per-item units on
            this leg, by item path.
    """

    key: str
    label: str
    scope: str
    packages: tuple[str, ...]
    units: dict[str, Unit]
    why: str = ""
    item_keys: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Kept:
    """A row a write replaced at another closure, or removed, kept for a day.

    Attributes:
        name: The row's file on the ref: the moment the write kept it,
            the closure it was measured at, and its unit's slug
            (`kept_name`).
        unit: The measurement, once read. A read of a record names its
            kept rows and reads none; the union reads the one it asks
            for (`Record.at`).
    """

    name: str
    unit: Unit | None = None

    @property
    def closure(self) -> str:
        """The closure the kept row was measured at, from its name; empty for none."""
        pieces = self.name.removesuffix(".json").split(".")
        return pieces[1] if len(pieces) > 1 else ""

    @property
    def slug(self) -> str:
        """The slug of the kept row's unit, from its name; empty for none."""
        pieces = self.name.removesuffix(".json").split(".")
        return pieces[2] if len(pieces) == 3 else ""

    @property
    def when(self) -> datetime | None:
        """When the write kept the row, from its name; ``None`` when it names none."""
        pieces = self.name.removesuffix(".json").split(".")
        if len(pieces) != 3:
            return None
        try:
            return datetime.strptime(pieces[0], KEPT_STAMP).replace(tzinfo=UTC)
        except ValueError:
            return None


@dataclass(frozen=True)
class Record:
    """A base's record on one leg, as read.

    Attributes:
        units: The recorded units by path: the current rows.
        skipped: The rows that are not units, named; printing one
            gives the line.
        failed: Whether the record could not be read at all.
        reason: Why it could not, in the store's wording.
        kept: The rows writes replaced or removed, by file name, kept
            for `KEPT_FOR` from the write that kept each.
        read_kept: Reads a kept row by its name, for `at`; ``None``
            when the record was not read from the store.
        facts: The fixed facts read, by name: the ones the current
            rows name, and a kept row's once it is read.
        held_facts: The name of every fixed facts file the record
            holds, read or not.
    """

    units: dict[str, Unit]
    skipped: tuple[git.Skipped, ...] = ()
    failed: bool = False
    reason: str = ""
    kept: tuple[Kept, ...] = ()
    read_kept: Callable[[str], Unit | None] | None = field(
        default=None, compare=False, repr=False
    )
    facts: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)
    held_facts: tuple[str, ...] = ()

    def at(self, path: str, closure: str) -> Unit | None:
        """The measurement of *path* at *closure*: the current row's, else a kept one's.

        The union asks here for what a leg skipped: the leg read the
        current row, and a write since may have kept it instead. The
        kept rows of *path* at *closure* are read newest first, and the
        first that is the unit's answers.
        """
        row = self.units.get(path)
        if row is not None and row.closure == closure:
            return row
        slug = git.slug(path)
        held = [
            kept for kept in self.kept if (kept.slug, kept.closure) == (slug, closure)
        ]
        # A kept row's name starts with its moment: newest first by name.
        for kept in sorted(held, key=attrgetter("name"), reverse=True):
            unit = kept.unit
            if unit is None and self.read_kept is not None:
                unit = self.read_kept(kept.name)
            if unit is not None and unit.path == path and unit.closure == closure:
                return unit
        return None

    def expired(self, now: datetime) -> list[str]:
        """The names of the kept rows past their day at *now*.

        A row is kept for `KEPT_FOR` from the write that kept it, the
        moment its name carries. A row whose name carries none counts
        as expired: its age cannot be told.
        """
        names: list[str] = []
        for kept in self.kept:
            when = kept.when
            if when is None or now - when > KEPT_FOR:
                names.append(kept.name)
        return names

    def stale(self, current: Iterable[str]) -> list[str]:
        """The row names to drop: units outside *current*, and rows that are no unit.

        A stale row is a unit that no longer exists, or a row the
        reader could not take as a unit at all.
        """
        keep = set(current)
        names = [row_name(path) for path in self.units if path not in keep]
        return names + [item.name for item in self.skipped]


def record_ref(leg: str, base: str = MAIN) -> str:
    """The ref holding *base*'s coverage parts on *leg*: main's, or a branch's."""
    return record_series(leg, base).ref


def record_bases(branch: str, *, extra_bases: Sequence[str] = ()) -> tuple[str, ...]:
    """The records a leg reads, in order: *branch*, *extra_bases*, then main's."""
    ordered: list[str] = []
    seen: set[str] = set()
    for candidate in (branch, *extra_bases):
        clean = candidate.strip().removeprefix("refs/heads/")
        if not clean or clean == MAIN or clean in seen:
            continue
        seen.add(clean)
        ordered.append(clean)
    ordered.append(MAIN)
    return tuple(ordered)


def record_prefixes(branch: str, *, extra_bases: Sequence[str] = ()) -> tuple[str, ...]:
    """The refs of the records a run reads: *branch*, *extra_bases*, then main's.

    A check leg and the gate job hand them to
    [livery.git.remote_snapshot][] as the refs to bring when the block
    opens: one prefix per base `record_bases` names, spelled in full
    under ``proved-parts/coverage/<branch>/``, so a run fetches the records
    it reads and no other branch's, while a leg asking what is
    proved fetches ``proved/`` alone and never fetches coverage parts.
    """
    return proved_parts_prefixes(
        EXTENSION, record_bases(branch, extra_bases=extra_bases)
    )


def series(root: Path) -> tuple[git.Series | git.Keyed, ...]:
    """Answer ``store.series``: the coverage marks.

    Coverage parts live in the base's ``proved-parts`` family, swept by the
    janitor under ``BASE``. The answer is the same in every workspace, so
    *root* is not read.
    """
    from livery.extensions.coverage._marks import SERIES

    del root
    return (SERIES,)


def row_name(path: str) -> str:
    """The record's file for the unit at *path*."""
    return f"{git.slug(path)}.json"


def closure(packages: tuple[Package, ...], package: Package) -> tuple[Package, ...]:
    """*package* and every package it depends on, transitively, in path order.

    An edge naming a path no package has is skipped: the workspace
    lint refuses such an edge before any gate runs, and the identity
    here is of the packages that exist.
    """
    by_path = {item.path: item for item in packages}
    seen: dict[str, Package] = {}
    pending = [package]
    while pending:
        current = pending.pop()
        if current.path in seen:
            continue
        seen[current.path] = current
        pending.extend(
            by_path[edge.path] for edge in current.depends if edge.path in by_path
        )
    return tuple(seen[path] for path in sorted(seen))


#: Direct child entries of strict dependency packages that cannot affect a
#: dependent suite's execution or line coverage.
_DEPENDENCY_IGNORED: frozenset[str] = frozenset({"tests", "docs"})


def closure_id(root: Path, packages: tuple[Package, ...], package: Package) -> str:
    """The identity of *package*'s suite inputs at ``HEAD``.

    A digest over *package*'s own directory tree id, the runtime entries of
    each strict dependency in its closure (excluding ``tests/`` and ``docs/``,
    so test-only or documentation edits in a dependency never invalidate
    downstream suites), and the blob ids of `ROOT_PINS`. A root pin the tree
    lacks contributes nothing.

    The workspace's own tests reach any package, so their identity is
    every package's tree, their own directory's tree, and the root
    pins: prose leaves it untouched, and a root configuration change
    forces a full run anyway, which measures the unit afresh.

    Raises:
        GitError: When a closure directory is not in ``HEAD``.
    """
    if package.path == WORKSPACE_TESTS:
        required = [member.path for member in sorted(packages, key=attrgetter("path"))]
        required.append(WORKSPACE_TESTS)
        deps: list[str] = []
    else:
        members = closure(packages, package)
        required = [package.path]
        deps = [member.path for member in members if member.path != package.path]
    # One in-process read for whole trees and root pins, and one for strict
    # dependency child trees (excluding tests/ and docs/).
    ids = git.object_ids(root, "HEAD", [*required, *ROOT_PINS])
    dep_trees = git.tree_entries(root, "HEAD", deps) if deps else {}
    parts: list[str] = []
    for path in required:
        if path not in ids:
            raise git.GitError(f"HEAD holds no {path}")
        parts.append(f"{path}={ids[path]}")
    for dep in deps:
        if dep not in dep_trees:
            raise git.GitError(f"HEAD holds no {dep}")
        children = [
            f"{dep}/{name}={oid}"
            for name, oid in sorted(dep_trees[dep].items())
            if name not in _DEPENDENCY_IGNORED
        ]
        parts.extend(children or [f"{dep}=tree"])
    parts.extend(f"{pin}={ids[pin]}" for pin in ROOT_PINS if pin in ids)
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def unit_keys(
    root: Path, packages: tuple[Package, ...], units: Sequence[Package]
) -> dict[str, str]:
    """The proved row key for each unit, falling back to `closure_id` without steps."""
    proved = proved_unit_keys(root, packages, [unit.path for unit in units])
    return {
        unit.path: proved[unit.path] or closure_id(root, packages, unit)
        for unit in units
    }


def in_closure(packages: tuple[Package, ...], package: Package, filename: str) -> bool:
    """Whether *filename* (workspace-relative) belongs to *package*'s closure.

    Every file belongs to the workspace tests' closure.
    """
    if package.path == WORKSPACE_TESTS:
        return True
    roots = tuple(member.path + "/" for member in closure(packages, package))
    return filename.replace("\\", "/").startswith(roots)


def unit_fields(unit: Unit) -> dict[str, Any]:
    """*unit* as a row and a leg's file hold it: its parts, without their facts."""
    fields: dict[str, Any] = {
        "unit": unit.path,
        "closure": unit.closure,
        "run": unit.run,
        "sha": unit.sha,
        "parts": list(unit.parts),
    }
    if unit.since:
        fields["since"] = unit.since
    if unit.owner_closure:
        fields["owner_closure"] = unit.owner_closure
    return fields


def units_facts(units: Iterable[Unit]) -> dict[str, Any]:
    """The fixed facts *units*' parts name, by name, each once."""
    found: dict[str, Any] = {}
    for unit in units:
        for name in unit.named:
            if name not in found and name in unit.facts:
                found[name] = unit.facts[name]
    return found


def _parse_unit(
    raw: Any, *, path: str = "", facts: Mapping[str, Any] | None = None
) -> tuple[Unit | None, str]:
    """A unit from its fields and *facts*; or ``None`` and why they are not a unit's.

    A part is read whole only where it is used; here each one must be a
    table of this workshop's format, so a part of another version makes
    the row a miss.
    """
    if not isinstance(raw, dict):
        return None, "carries no unit"
    parts = raw.get("parts")
    unit_path = str(raw.get("unit", "") or path)
    if not isinstance(parts, list) or not unit_path:
        return None, "carries no unit"
    for part in parts:
        if not isinstance(part, dict):
            return None, "carries no unit"
        version = part.get("format")
        if version != FORMAT:
            return None, (
                f"holds a part of format {version!r}, and this workshop reads"
                f" format {FORMAT}"
            )
    return (
        Unit(
            path=unit_path,
            closure=str(raw.get("closure", "")),
            run=str(raw.get("run", "")),
            sha=str(raw.get("sha", "")),
            parts=tuple(parts),
            facts=facts if facts is not None else {},
            since=str(raw.get("since", "") or raw.get("when", "") or ""),
            owner_closure=str(raw.get("owner_closure", "") or ""),
        ),
        "",
    )


def leave_run(
    root: Path,
    run: RunContext,
    *,
    leg: str,
    scope: str,
    packages: tuple[str, ...],
    units: Mapping[str, Unit],
    item_keys: Mapping[str, str] | None = None,
) -> str:
    """Leave *leg*'s scope and measured *units* for its one write; ``""`` or why not.

    The one file carries the scope the leg's gate ran, the packages a
    narrowed gate named, every unit's parts, and the fixed facts they
    name, each once, so the gate job reads a leg's whole fact in one
    read and the parts go with the ref when the run's metrics are
    collected. It lands in the leg's spool
    ([livery.workshop.leave_leg_file][]), and the leg's last entry,
    ``ci.leg``, puts it on the leg's per-run ref beside the timing row,
    so a leg writes its ref once.
    """
    from livery.workshop import leave_leg_file

    if not leg:
        return "refusing: the leg has no label, so its parts have no key"
    row: dict[str, Any] = {
        "leg": leg,
        "scope": scope,
        "packages": list(packages),
        "run": run.run_id,
        "forge": run.forge,
        "units": {path: unit_fields(unit) for path, unit in sorted(units.items())},
        "facts": units_facts(units.values()),
    }
    if item_keys:
        row["item-keys"] = dict(sorted(item_keys.items()))
    leave_leg_file(root, RUN_FILE, row)
    return ""


def fold_leg(shards: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Answer ``ci.fold`` for `RUN_FILE`: one platform leg's file from its *shards*'.

    Each shard of a platform ran a slice of the test files and left
    the parts of the suites it reached; together they are one leg's
    measurement. The folded file names the platform leg
    ([livery.workshop.platform_leg][]), the shards' one scope and
    packages, and every unit any shard measured, its parts every
    shard's concatenated in shard order: a unit one shard measured and
    another did not is measured. The fixed facts are every shard's,
    each name once, since a name is its content's digest.

    Raises:
        ValueError: When the shards' files are not one leg's, naming
            what differs: legs of two platforms, two scopes, two
            package lists, or a unit at two closures.
    """
    if not shards:
        raise ValueError("no shard left its coverage file; nothing to fold")
    legs = {str(shard.get("leg", "") or "") for shard in shards}
    platforms = {platform_leg(leg) for leg in legs}
    if len(platforms) > 1:
        raise ValueError(
            f"the files belong to {len(platforms)} platforms"
            f" ({', '.join(sorted(platforms))}); a fold is one platform's"
        )
    scopes = {str(shard.get("scope", "") or "") for shard in shards}
    if len(scopes) > 1:
        raise ValueError(
            f"the shards measured different scopes ({', '.join(sorted(scopes))});"
            " a platform's shards run one gate"
        )
    packages = {
        tuple(
            sorted(str(item) for item in cast("list[Any]", shard.get("packages") or []))
        )
        for shard in shards
    }
    if len(packages) > 1:
        shown = "; ".join(", ".join(held) or "none" for held in sorted(packages))
        raise ValueError(
            f"the shards named different packages ({shown}); a platform's shards"
            " run one gate"
        )
    units: dict[str, dict[str, Any]] = {}
    facts: dict[str, Any] = {}
    item_keys: dict[str, str] = {}
    for shard in shards:
        raw_units: Any = shard.get("units")
        if isinstance(raw_units, dict):
            for path, raw in sorted(cast("dict[str, Any]", raw_units).items()):
                if not isinstance(raw, dict):
                    continue
                entry = cast("dict[str, Any]", raw)
                parts: Any = entry.get("parts")
                held = units.get(path)
                if held is None:
                    units[path] = {**entry, "unit": path, "parts": []}
                    held = units[path]
                elif str(held.get("closure", "")) != str(entry.get("closure", "")):
                    raise ValueError(
                        f"{path} is measured at closure"
                        f" {str(held.get('closure', ''))[:12]} by one shard and"
                        f" {str(entry.get('closure', ''))[:12]} by another; a"
                        " platform's shards measure one closure"
                    )
                if isinstance(parts, list):
                    cast("list[Any]", held["parts"]).extend(parts)
        raw_facts: Any = shard.get("facts")
        if isinstance(raw_facts, dict):
            for name, content in cast("dict[str, Any]", raw_facts).items():
                facts.setdefault(name, content)
        raw_item_keys: Any = shard.get("item-keys")
        if isinstance(raw_item_keys, dict):
            for path, fp in sorted(cast("dict[str, Any]", raw_item_keys).items()):
                key = str(fp)
                if path in item_keys and item_keys[path] != key:
                    raise ValueError(
                        f"{path} has item key {item_keys[path][:12]} on one shard and"
                        f" {key[:12]} on another; a platform's shards measure one"
                        " checkout"
                    )
                item_keys[path] = key
    first = shards[0]
    folded: dict[str, Any] = {
        "leg": next(iter(platforms)) if platforms else "",
        "scope": next(iter(scopes)) if scopes else "",
        "packages": list(next(iter(packages))) if packages else [],
        "run": first.get("run", ""),
        "forge": first.get("forge", ""),
        "units": units,
        "facts": facts,
    }
    if item_keys:
        folded["item-keys"] = item_keys
    return folded


def folders(
    root: Path,
) -> dict[str, Callable[[Sequence[Mapping[str, Any]]], dict[str, Any]]]:
    """Answer ``ci.fold``: the gate job folds `RUN_FILE` with `fold_leg`.

    The answer is the same in every workspace, so *root* is not read.
    """
    del root
    return {RUN_FILE: fold_leg}


def run_legs(root: Path, run: RunContext) -> tuple[list[Leg], str]:
    """Every check leg's coverage file collected under ``.workshop/run-legs/``.

    A leg directory that carries no readable coverage file is returned
    as a ``Leg`` whose ``why`` names the leg and file so the union
    refuses an incomplete or malformed run loudly.
    """
    from livery.workshop import RUN_LEGS, read_leg_json, run_leg_dirs

    del run
    legs: list[Leg] = []
    for slug, leg_dir in run_leg_dirs(root):
        found, why = read_leg_json(leg_dir, RUN_FILE)
        if why:
            legs.append(Leg(slug, "", "", (), {}, why=why))
            continue
        if found is None:
            legs.append(
                Leg(
                    slug,
                    "",
                    "",
                    (),
                    {},
                    why=f"{RUN_LEGS}/{slug} carries no {RUN_FILE}",
                )
            )
            continue
        raw_units = found.get("units")
        raw_facts = found.get("facts")
        facts = raw_facts if isinstance(raw_facts, dict) else {}
        units: dict[str, Unit] = {}
        if isinstance(raw_units, dict):
            for path, raw in raw_units.items():
                unit, _why = _parse_unit(raw, path=str(path), facts=facts)
                if unit is not None:
                    units[unit.path] = unit
        raw_item_keys = found.get("item-keys")
        item_keys = (
            {str(k): str(v) for k, v in raw_item_keys.items()}
            if isinstance(raw_item_keys, dict)
            else {}
        )
        legs.append(
            Leg(
                slug,
                str(found.get("leg", "") or ""),
                str(found.get("scope", "") or ""),
                tuple(str(item) for item in found.get("packages", []) or []),
                units,
                item_keys=item_keys,
            )
        )
    return legs, ""


def _written_before(when: str, bound: datetime) -> bool:
    """Whether a row stamped *when* was already live before UTC *bound*.

    A row counts when its stamp is strictly before *bound*; an absent or
    unparseable stamp never counts, so every shard of a check leg reads
    the coverage record under the same checkout-time bound as ``durations``.
    """
    try:
        moment = datetime.fromisoformat(when) if when else None
    except ValueError:
        moment = None
    if moment is None:
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment < bound


def recorded(
    root: Path,
    *,
    leg: str,
    base: str = MAIN,
    before: datetime | None = None,
    load_facts: bool = True,
) -> Record:
    """*base*'s record on *leg*, main's by default: every recorded unit, in one read.

    An absent record is no units and no failure; a record the store
    could not read is a failure with its reason; a row that is not a
    unit is skipped and named, and the rest stand. The current rows
    alone are read, then the fixed facts they name: a row naming facts
    the record does not hold is skipped, naming the facts and the
    content, so its unit is a miss and is measured afresh. A row named
    by its unit, closure and moment (`kept_name`) is a kept one, named
    in the record and read, with its facts, only when the union asks
    for it (`Record.at`), or when *before* bounds the read and a unit's
    current row moved or disappeared at or after *before*. In that case
    the earliest kept row stamped at or after *before* stands in for the
    row that was live before *before*, so every shard of a sharded leg
    sees one snapshot of the record even if another run updates it while
    the shards start. The record is the platform leg's
    ([livery.workshop.platform_leg][]), so a shard's label reads its
    platform's. A leg without a label, or an empty base, has no record
    to read.
    """
    if not leg:
        return Record({}, failed=True, reason="this leg has no label")
    if not base:
        return Record({}, failed=True, reason="no branch to read a record for")
    series = record_series(leg, base)
    store = state_store(root)
    found = series.rows(store, only=_current_row)
    if found.failed:
        return Record({}, failed=True, reason=found.reason)
    facts: dict[str, Any] = {}
    units: dict[str, Unit] = {}
    skipped = list(found.skipped)
    held = tuple(name for name in found.unread if series.blob(name))
    kept = tuple(Kept(name) for name in found.unread if not series.blob(name))
    bound = (
        before
        if before is None or before.tzinfo is not None
        else before.replace(tzinfo=UTC)
    )
    for row in found.rows:
        unit, why = _parse_unit(row.data, facts=facts)
        if unit is None:
            skipped.append(git.Skipped(row.name, why))
            continue
        if bound is not None and not _written_before(unit.since or row.when, bound):
            continue
        units[unit.path] = unit
    if bound is not None:
        live_slugs = {git.slug(path) for path in units}
        post_kept: dict[str, list[Kept]] = {}
        for item in kept:
            if (
                item.slug
                and item.slug not in live_slugs
                and item.when is not None
                and item.when >= bound
            ):
                post_kept.setdefault(item.slug, []).append(item)
        for _slug, candidates in sorted(post_kept.items()):
            # Earliest write at or after *bound* kept the row that stood at *bound*.
            for item in sorted(candidates, key=attrgetter("name")):
                kept_row, _why = series.row(store, item.name)
                if (
                    kept_row is None
                    or (kept_unit := _parse_unit(kept_row.data, facts=facts)[0]) is None
                ):
                    continue
                raw_since = str(kept_row.data.get("since", "") or "")
                if raw_since and not _written_before(raw_since, bound):
                    continue
                units[kept_unit.path] = kept_unit
                break
    if load_facts:
        why = _read_facts(series, store, facts, units.values())
        if why:
            return Record({}, failed=True, reason=why)
        present_facts = set(facts)
    else:
        present_facts = {_facts_named_by(name) for name in held}
    for path, unit in sorted(units.items()):
        missing = sorted(name for name in unit.named if name not in present_facts)
        if missing:
            skipped.append(git.Skipped(row_name(path), _no_facts(unit, missing[0])))
            del units[path]

    def read_kept(name: str) -> Unit | None:
        row, _why = series.row(store, name)
        unit = None if row is None else _parse_unit(row.data, facts=facts)[0]
        if unit is None or _read_facts(series, store, facts, [unit]):
            return None
        return unit if all(name in facts for name in unit.named) else None

    return Record(
        units,
        tuple(skipped),
        kept=kept,
        read_kept=read_kept,
        facts=facts,
        held_facts=held,
    )


def _read_facts(
    series: git.Series,
    store: git.StateStore,
    facts: dict[str, Any],
    units: Iterable[Unit],
) -> str:
    """Read the fixed facts *units* name into *facts*; ``""`` or why the read failed.

    A facts file that does not parse is left out, so the rows naming it
    are skipped as rows naming facts the record does not hold.
    """
    wanted = {
        facts_file(name) for unit in units for name in unit.named if name not in facts
    }
    if not wanted:
        return ""
    found = series.rows(store, only=wanted.__contains__)
    if found.failed:
        return found.reason
    for file, text in found.blobs.items():
        try:
            facts[_facts_named_by(file)] = json.loads(text)
        except ValueError:
            continue
    return ""


def run_contexts(
    writes: Iterable[Mapping[str, Unit]],
) -> dict[str, dict[str, set[str]]]:
    """Every context one run's *writes* name, by unit path and measurer name.

    *writes* holds each leg's rows, by unit path. A context that is not
    text names nothing here; the write that reads its row refuses it.
    """
    found: dict[str, dict[str, set[str]]] = {}
    for rows in writes:
        for path, unit in rows.items():
            for raw in unit.parts:
                named: object = raw.get("contexts")
                if not isinstance(named, list):
                    continue
                held = found.setdefault(path, {}).setdefault(_measurer_of(raw), set())
                held.update(
                    item
                    for item in cast("list[object]", named)
                    if isinstance(item, str)
                )
    return found


def _numbered(
    unit: Unit, like: Unit | None, also: Mapping[str, Collection[str]]
) -> Unit:
    """*unit*, each part numbering its contexts as *like*'s part by its measurer does.

    Every context of *like*'s numbering keeps its index, and the
    contexts it lacks follow, sorted: the ones *also* names for the
    part's measurer, then the part's own; without *like*, or a part of
    it by the same measurer, the numbering starts afresh.

    Raises:
        PartError: when a part is off the line format, naming the unit,
            the part and the key.
    """
    known = _numberings(like) if like is not None else {}
    parts: list[dict[str, Any]] = []
    for index, raw in enumerate(unit.parts):
        measurer = _measurer_of(raw)
        parts.append(
            numbered(
                raw,
                numbering(known.get(measurer, ()), also.get(measurer, ())),
                source=f"{unit.path}'s fresh row, part {index}",
            )
        )
    kept = tuple(parts)
    return unit if kept == unit.parts else replace(unit, parts=kept)


def _numberings(unit: Unit) -> dict[str, tuple[str, ...]]:
    """Each measurer's numbering of contexts in *unit*'s parts, by the measurer's name.

    A part whose contexts are not texts named once each numbers
    nothing, and the row that replaces it numbers afresh.
    """
    found: dict[str, tuple[str, ...]] = {}
    for raw in unit.parts:
        named: object = raw.get("contexts")
        if not isinstance(named, list):
            continue
        items = cast("list[object]", named)
        texts = [item for item in items if isinstance(item, str)]
        if len(texts) == len(items) == len(set(texts)):
            found.setdefault(_measurer_of(raw), tuple(texts))
    return found


def _measurer_of(raw: Mapping[str, Any]) -> str:
    """The name of the measurer of *raw*, a part as a row holds it; empty for none."""
    measurer: object = raw.get("measurer")
    if isinstance(measurer, dict):
        name: object = cast("dict[str, Any]", measurer).get("name")
        if isinstance(name, str):
            return name
    return ""


def _facts_named_by(file: str) -> str:
    """The name of the fixed facts the record's file *file* holds."""
    return file[len(FACTS) :].removesuffix(".json")


def _no_facts(unit: Unit, name: str) -> str:
    """Why a row naming facts the record lacks is skipped: the facts and the content."""
    content = unit.named.get(name, "")[:12] or "content that was not read"
    return (
        f"names the fixed facts {name} of content {content}, and the record holds"
        f" no {facts_file(name)}"
    )


def put_record(
    root: Path,
    run: RunContext,
    *,
    leg: str,
    fresh: Mapping[str, Unit],
    remove: Iterable[str] = (),
    base: str = MAIN,
    held: Record | None = None,
    now: datetime | None = None,
    numbered_like: Mapping[str, Unit] | None = None,
    run_contexts: Mapping[str, Mapping[str, Collection[str]]] | None = None,
) -> str:
    """Write the *fresh* units onto *base*'s record on *leg*; ``""`` or the reason.

    Main's record is written by main's run alone, the run of a push;
    a branch's record by that branch's own pull request run alone.
    Either replaces its record in place: a fresh row replaces the
    unit's, a row named in *remove* goes, every other row stands as
    the carried measurement it is. Any other run is refused by name,
    so a pull request never writes what main's next run will skip on,
    and no branch writes another's record.

    A current row that a fresh one replaces at another closure, or
    that *remove* names, stays as a kept row under its closure's name
    and the moment *now* (`kept_name`), and every kept row older than
    `KEPT_FOR` at *now* goes. *held* is the record as the caller read
    it; it is read here when absent, and a record that cannot be read
    refuses the write, since what it would keep is unknown.

    The fixed facts a fresh row names are written beside the rows when
    the record does not hold them yet, from the fresh units' own
    facts, and the facts no row of the written record names go. The
    kept rows that stay are read for the facts they name, and a write
    whose rows name facts no unit holds is refused by name.

    Each fresh row numbers the tests that reached its lines as the row
    it replaces numbers them, part by part of one measurer: every
    context that row numbers keeps its index, and the new ones follow,
    sorted: the ones *run_contexts* names for the unit and measurer
    (`run_contexts`, every test the run's rows of the unit name on any
    leg) and the part's own. Rows of every leg start alike and extend
    alike, so a test has one index in a unit's rows on every leg. A
    unit the record does not hold yet is numbered as its row in
    *numbered_like*, main's for a branch's first write, and without
    one its numbering starts afresh. A fresh part off the line format
    refuses the write, naming the unit and the key.
    """
    if not leg:
        return "refusing: the leg has no label, so the record has no key"
    if run.is_fork_pr:
        return "refusing: a fork pull request is read-only and never writes records"
    if not base:
        return "refusing: no branch to write a record for"
    if base == MAIN and run.event != "push":
        return (
            f"refusing: a {run.event or 'local'} run reads {MAIN}'s record"
            " and never writes it"
        )
    if base != MAIN and (run.event != "pull_request" or run.head_ref != base):
        return (
            f"refusing: {base}'s record is written by that branch's own pull"
            f" request run, not a {run.event or 'local'} run of"
            f" {run.head_ref or 'no branch'}"
        )
    current = held if held is not None else recorded(root, leg=leg, base=base)
    if current.failed:
        return (
            f"refusing: {base}'s record on {leg} could not be read"
            f" ({current.reason}), so the rows it keeps are unknown"
        )
    like = numbered_like or {}
    appended = run_contexts or {}
    try:
        fresh = {
            path: _numbered(
                unit, current.units.get(path) or like.get(path), appended.get(path, {})
            )
            for path, unit in fresh.items()
        }
    except PartError as error:
        return f"refusing: {error}"
    moment = now or datetime.now(UTC)
    stamp = moment.astimezone(UTC).isoformat()
    removed = list(remove)
    rows: dict[str, dict[str, Any]] = {}
    for path, unit in sorted(fresh.items()):
        existing = current.units.get(path)
        same_closure = (
            existing is not None and existing.closure == unit.closure and existing.since
        )
        since = existing.since if same_closure and existing is not None else stamp
        rows[row_name(path)] = unit_fields(replace(unit, since=since))
    named: dict[str, str] = {}
    for unit in fresh.values():
        named.update(unit.named)
    for path, unit in sorted(current.units.items()):
        replaced = path in fresh and fresh[path].closure != unit.closure
        dropped = path not in fresh and row_name(path) in removed
        if replaced or dropped:
            rows[kept_name(path, unit.closure, moment)] = unit_fields(unit)
        if replaced or path not in fresh:
            # The row stands, or stays as a kept row: its facts stay.
            named.update(unit.named)
    removed += current.expired(moment)
    series = record_series(leg, base)
    store = state_store(root)
    staying = {kept.name for kept in current.kept} - set(removed) - set(rows)
    if staying:
        found = series.rows(store, only=staying.__contains__)
        if found.failed:
            return (
                f"refusing: {base}'s kept rows on {leg} could not be read"
                f" ({found.reason}), so the fixed facts they name are unknown"
            )
        for row in found.rows:
            staying_unit, _why = _parse_unit(row.data)
            if staying_unit is not None:
                named.update(staying_unit.named)
    on_record = set(current.held_facts)
    table: dict[str, Any] = dict(current.facts)
    for unit in fresh.values():
        table.update(unit.facts)
    absent = sorted(
        name
        for name in named
        if facts_file(name) not in on_record and name not in table
    )
    if absent:
        return (
            f"refusing: the rows name the fixed facts {absent[0]} of content"
            f" {named[absent[0]][:12] or 'that was not read'}, which no unit holds"
        )
    blobs = {
        facts_file(name): facts_text(table[name])
        for name in sorted(named)
        if facts_file(name) not in on_record
    }
    removed += sorted(file for file in on_record if _facts_named_by(file) not in named)
    return series.put(
        store,
        rows,
        message=f"coverage: {base}'s record on {leg} by run {run.run_id}",
        remove=removed,
        blobs=blobs,
    )
