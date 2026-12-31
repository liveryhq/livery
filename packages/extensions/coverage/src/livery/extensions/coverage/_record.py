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
import re
from collections import deque
from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Mapping,
    MutableMapping,
    Sequence,
)
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from operator import attrgetter
from pathlib import Path
from typing import Any, cast

from livery import git
from livery.extensions.coverage._format import (
    FORMAT,
    PRESENCE,
    Branch,
    Entry,
    Measurer,
    Part,
    PartError,
    facts_names,
    facts_text,
    from_stored,
    merge,
    numbered,
    numbering,
    stored,
)
from livery.workshop import (
    WORKSPACE_TESTS,
    Package,
    RunContext,
    TOMLDecodeError,
    is_queue_branch,
    parse_toml_text,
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

#: The directory of per-package pre-folded ``contexts = false`` rollup rows
#: on a coverage record ref: ``rollups/<pkg-slug>.json``, referencing the
#: record's shared `FACTS` blobs so `coverage.union` merges unchanged
#: packages without reading their individual unit parts.
ROLLUPS = "rollups/"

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


def rollup_name(package_path: str) -> str:
    """The record's rollup file for *package_path*."""
    return f"{ROLLUPS}{git.slug(package_path)}.json"


def _is_rollup(name: str) -> bool:
    """Whether *name* is a per-package rollup row under `ROLLUPS`."""
    return name.startswith(ROLLUPS) and name.endswith(".json") and name.count("/") == 1


def _owner_package_path(unit_path: str) -> str:
    """Owning package path for a suite or per-item unit *unit_path*."""
    if unit_path == WORKSPACE_TESTS or unit_path.startswith(f"{WORKSPACE_TESTS}/"):
        return WORKSPACE_TESTS
    if "/tests/" in unit_path:
        return unit_path.split("/tests/", 1)[0]
    return unit_path


#: How long a record keeps a row a write replaced at another closure, or
#: removed. A leg skips a suite on the row it read, and the run's union
#: reads the record minutes later, after main's run for another merge
#: may have moved the row on or dropped its unit; a kept row is found
#: at the closure the leg skipped on. A run that outlives the window
#: refuses in its union, and a run of the full gate measures again.
KEPT_FOR = timedelta(days=1)

#: Maximum distinct closures retained per unit once rows age past `PARTS_MIN_KEPT_AGE`.
KEEP_PARTS_CLOSURES = 5

#: Minimum age below which kept rows stay so in-flight runs never miss.
PARTS_MIN_KEPT_AGE = timedelta(hours=2)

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
    """

    path: str
    closure: str
    run: str
    sha: str
    parts: tuple[dict[str, Any], ...] = ()
    facts: Mapping[str, Any] = field(default_factory=dict, compare=False, repr=False)
    since: str = field(default="", compare=False, repr=False)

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
        label: The leg's label (``test-ubuntu-latest-3.14``), the key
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
class Rollup:
    """One package's pre-folded ``contexts = false`` measurement on one leg.

    Attributes:
        package: Owning package path (``packages/workshop`` or ``tests``).
        units: Exact mapping from constituent unit path to validity key folded
            into this rollup.
        parts: Stored-form parts (``contexts = []``, no ``reached``), one per
            measurer, referencing shared `FACTS` blobs.
        facts: Fixed facts *parts* name, shared with the record's facts table.
    """

    package: str
    units: Mapping[str, str]
    parts: tuple[dict[str, Any], ...] = ()
    facts: Mapping[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @property
    def named(self) -> dict[str, str]:
        """The fixed facts *parts* name, each with a file's digest."""
        found: dict[str, str] = {}
        for part in self.parts:
            for name, content in facts_names(part).items():
                found.setdefault(name, content)
        return found


@dataclass(frozen=True)
class Record:
    """A base's record on one leg, as read.

    Attributes:
        units: The recorded units by path: the loaded current rows.
        skipped: The rows that are not units, named; printing one
            gives the line.
        failed: Whether the record could not be read at all.
        reason: Why it could not, in the store's wording.
        kept: The rows writes replaced or removed, by file name, kept
            for `KEPT_FOR` from the write that kept each.
        read_kept: Reads a kept row by its name, for `at`; ``None``
            when the record was not read from the store.
        facts: The fixed facts read, by name: the ones loaded rows or
            rollups name, and a kept row's once it is read.
        held_facts: The name of every fixed facts file the record
            holds, read or not.
        rollups: Loaded per-package rollups by owning package path.
        held_rollups: The name of every rollup file the record holds.
        unread_rows: Current row filenames not yet read in lazy rollup mode.
    """

    units: dict[str, Unit]
    skipped: tuple[git.Skipped, ...] = ()
    failed: bool = False
    reason: str = ""
    kept: tuple[Kept, ...] = ()
    read_kept: Callable[[str], Unit | None] | None = field(
        default=None, compare=False, repr=False
    )
    preload_kept: Callable[[Collection[str]], None] | None = field(
        default=None, compare=False, repr=False
    )
    facts: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)
    held_facts: tuple[str, ...] = ()
    rollups: dict[str, Rollup] = field(default_factory=dict)
    held_rollups: tuple[str, ...] = ()
    unread_rows: set[str] = field(default_factory=set, compare=False, repr=False)
    preload_rows: Callable[[Collection[str]], None] | None = field(
        default=None, compare=False, repr=False
    )
    preload_facts: Callable[[Collection[str]], str] | None = field(
        default=None, compare=False, repr=False
    )

    def all_row_names(self) -> frozenset[str]:
        """Every current row filename held by this record (loaded or unread)."""
        return frozenset(self.unread_rows) | frozenset(
            row_name(path) for path in self.units
        )

    def warm_rows(self, paths: Iterable[str]) -> None:
        """Batch-load unread current rows for unit *paths*."""
        if self.preload_rows is None or not self.unread_rows:
            return
        wanted = {row_name(path) for path in paths} & self.unread_rows
        if wanted:
            self.preload_rows(frozenset(wanted))

    def warm_row_files(self, names: Iterable[str]) -> None:
        """Batch-load unread current rows by their ref file *names*."""
        if self.preload_rows is None or not self.unread_rows:
            return
        wanted = set(names) & self.unread_rows
        if wanted:
            self.preload_rows(frozenset(wanted))

    def warm_facts(self, names: Iterable[str]) -> str:
        """Batch-load fixed facts in *names* not yet held in ``self.facts``."""
        if self.preload_facts is None:
            return ""
        missing = {name for name in names if name not in self.facts}
        return self.preload_facts(frozenset(missing)) if missing else ""

    def warm_kept(self, wanted: Iterable[tuple[str, str]]) -> None:
        """Batch-load the newest kept row for each ``(path, closure)`` miss."""
        if self.preload_kept is None or not self.kept:
            return
        needed_pairs = {
            (git.slug(path), closure)
            for path, closure in wanted
            if closure
            and ((cur := self.units.get(path)) is None or cur.closure != closure)
        }
        newest_by_pair = {
            (item.slug, item.closure): item.name
            for item in sorted(self.kept, key=attrgetter("name"))
            if item.unit is None and (item.slug, item.closure) in needed_pairs
        }
        if newest_by_pair:
            self.preload_kept(frozenset(newest_by_pair.values()))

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
        """The names of the kept rows to drop at *now*.

        Drops rows older than `KEPT_FOR`, rows with an unparseable stamp or
        shape, duplicate older stamps for the same `(unit, closure)` (even
        within `PARTS_MIN_KEPT_AGE`), and aged rows (at least
        `PARTS_MIN_KEPT_AGE` old) beyond `KEEP_PARTS_CLOSURES` distinct
        closures per unit. The newest row for each distinct closure younger
        than `PARTS_MIN_KEPT_AGE` is always retained.
        """
        drop = _expired_kept_names(self.kept, now)
        return [kept.name for kept in self.kept if kept.name in drop]

    def stale(self, current: Iterable[str]) -> list[str]:
        """The row names to drop: units outside *current*, and rows that are no unit.

        A stale row is a unit that no longer exists, or a row the
        reader could not take as a unit at all.
        """
        keep = {row_name(path) for path in current}
        names = [row_name(path) for path in self.units if row_name(path) not in keep]
        names.extend(sorted(name for name in self.unread_rows if name not in keep))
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

#: Pattern extracting the leading distribution name from a PEP 508 requirement.
_REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")

#: Maximum number of `(pyproject_oid, uv_lock_oid)` commits kept in the root-pin cache.
_ROOT_PINS_CACHE_MAX = 32


@dataclass(frozen=True)
class _ParsedRootPins:
    """Parsed root ``pyproject.toml`` and ``uv.lock`` cached per commit blob pair."""

    pyproject: Mapping[str, Any] | None
    pyproject_malformed: bool
    lock_settings: Mapping[str, Any] | None
    lock_by_name: Mapping[str, tuple[Mapping[str, Any], ...]]
    lock_malformed: bool


_ROOT_PINS_CACHE: dict[tuple[str, str], _ParsedRootPins] = {}


def _expired_kept_names(kept_items: Sequence[Kept], now: datetime) -> set[str]:
    """Kept row names to drop at *now* under TTL, in-flight floor, and closure cap."""
    moment = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    drop: set[str] = set()
    by_slug: dict[str, list[tuple[datetime, str, str]]] = {}
    for item in kept_items:
        when = item.when
        closure_key = item.closure
        slug = item.slug
        if (
            when is None
            or not closure_key
            or not slug
            or not item.name.endswith(".json")
            or moment - when > KEPT_FOR
        ):
            drop.add(item.name)
            continue
        by_slug.setdefault(slug, []).append((when, closure_key, item.name))

    for entries in by_slug.values():
        young: list[tuple[datetime, str, str]] = []
        aged: list[tuple[datetime, str, str]] = []
        for entry in entries:
            if moment - entry[0] < PARTS_MIN_KEPT_AGE:
                young.append(entry)
            else:
                aged.append(entry)
        young.sort(key=lambda item: (item[0], item[2]), reverse=True)
        young_closures: set[str] = set()
        for _when, closure_key, name in young:
            if closure_key in young_closures:
                drop.add(name)
            else:
                young_closures.add(closure_key)
        budget = max(0, KEEP_PARTS_CLOSURES - len(young_closures))
        seen = set(young_closures)
        added = 0
        aged.sort(key=lambda item: (item[0], item[2]), reverse=True)
        for _when, closure_key, name in aged:
            if closure_key in seen:
                drop.add(name)
            elif added < budget:
                seen.add(closure_key)
                added += 1
            else:
                drop.add(name)
    return drop


def _norm_dist_name(name: str) -> str:
    """Normalize a Python distribution name to PEP 503 lowercase-hyphen form."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_dist_name(spec: str) -> str:
    """Normalized leading distribution name of a PEP 508 requirement, or empty."""
    match = _REQ_NAME_RE.match(spec)
    return _norm_dist_name(match.group(1)) if match else ""


def _as_dict(value: object) -> dict[str, Any]:
    """Return a shallow ``dict`` copy when *value* is a mapping, else empty."""
    return dict(cast("Mapping[str, Any]", value)) if isinstance(value, Mapping) else {}


def _is_workspace_source(value: object) -> bool:
    """Whether a ``[tool.uv.sources]`` value points at a workspace member."""
    items = value if isinstance(value, list) else [value]
    return any(
        isinstance(item, Mapping)
        and cast("Mapping[str, Any]", item).get("workspace") is True
        for item in items
    )


def _load_root_pins(root: Path, pyproject_oid: str, lock_oid: str) -> _ParsedRootPins:
    """Parse ``HEAD``'s root ``pyproject.toml`` and ``uv.lock`` once per blob pair."""
    cache_key = (pyproject_oid, lock_oid)
    cached = _ROOT_PINS_CACHE.get(cache_key)
    if cached is not None:
        return cached

    pyproject: Mapping[str, Any] | None = None
    pyproject_malformed = False
    if pyproject_oid:
        text = git.file_at(root, "HEAD", "pyproject.toml")
        try:
            pyproject = parse_toml_text(text)
        except TOMLDecodeError:
            pyproject_malformed = True

    lock_settings: Mapping[str, Any] | None = None
    lock_by_name_lists: dict[str, list[Mapping[str, Any]]] = {}
    lock_malformed = False
    if lock_oid:
        text = git.file_at(root, "HEAD", "uv.lock")
        try:
            loaded_lock = parse_toml_text(text)
        except TOMLDecodeError:
            lock_malformed = True
        else:
            lock_settings = {
                key: loaded_lock[key]
                for key in sorted(loaded_lock)
                if key not in ("package", "manifest")
            }
            raw_packages = loaded_lock.get("package")
            for raw_entry in raw_packages if isinstance(raw_packages, list) else ():
                raw_name = (
                    cast("Mapping[str, Any]", raw_entry).get("name")
                    if isinstance(raw_entry, Mapping)
                    else None
                )
                if isinstance(raw_name, str) and raw_name:
                    lock_by_name_lists.setdefault(_norm_dist_name(raw_name), []).append(
                        cast("Mapping[str, Any]", raw_entry)
                    )

    parsed = _ParsedRootPins(
        pyproject=pyproject,
        pyproject_malformed=pyproject_malformed,
        lock_settings=lock_settings,
        lock_by_name={k: tuple(v) for k, v in lock_by_name_lists.items()},
        lock_malformed=lock_malformed,
    )
    if len(_ROOT_PINS_CACHE) >= _ROOT_PINS_CACHE_MAX:
        _ROOT_PINS_CACHE.pop(next(iter(_ROOT_PINS_CACHE)))
    _ROOT_PINS_CACHE[cache_key] = parsed
    return parsed


def _lock_entry_key(entry: Mapping[str, Any]) -> tuple[str, str, str]:
    """Stable identity of one ``uv.lock`` ``[[package]]`` entry."""
    source = json.dumps(
        entry.get("source") or {}, sort_keys=True, separators=(",", ":")
    )
    return (str(entry.get("name", "")), str(entry.get("version", "")), source)


def _lock_entry_deps(entry: Mapping[str, Any]) -> list[str]:
    """Direct dependency distribution names across runtime, optional, and dev groups."""
    deps: list[Any] = (
        list(raw) if isinstance(raw := entry.get("dependencies"), list) else []
    )
    for section in ("optional-dependencies", "dev-dependencies"):
        for group in _as_dict(entry.get(section)).values():
            if isinstance(group, list):
                deps.extend(group)
    return [
        dep_name
        for dep in deps
        if isinstance(dep, Mapping)
        and isinstance(dep_name := cast("Mapping[str, Any]", dep).get("name"), str)
        and dep_name
    ]


def _lock_closure_digest(
    parsed: _ParsedRootPins,
    members: tuple[Package, ...],
    package: Package,
) -> tuple[str | None, frozenset[str]]:
    """Closure-scoped ``uv.lock`` digest and reachable dist names, or ``None``."""
    if parsed.lock_malformed or parsed.lock_settings is None:
        return None, frozenset()
    own_name = _norm_dist_name(package.name) if package.name else ""
    if not own_name or own_name not in parsed.lock_by_name:
        return None, frozenset()

    seen: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    queue: deque[Mapping[str, Any]] = deque()
    for member in members:
        norm = _norm_dist_name(member.name) if member.name else ""
        for entry in parsed.lock_by_name.get(norm, ()):
            ekey = _lock_entry_key(entry)
            if ekey not in seen:
                seen[ekey] = entry
                queue.append(entry)
    while queue:
        current = queue.popleft()
        for dep_name in _lock_entry_deps(current):
            for entry in parsed.lock_by_name.get(_norm_dist_name(dep_name), ()):
                ekey = _lock_entry_key(entry)
                if ekey not in seen:
                    seen[ekey] = entry
                    queue.append(entry)

    payload = {
        "packages": [seen[k] for k in sorted(seen)],
        "settings": parsed.lock_settings,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    reachable = frozenset(_norm_dist_name(k[0]) for k in seen)
    return digest, reachable


def _normalize_relpath(raw: str) -> str:
    """Normalise a relative path without stripping leading dots from dotfiles."""
    norm = raw.replace("\\", "/")
    while norm.startswith(("./", "/")):
        norm = norm[2:] if norm.startswith("./") else norm[1:]
    return "" if norm == "." else norm


def _filter_workspace_members(
    raw_members: list[Any], closure_paths: frozenset[str]
) -> list[Any]:
    """Keep glob/non-string members and literal paths inside *closure_paths*."""
    kept: list[Any] = []
    for item in raw_members:
        if not isinstance(item, str) or any(ch in item for ch in "*?["):
            kept.append(item)
        else:
            norm_path = _normalize_relpath(item)
            if norm_path in closure_paths:
                kept.append(norm_path)
    return sorted(kept, key=lambda val: (not isinstance(val, str), str(val)))


def _pyproject_closure_digest(
    data: Mapping[str, Any],
    *,
    closure_paths: frozenset[str],
    closure_names: frozenset[str],
    all_member_names: frozenset[str],
    reachable_names: frozenset[str],
) -> str:
    """Closure-scoped digest of root ``pyproject.toml``."""
    tool = _as_dict(data.get("tool"))
    uv = _as_dict(tool.get("uv"))
    sources = _as_dict(uv.get("sources"))
    workspace_dists = set(all_member_names) | {
        _norm_dist_name(key)
        for key, val in sources.items()
        if _is_workspace_source(val)
    }

    filtered = dict(data)
    if isinstance(data.get("tool"), Mapping):
        if isinstance(tool.get("uv"), Mapping):
            ws = _as_dict(uv.get("workspace"))
            raw_members = ws.get("members")
            if isinstance(uv.get("workspace"), Mapping) and isinstance(
                raw_members, list
            ):
                ws["members"] = _filter_workspace_members(raw_members, closure_paths)
                uv["workspace"] = ws
            if isinstance(uv.get("sources"), Mapping):
                uv["sources"] = {
                    key: val
                    for key, val in sources.items()
                    if (norm_key := _norm_dist_name(key)) in closure_names
                    or not (_is_workspace_source(val) or norm_key in workspace_dists)
                }
            if isinstance(uv.get("exclude-newer-package"), Mapping):
                allowed_enp = closure_names | reachable_names
                kept_enp = {
                    key: val
                    for key, val in _as_dict(uv.get("exclude-newer-package")).items()
                    if _norm_dist_name(key) in allowed_enp
                }
                if kept_enp:
                    uv["exclude-newer-package"] = kept_enp
                else:
                    uv.pop("exclude-newer-package", None)
            tool["uv"] = uv
        filtered["tool"] = tool

    if isinstance(data.get("dependency-groups"), Mapping):
        groups = _as_dict(data.get("dependency-groups"))
        raw_dev = groups.get("dev")
        if isinstance(raw_dev, list):
            groups["dev"] = [
                item
                for item in raw_dev
                if not (
                    isinstance(item, str)
                    and (req_name := _requirement_dist_name(item))
                    and req_name not in closure_names
                    and req_name in workspace_dists
                )
            ]
        filtered["dependency-groups"] = groups

    canonical = json.dumps(filtered, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def closure_id(root: Path, packages: tuple[Package, ...], package: Package) -> str:
    """The identity of *package*'s suite inputs at ``HEAD``.

    A digest over *package*'s own directory tree id, the runtime entries of
    each strict dependency in its closure (excluding ``tests/`` and ``docs/``,
    so test-only or documentation edits in a dependency never invalidate
    downstream suites), and closure-scoped digests of `ROOT_PINS` computed
    from ``HEAD``'s ``pyproject.toml`` and ``uv.lock`` (falling back to raw
    blob ids when TOML is malformed or *package* is absent from the lock). A
    root pin the tree lacks contributes nothing.

    The workspace's own tests reach any package, so their identity is
    every package's tree, their own directory's tree, and the raw root
    pin blob ids.

    Raises:
        GitError: When a closure directory is not in ``HEAD``.
    """
    members: tuple[Package, ...] = ()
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
    if package.path == WORKSPACE_TESTS:
        parts.extend(f"{pin}={ids[pin]}" for pin in ROOT_PINS if pin in ids)
    else:
        pyproject_oid = ids.get("pyproject.toml", "")
        lock_oid = ids.get("uv.lock", "")
        if pyproject_oid or lock_oid:
            parsed = _load_root_pins(root, pyproject_oid, lock_oid)
            lock_digest, reachable = (
                _lock_closure_digest(parsed, members, package)
                if lock_oid
                else (None, frozenset())
            )
            if pyproject_oid:
                if parsed.pyproject_malformed or parsed.pyproject is None:
                    parts.append(f"pyproject.toml={pyproject_oid}")
                else:
                    closure_paths = frozenset(
                        _normalize_relpath(m.path) for m in members
                    )
                    closure_names = frozenset(
                        _norm_dist_name(m.name) for m in members if m.name
                    )
                    all_member_names = frozenset(
                        _norm_dist_name(p.name) for p in packages if p.name
                    )
                    pp_digest = _pyproject_closure_digest(
                        parsed.pyproject,
                        closure_paths=closure_paths,
                        closure_names=closure_names,
                        all_member_names=all_member_names,
                        reachable_names=reachable,
                    )
                    parts.append(f"pyproject.toml={pp_digest}")
            if lock_oid:
                parts.append(
                    f"uv.lock={lock_digest if lock_digest is not None else lock_oid}"
                )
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


def rollup_fields(rollup: Rollup) -> dict[str, Any]:
    """*rollup* as a ref row holds it: owning package, unit keys, and stored parts."""
    return {
        "package": rollup.package,
        "units": dict(sorted(rollup.units.items())),
        "parts": list(rollup.parts),
    }


def _parse_rollup(
    raw: Any, *, facts: Mapping[str, Any] | None = None
) -> tuple[Rollup | None, str]:
    """Parse a stored rollup row; returns ``(None, why)`` when malformed."""
    if not isinstance(raw, dict):
        return None, "carries no rollup"
    pkg = raw.get("package")
    units_raw = raw.get("units")
    parts = raw.get("parts")
    if (
        not isinstance(pkg, str)
        or not pkg
        or not isinstance(units_raw, dict)
        or not isinstance(parts, list)
    ):
        return None, "carries no rollup"
    units: dict[str, str] = {}
    for key, val in units_raw.items():
        if not isinstance(key, str) or not key or not isinstance(val, str):
            return None, "carries invalid rollup unit keys"
        units[key] = val
    for part in parts:
        if not isinstance(part, dict):
            return None, "carries no rollup"
        version = part.get("format")
        if version != FORMAT:
            return None, (
                f"holds a part of format {version!r}, and this workshop reads"
                f" format {FORMAT}"
            )
    return (
        Rollup(
            package=pkg,
            units=units,
            parts=tuple(parts),
            facts=facts if facts is not None else {},
        ),
        "",
    )


def _clamp_presence_entry(entry: Entry) -> Entry:
    """Clamp line and branch counts to 1 for presence measurers."""
    return Entry(
        digest=entry.digest,
        statements=entry.statements,
        counts=dict.fromkeys(entry.counts, 1),
        excluded=entry.excluded,
        spans=entry.spans,
        branches=tuple(
            Branch(b.source, b.target, b.index, 1 if b.taken > 0 else 0, b.why)
            for b in entry.branches
        ),
        branch_counts=entry.branch_counts,
        regions=entry.regions,
        reached={},
        ranges=entry.ranges,
    )


def build_rollup(
    package_path: str,
    units: Mapping[str, Unit],
    *,
    facts_cache: MutableMapping[Any, Any] | None = None,
    stored_facts_cache: MutableMapping[tuple[Any, ...], tuple[str, dict[str, Any]]]
    | None = None,
) -> Rollup | None:
    """Fold *units* of *package_path* into one ``contexts = false`` stored `Rollup`.

    Returns ``None`` when any constituent part fails to decode or when
    constituent units disagree on a file's content digest (leaving that
    package to fold from its individual unit rows during `combine_union`).
    """
    unit_keys_map = {path: unit.closure for path, unit in sorted(units.items())}
    decoded: list[Part] = []
    for path, unit in sorted(units.items()):
        for index, raw in enumerate(unit.parts):
            try:
                part = from_stored(
                    raw,
                    unit.facts,
                    source=f"rollup {package_path}, {path}, part {index}",
                    contexts=False,
                    facts_cache=facts_cache,
                )
            except PartError:
                return None
            decoded.append(part)
    if not decoded:
        return Rollup(package_path, unit_keys_map, (), {})
    combined = merge(decoded, contexts=False)
    if combined.left_out:
        return None
    by_measurer: dict[Measurer, dict[str, Entry]] = {}
    for name, merged in combined.files.items():
        entry = (
            _clamp_presence_entry(merged.entry)
            if merged.measurer.counts == PRESENCE
            else merged.entry
        )
        by_measurer.setdefault(merged.measurer, {})[name] = entry
    held_parts: list[dict[str, Any]] = []
    facts: dict[str, Any] = {}
    for measurer, files_map in sorted(
        by_measurer.items(), key=lambda item: item[0].identity
    ):
        kept, named = stored(
            Part(package_path, measurer, files_map, ()),
            facts_cache=stored_facts_cache,
        )
        held_parts.append(kept)
        facts.update(named)
    return Rollup(package_path, unit_keys_map, tuple(held_parts), facts)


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
                    units[path] = {
                        **{k: v for k, v in entry.items() if k != "owner_closure"},
                        "unit": path,
                        "parts": [],
                    }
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


def valid_row_names(root: Path, *, leg: str) -> frozenset[str] | None:
    """Current valid coverage row file names on *leg* for *root*'s workspace.

    Used by ``ci.proved-parts.valid-rows`` when promoting branch coverage parts
    onto ``main`` so deleted test files and retired package-level units are
    demoted to kept rows instead of lingering on ``main``. Returns ``None``
    when *root* holds no workspace contract.
    """
    from livery.extensions.coverage._leg import expand_units, leg_units_of
    from livery.workshop import discover_packages

    if not (root / "workshop.toml").is_file():
        return None
    packages = discover_packages(root)
    units = expand_units(root, leg_units_of(root, packages, leg=leg), leg=leg)
    return frozenset(row_name(unit.path) for unit in units)


def valid_rows_providers(
    root: Path,
) -> dict[str, Callable[..., frozenset[str] | None]]:
    """Answer ``ci.proved-parts.valid-rows`` for `EXTENSION`."""
    del root
    return {EXTENSION: valid_row_names}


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
        if slug == "static":
            continue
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
    rollups_only: bool = False,
) -> Record:
    """*base*'s record on *leg*, main's by default: every recorded unit, in one read.

    An absent record is no units and no failure; a record the store
    could not read is a failure with its reason; a row that is not a
    unit is skipped and named, and the rest stand. With *rollups_only*,
    only ``rollups/<pkg-slug>.json`` files are read up front and current
    unit rows stay in ``Record.unread_rows`` until lazily loaded via
    `Record.warm_rows`, keeping unchanged packages' item rows unread.
    Otherwise the current rows alone are read, then the fixed facts they
    name: a row naming facts the record does not hold is skipped, naming
    the facts and the content, so its unit is a miss and is measured
    afresh. A row named by its unit, closure and moment (`kept_name`) is
    a kept one, named in the record and read, with its facts, only when
    the union asks for it (`Record.at`), or when *before* bounds the read
    and a unit's current row moved or disappeared at or after *before*.
    """
    if not leg:
        return Record({}, failed=True, reason="this leg has no label")
    if not base:
        return Record({}, failed=True, reason="no branch to read a record for")
    series = record_series(leg, base)
    store = state_store(root)
    selector = _is_rollup if rollups_only else _current_row
    found = series.rows(store, only=selector)
    if found.failed:
        return Record({}, failed=True, reason=found.reason)
    facts: dict[str, Any] = {}
    units: dict[str, Unit] = {}
    rollups: dict[str, Rollup] = {}
    skipped = list(found.skipped) if not rollups_only else []
    held = tuple(name for name in found.unread if series.blob(name))
    unread_rows: set[str] = (
        {name for name in found.unread if _current_row(name)} if rollups_only else set()
    )
    held_rollups = tuple(
        sorted(
            name
            for name in (
                *found.unread,
                *(row.name for row in found.rows),
                *(item.name for item in found.skipped),
            )
            if _is_rollup(name)
        )
    )
    kept = tuple(
        Kept(name)
        for name in found.unread
        if not series.blob(name) and not _is_rollup(name) and name not in unread_rows
    )
    present_fact_names = {_facts_named_by(name) for name in held}
    if rollups_only:
        for row in found.rows:
            rollup, _why = _parse_rollup(row.data, facts=facts)
            if rollup is not None and all(
                fname in present_fact_names for fname in rollup.named
            ):
                rollups[rollup.package] = rollup
    else:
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
                        or (kept_unit := _parse_unit(kept_row.data, facts=facts)[0])
                        is None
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
            present_facts = present_fact_names
        for path, unit in sorted(units.items()):
            missing = sorted(name for name in unit.named if name not in present_facts)
            if missing:
                skipped.append(git.Skipped(row_name(path), _no_facts(unit, missing[0])))
                del units[path]

    def preload_rows(names: Collection[str]) -> None:
        missing_names = set(names) & unread_rows
        if not missing_names:
            return
        batch = series.rows(store, only=missing_names.__contains__)
        if batch.failed:
            return
        unread_rows.difference_update(missing_names)
        parsed_units: dict[str, Unit] = {}
        for row in batch.rows:
            unit, _why = _parse_unit(row.data, facts=facts)
            if unit is not None:
                parsed_units[unit.path] = unit
        if (
            parsed_units
            and load_facts
            and _read_facts(series, store, facts, parsed_units.values())
        ):
            return
        check_set = set(facts) if load_facts else present_fact_names
        for path, unit in parsed_units.items():
            if all(fname in check_set for fname in unit.named):
                units[path] = unit

    def preload_facts(names: Collection[str]) -> str:
        wanted = {facts_file(name) for name in names if name not in facts}
        if not wanted:
            return ""
        found_facts = series.rows(store, only=wanted.__contains__)
        if found_facts.failed:
            return found_facts.reason
        for file, text in found_facts.blobs.items():
            try:
                facts[_facts_named_by(file)] = json.loads(text)
            except ValueError:
                continue
        return ""

    kept_cache: dict[str, Unit | None] = {}

    def preload_kept(names: Collection[str]) -> None:
        missing_names = {name for name in names if name not in kept_cache}
        if not missing_names:
            return
        batch = series.rows(store, only=missing_names.__contains__)
        if batch.failed:
            return
        parsed_units = {
            row.name: unit
            for row in batch.rows
            if (unit := _parse_unit(row.data, facts=facts)[0]) is not None
        }
        if parsed_units and _read_facts(series, store, facts, parsed_units.values()):
            return
        for name in missing_names:
            unit = parsed_units.get(name)
            kept_cache[name] = (
                unit
                if unit is not None and all(fname in facts for fname in unit.named)
                else None
            )

    def read_kept(name: str) -> Unit | None:
        if name not in kept_cache:
            preload_kept((name,))
        return kept_cache.get(name)

    return Record(
        units,
        tuple(skipped),
        kept=kept,
        read_kept=read_kept,
        preload_kept=preload_kept,
        facts=facts,
        held_facts=held,
        rollups=rollups,
        held_rollups=held_rollups,
        unread_rows=unread_rows,
        preload_rows=preload_rows,
        preload_facts=preload_facts,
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
    rollups: Mapping[str, Rollup] | None = None,
) -> str:
    """Write the *fresh* units and *rollups* onto *base*'s record on *leg*.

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
    refuses the write, since what it would keep is unknown. When *held*
    was opened in lazy rollup mode (non-empty ``unread_rows``), only the
    rows touched by *fresh* or *remove* are loaded and existing
    ``blobs/facts/`` stay intact for the janitor to sweep.

    Each entry in *rollups* writes ``rollups/<pkg-slug>.json`` beside the
    unit rows and shares the record's `FACTS` blobs. Any existing rollup
    whose package was modified by *fresh* or *remove* without a fresh
    entry in *rollups* is removed so stale rollups never linger.
    """
    if not leg:
        return "refusing: the leg has no label, so the record has no key"
    if run.is_fork_pr:
        return "refusing: a fork pull request is read-only and never writes records"
    if not base:
        return "refusing: no branch to write a record for"
    if base == MAIN and (run.event != "push" or is_queue_branch(run.ref)):
        return (
            f"refusing: a {run.event or 'local'} run reads {MAIN}'s record"
            " and never writes it"
        )
    if base != MAIN:
        is_own_pr = run.event == "pull_request" and run.head_ref == base
        is_own_queue_push = (
            run.event == "push"
            and is_queue_branch(run.ref)
            and run.ref.removeprefix("refs/heads/") == base
        )
        if not (is_own_pr or is_own_queue_push):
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
    removed = list(remove)
    if current.unread_rows:
        current.warm_rows(fresh.keys())
        current.warm_row_files(removed)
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
    removed_set = set(removed)
    rows: dict[str, dict[str, Any]] = {}
    for path, unit in sorted(fresh.items()):
        prior = current.units.get(path) or like.get(path)
        since = (
            prior.since
            if prior is not None and prior.closure == unit.closure and prior.since
            else (unit.since or stamp)
        )
        rows[row_name(path)] = unit_fields(replace(unit, since=since))
    written_rollups = dict(rollups or {})
    for pkg_path, rollup in sorted(written_rollups.items()):
        rows[rollup_name(pkg_path)] = rollup_fields(rollup)
    named: dict[str, str] = {}
    for unit in fresh.values():
        named.update(unit.named)
    for rollup in written_rollups.values():
        named.update(rollup.named)
    touched_pkgs = {_owner_package_path(path) for path in fresh}
    for path, unit in sorted(current.units.items()):
        replaced = path in fresh and fresh[path].closure != unit.closure
        dropped = path not in fresh and row_name(path) in removed_set
        if replaced or dropped:
            rows[kept_name(path, unit.closure, moment)] = unit_fields(unit)
        if dropped:
            touched_pkgs.add(_owner_package_path(path))
        if replaced or path not in fresh:
            # The row stands, or stays as a kept row: its facts stay.
            named.update(unit.named)
    held_rollup_set = set(current.held_rollups)
    for pkg_path in sorted(touched_pkgs):
        rname = rollup_name(pkg_path)
        if (
            pkg_path not in written_rollups
            and rname in held_rollup_set
            and rname not in removed_set
        ):
            removed.append(rname)
            removed_set.add(rname)
    new_kept = tuple(
        Kept(name) for name in rows if not _current_row(name) and not _is_rollup(name)
    )
    drop_kept = _expired_kept_names((*current.kept, *new_kept), moment)
    removed += [kept.name for kept in current.kept if kept.name in drop_kept]
    series = record_series(leg, base)
    store = state_store(root)
    partial_current = bool(current.unread_rows)
    if not partial_current:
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
    for rollup in written_rollups.values():
        table.update(rollup.facts)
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
    if not partial_current:
        removed += sorted(
            file for file in on_record if _facts_named_by(file) not in named
        )
    return series.put(
        store,
        rows,
        message=f"coverage: {base}'s record on {leg} by run {run.run_id}",
        remove=removed,
        blobs=blobs,
    )
