"""A check leg's shard: its spelling, its share of the items, and the durations.

A platform's check leg may run as several shards, each on a runner of
its own, each running a share of the items a test step partitions;
pytest's items are test files. A shard is spelled ``<i>of<n>`` at the
end of the leg's label, ``check-<os>-<python>-2of4``;
the label without it is the platform leg, the key every record below
the gate job's fold is kept by. [livery.workshop.Shard][] parses and
spells one, [livery.workshop.platform_leg][] and
[livery.workshop._shard.shard_of][] split a label.

The share is a function of its inputs: [livery.workshop.partition][]
packs the items longest first into the shard with the least summed
seconds, the first shard's sum starting at the head, so every shard of
a run computes the same partition from the same set, the same
durations and the same head, and every item lands in exactly one
shard. The durations and the head are the medians
[livery.workshop._shard.read_durations][] takes over the newest rows of the
platform leg's series in the [livery.workshop._shard.DURATIONS][] family,
bounded by the checkout's committer time
([livery.workshop.checkout_time][]) so a row written while the run is
in flight reaches no shard. A shard leaves what it partitioned in
`SHARD_FILE`, under the checkout's ``.workshop/`` directory
([livery.workshop._shard.leave_shard][]), and the gate job reads it back
([livery.workshop._shard.read_shard][]) to prove the shards of a platform
partitioned one set from one row.
"""

from __future__ import annotations

import hashlib
import json
import re
import statistics
import threading
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from livery import git
from livery.workshop._ci_context import state_store

#: The durations rows' schema. A reader skips a row of another version
#: and names it; a new field is the same version, a changed meaning is
#: the next.
SCHEMA = 1

#: How many rows a platform leg's durations series keeps. Kept well above
#: `LOOKBACK` so concurrent runs writing new rows never evict a row that
#: an in-flight run's shards are reading under their checkout bound.
WINDOW = 30

#: How many newest rows before the checkout bound `read_durations` scans
#: when collecting up to `NEWEST` observations per item. Staying well below
#: `WINDOW` guarantees every shard and top-up step in a run reads the exact
#: same rows list even when other runs append to the series mid-flight.
LOOKBACK = 15

#: How many of the newest rows before the bound a read takes the
#: median over.
NEWEST = 5

#: The file a shard leaves under the checkout's ``.workshop/``
#: directory, which git ignores, naming the shard it ran, the digest of
#: the set it partitioned, its own items, the rows it read and the
#: bound it read them under.
SHARD_FILE = ".workshop/fm-shard.json"

_SPELLING = re.compile(r"^(\d+)of(\d+)$")
_TAIL = re.compile(r"^(?P<leg>.+)-(?P<shard>\d+of\d+)$")


@dataclass(frozen=True)
class Shard:
    """One shard of a leg: which of how many, spelled ``<i>of<n>``.

    Attributes:
        index: The shard's number, from 1.
        count: How many shards the leg runs as.

    Raises:
        ValueError: When the count is below 1, the index below 1, or
            the index above the count.
    """

    index: int
    count: int

    def __post_init__(self) -> None:
        why = _unsound(self.index, self.count)
        if why:
            raise ValueError(f"shard {self.index} of {self.count}: {why}")

    @classmethod
    def parse(cls, text: str) -> Shard:
        """The shard *text* spells, ``2of4``.

        Raises:
            ValueError: When *text* is not of the form, naming it.
        """
        matched = _SPELLING.match(text)
        if matched is None:
            raise ValueError(
                f"{text!r} is not a shard; a shard is spelled <i>of<n>, such as 2of4"
            )
        index, count = int(matched.group(1)), int(matched.group(2))
        why = _unsound(index, count)
        if why:
            raise ValueError(f"{text!r} is not a shard: {why}")
        return cls(index, count)

    @property
    def first(self) -> bool:
        """Whether this is the first shard, the one that runs what is not split."""
        return self.index == 1

    def __str__(self) -> str:
        return f"{self.index}of{self.count}"


def _unsound(index: int, count: int) -> str:
    if count < 1:
        return "the count is at least 1"
    if index < 1:
        return "the index counts from 1"
    if index > count:
        return "the index is at most the count"
    return ""


#: The one shard of a leg that is not split.
ONE = Shard(1, 1)


def platform_leg(label: str) -> str:
    """The leg *label* without its shard; a label without one is returned as it is.

    ``check-windows-latest-3.14-2of4`` gives ``check-windows-latest-3.14``.
    """
    matched = _TAIL.match(label)
    return matched.group("leg") if matched else label


def shard_of(label: str) -> Shard:
    """The shard the leg *label* ends in; `ONE` when it ends in none.

    Raises:
        ValueError: When the label ends in a shard spelling outside the
            form, such as ``0of2``, naming it.
    """
    matched = _TAIL.match(label)
    return Shard.parse(matched.group("shard")) if matched else ONE


def partition(
    items: Iterable[str],
    durations: Mapping[str, float],
    count: int,
    *,
    head: float = 0.0,
) -> tuple[tuple[str, ...], ...]:
    """Pack *items* into *count* shards by their *durations*, every item in exactly one.

    The items go longest first, ties by name, each into the shard with
    the least summed seconds so far, ties to the lowest shard. The
    first shard's sum starts at *head* seconds, the time of the steps
    it runs that the other shards leave to it, so its share of the
    items is lighter by about that much; a head above every other
    shard's final sum leaves the first shard no item. An item
    *durations* does not name weighs the median of the named
    durations, or one second when none are named. The result is a
    function of the set, the durations and the head alone: the same
    whatever order *items* comes in, and an item given twice is one
    item. With more shards than items the surplus shards are empty.

    Returns:
        One tuple of items per shard, in the order the items were
        packed.

    Raises:
        ValueError: When *count* is below 1, or *head* is below 0.
    """
    if count < 1:
        raise ValueError(f"count is {count}; a partition has at least one shard")
    if head < 0:
        raise ValueError(f"head is {head}; a head is at least 0 seconds")
    named = [float(seconds) for seconds in durations.values()]
    fill = statistics.median(named) if named else 1.0

    def weight(name: str) -> float:
        seconds = durations.get(name)
        return float(seconds) if seconds is not None else fill

    ordered = sorted(set(items), key=lambda name: (-weight(name), name))
    shards: list[list[str]] = [[] for _ in range(count)]
    sums = [0.0] * count
    sums[0] = float(head)
    for name in ordered:
        at = min(range(count), key=lambda index: (sums[index], index))
        shards[at].append(name)
        sums[at] += weight(name)
    return tuple(tuple(shard) for shard in shards)


def files_digest(files: Iterable[str]) -> str:
    """A hex digest of the sorted names in *files*.

    Two shards that partitioned one set have one digest, so the gate
    job can prove they did.
    """
    text = "\n".join(sorted(set(files)))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _current_legs(root: Path) -> set[tuple[str, ...]] | None:
    """The keys the matrix produces, one per check leg; ``None`` when unknown.

    The contract or the matrix cannot be read, and then the janitor
    drops nothing.
    """
    from livery.workshop import check_legs, optional_check_legs
    from livery.workshop._variants import BASE_LEG

    try:
        legs = [*check_legs(root), *optional_check_legs(root)]
    except (Exception, SystemExit):
        return None
    return {(git.slug(leg),) for leg in legs} | {(BASE_LEG,)}


#: Directory holding ephemeral per-run plan metadata uploaded as the
#: ``plan-meta`` artifact by ``fm ci.plan`` (1-day retention, zero git
#: ref writes).
PLAN_META_DIR = ".workshop/plan-meta"

#: The file `write_plan_meta` writes per run under `PLAN_META_DIR`, holding
#: ``{"schema": 1, "run_id": "...", "shards": {...}, ...}``.
PLAN_FILE = "plan.json"
PLAN_META_FILE = f"{PLAN_META_DIR}/{PLAN_FILE}"

#: The docs build's name among a base leg's measured seconds, and the
#: workflow step that runs it, whose stamps are its time.
DOCS_ITEM = "docs"
DOCS_STEP = "Docs check"

#: Fallback minimum summed test seconds worth splitting across more than
#: one shard when no balance timing reading is available.
MIN_SHARD_SECONDS = 60.0

#: The family: one series per platform leg, ``durations/<leg>``, one row
#: per run, ``{"run": "<id>", "items": {"<item>": <seconds>}, "head":
#: <seconds>}``, written by the run's gate job from its shards' rows.
#: ``head`` is the item seconds the first shard's unsplit steps stand
#: for on the run ([livery.workshop._metrics.first_shard_head][]); a row
#: without it reads as 0. A series of a leg the matrix no longer
#: produces is the janitor's to drop.
DURATIONS: git.Keyed = git.Keyed(
    "durations", ("leg",), window=WINDOW, schema=SCHEMA, current=_current_legs
)


def _moment(stamp: str) -> datetime | None:
    """The time *stamp* names, timezone-aware; ``None`` when it names none."""
    if not stamp:
        return None
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _row_matches_scope(row: git.Row, scope: str) -> bool:
    """Whether *row*'s recorded head matches the gate *scope*."""
    recorded = str(row.data.get("scope", "") or "")
    if scope == "affected":
        return recorded == "affected"
    if scope == "full":
        return recorded in ("full", "")
    return True


def read_durations(
    root: Path,
    leg: str,
    *,
    before: datetime,
    scope: str = "",
    store: git.StateStore | None = None,
) -> tuple[dict[str, float], float, tuple[str, ...], str]:
    """The median seconds per item, and the head, of *leg*'s rows before *before*.

    Scans *leg*'s ``durations/<platform leg>`` rows stamped before *before*
    newest first across the retained window, keeping up to the newest `NEWEST`
    observations for each item so narrowed or partial recent runs do not drop
    durations for items that ran on earlier rows. The median of an item is over
    the observations collected for it (at most `NEWEST`). The head is the median
    over the newest `NEWEST` eligible rows whose recorded scope matches *scope*
    (inferred from ``fm-gate.json`` when *scope* is empty), a row without a
    number there counting as 0, and is what [livery.workshop.partition][] starts
    the first shard's sum at. An ``affected`` run only reads ``affected`` head
    rows (falling back to 0 when none exist yet) so it never inherits a full
    run's unsplit overhead; a ``full`` run reads ``full`` and untagged legacy
    rows. The returned row names list every eligible row that contributed at
    least one item observation or head reading, newest first. A naive *before*
    is read as UTC.

    Returns:
        The seconds per item, the head in seconds, the names of the
        rows read, newest first, and why the series could not be read.
        A series that cannot be read is ``({}, 0.0, (), reason)``,
        never a raise: the caller runs as one shard of one and says
        so. An absent series is ``({}, 0.0, (), "")``.
    """
    bound = before if before.tzinfo is not None else before.replace(tzinfo=UTC)
    series = DURATIONS.series(platform_leg(leg))
    found = series.rows(state_store(root) if store is None else store)
    if found.failed:
        return {}, 0.0, (), found.reason
    target_scope = scope
    if not target_scope:
        from livery.workshop._scope import AFFECTED, FULL, leg_scope

        recorded_scope = leg_scope(root).scope
        if recorded_scope in (FULL, AFFECTED):
            target_scope = recorded_scope
    eligible: list[git.Row] = []
    for row in found.rows:
        when = _moment(row.when)
        if when is None or when >= bound:
            continue
        eligible.append(row)
        if len(eligible) >= LOOKBACK:
            break
    seen: dict[str, list[float]] = defaultdict(list)
    used: list[str] = []
    if target_scope:
        head_rows = [row for row in eligible if _row_matches_scope(row, target_scope)][
            :NEWEST
        ]
    else:
        head_rows = eligible[:NEWEST]
    head_row_names = {row.name for row in head_rows}
    for row in eligible:
        contributed = row.name in head_row_names
        held: Any = row.data.get("items")
        if isinstance(held, dict):
            for name, seconds in held.items():
                if isinstance(seconds, int | float) and not isinstance(seconds, bool):
                    key = str(name)
                    values = seen[key]
                    if len(values) < NEWEST:
                        values.append(float(seconds))
                        contributed = True
        if contributed:
            used.append(row.name)
    medians = {
        name: round(statistics.median(values), 1)
        for name, values in sorted(seen.items())
    }
    heads = [_seconds(row.data.get("head")) for row in head_rows]
    head = round(statistics.median(heads), 1) if heads else 0.0
    return medians, head, tuple(used), ""


def _seconds(value: Any) -> float:
    """*value* as seconds when it is a number of at least 0; else 0."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return max(0.0, float(value))


def checkout_time(root: Path) -> datetime:
    """The committer time of HEAD's commit in the checkout at *root*, timezone-aware.

    Every shard of a run checks out the same commit, so this bounds
    the durations rows every shard reads without a call to the forge.

    Raises:
        GitError: When HEAD names no commit.
    """
    spelled = git.run(root, "log", "-1", "--format=%cI", "HEAD").strip()
    return datetime.fromisoformat(spelled)


@dataclass(frozen=True)
class ShardMarker:
    """What a shard left in `SHARD_FILE`: what it ran and what it partitioned from.

    Attributes:
        shard: The shard the leg ran as.
        digest: The digest of the set it partitioned,
            [livery.workshop._shard.files_digest][] of every item of every
            shard.
        items: The items this shard ran, in packing order; pytest's
            are test files.
        rows: The durations rows it read, newest first.
        before: The bound it read them under, the checkout's committer
            time.
        suites: The units whose items were in the set, by path. A
            unit the record does not name ran whole on the first shard,
            with every step that does not read the shard, so the first
            shard leaves its parts. A record written without the key
            names none.
        attempt: The attempt of the run the shard ran in, as the runner
            counts them ([livery.workshop.RunContext][]'s ``attempt``);
            empty when the runner did not say, and for a record written
            without the key. Two shards of one platform from two
            attempts partitioned from the record as it was each time,
            which the fold names when their partitions differ.
        sets: The digest of what each step partitioned, by the step's
            name; empty for a record no step has added to.
    """

    shard: Shard
    digest: str
    items: tuple[str, ...]
    rows: tuple[str, ...]
    before: datetime
    suites: tuple[str, ...] = ()
    attempt: str = ""
    sets: Mapping[str, str] = field(default_factory=dict[str, str])


#: Held while a step adds to the record: a gate runs its steps in threads.
_SHARD_RECORD = threading.Lock()


def marker_fields(marker: ShardMarker) -> dict[str, Any]:
    """*marker* as `SHARD_FILE` holds it, and a leg's row under ``shard``."""
    return {
        "shard": str(marker.shard),
        "digest": marker.digest,
        "items": list(marker.items),
        "rows": list(marker.rows),
        "before": marker.before.isoformat(),
        "suites": list(marker.suites),
        "attempt": marker.attempt,
        "sets": dict(sorted(marker.sets.items())),
    }


def parse_marker(loaded: Any, *, source: str) -> tuple[ShardMarker | None, str]:
    """The record *loaded* holds, as `marker_fields` wrote it; or why it is none.

    *source* names where it came from, for the reason.

    Returns:
        ``(record, "")`` when it reads; ``(None, reason)`` when *loaded*
        is not a record.
    """
    if not isinstance(loaded, dict):
        return None, f"{source} is not a JSON object"
    try:
        shard = Shard.parse(str(loaded.get("shard", "")))
    except ValueError as error:
        return None, f"{source}: {error}"
    stamp = str(loaded.get("before", "") or "")
    before = _moment(stamp)
    if before is None:
        return None, f"{source}: {stamp!r} is not a time"
    sets = loaded.get("sets")
    return ShardMarker(
        shard=shard,
        digest=str(loaded.get("digest", "") or ""),
        items=tuple(str(name) for name in loaded.get("items", []) or []),
        rows=tuple(str(name) for name in loaded.get("rows", []) or []),
        before=before,
        suites=tuple(str(name) for name in loaded.get("suites", []) or []),
        attempt=str(loaded.get("attempt", "") or ""),
        sets={str(step): str(digest) for step, digest in sets.items()}
        if isinstance(sets, dict)
        else {},
    ), ""


def leave_shard(
    root: Path,
    *,
    shard: Shard,
    digest: str,
    items: Iterable[str],
    rows: Iterable[str],
    before: datetime,
    suites: Iterable[str] = (),
    attempt: str = "",
) -> Path:
    """Leave the shard's record in `SHARD_FILE` at *root*, for the gate job's proof.

    It replaces any record already there; a step of a running gate uses
    [livery.workshop._shard.add_to_shard][] instead.

    *suites* names the units whose items are in the set; a unit
    left out ran whole on the first shard. *attempt* is the run's
    attempt the shard ran in, the run context's; empty when unknown.
    The leg's one write copies the record into its timing row under
    ``shard``, where the gate job's fold reads it.

    Returns:
        The path of the file left.
    """
    path = root / SHARD_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    marker = ShardMarker(
        shard, digest, tuple(items), tuple(rows), before, tuple(suites), attempt
    )
    path.write_text(json.dumps(marker_fields(marker), sort_keys=True), encoding="utf-8")
    return path


def add_to_shard(
    root: Path,
    *,
    step: str,
    shard: Shard,
    partitioned: Iterable[str],
    items: Iterable[str],
    rows: Iterable[str],
    before: datetime,
    suites: Iterable[str] = (),
    attempt: str = "",
) -> Path:
    """Add what *step* partitioned to the shard's record in `SHARD_FILE`.

    Several steps of one gate divide their items over the shards, at the
    same time, and the shard has one record. So a step adds its items,
    suites and rows to those already there, and the record's digest covers
    the set of every step. A step with nothing to divide leaves the digest
    as it is. A record of another shard or attempt, or one that *step* has
    already added to, is an earlier gate's and is replaced.

    Args:
        root: The checkout.
        step: The step's name, like ``test.pytest``.
        shard: The shard the leg runs as.
        partitioned: Every item *step* divided, over every shard.
        items: The items of *partitioned* this shard runs.
        rows: The durations rows the division read, newest first.
        before: The bound the rows were read under.
        suites: The units whose items are in *partitioned*.
        attempt: The run's attempt; empty when unknown.

    Returns:
        The path of the file left.
    """
    with _SHARD_RECORD:
        held, _why = read_shard(root)
        if (
            held is None
            or held.shard != shard
            or held.attempt != attempt
            or step in held.sets
        ):
            held = ShardMarker(shard, files_digest(()), (), (), before, (), attempt)
        sets = {**held.sets, step: files_digest(partitioned)}
        divided = {name: one for name, one in sets.items() if one != files_digest(())}
        marker = ShardMarker(
            shard,
            # One step's set keeps its own digest, so the record reads the
            # same whether or not a step with nothing to divide ran beside it.
            next(iter(divided.values()), files_digest(()))
            if len(divided) < 2
            else files_digest(f"{name} {one}" for name, one in divided.items()),
            tuple(dict.fromkeys((*held.items, *items))),
            tuple(dict.fromkeys((*held.rows, *rows))),
            before,
            tuple(sorted({*held.suites, *suites})),
            attempt,
            sets,
        )
        path = root / SHARD_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(marker_fields(marker), sort_keys=True), encoding="utf-8"
        )
    return path


def read_shard(root: Path) -> tuple[ShardMarker | None, str]:
    """Read the record a shard left in `SHARD_FILE` at *root*.

    Returns:
        ``(record, "")`` when it reads; ``(None, "")`` when there is no
        file; ``(None, reason)`` when the file is not a record.
    """
    path = root / SHARD_FILE
    if not path.is_file():
        return None, ""
    try:
        loaded: Any = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError) as error:
        return None, f"{SHARD_FILE} does not parse ({error})"
    return parse_marker(loaded, source=SHARD_FILE)


def shards_for_selection(
    selected_items: Iterable[str],
    all_items: Iterable[str],
    durations: Mapping[str, float],
    *,
    max_shards: int,
    fixed: float = 0.0,
    other: float = 0.0,
    speed: float = 0.0,
) -> int:
    """How many shards a platform leg needs for *selected_items*, within *max_shards*.

    A full un-narrowed selection (every item of *all_items* selected)
    keeps *max_shards* (clamped to item count when fewer than
    *max_shards* items exist). When narrowed, if balance measures
    (*fixed* setup seconds and *speed* test parallelism) are available,
    applies the balancer's wall model ``F + max(O, (S / p + O) / n)`` and
    adds a shard only while it saves at least *fixed* seconds. Without a
    balance reading, scales proportionally by summed item durations
    (staying at 1 when summed seconds fit within `MIN_SHARD_SECONDS`), or
    by item share when no durations exist yet.

    Raises:
        ValueError: When *max_shards* is below 1 or any timing measure is
            negative.
    """
    if max_shards < 1:
        raise ValueError(f"max_shards is {max_shards}; a leg needs at least one shard")
    if fixed < 0 or other < 0 or speed < 0:
        raise ValueError("fixed, other, and speed must be non-negative")
    selected = set(selected_items)
    total = set(all_items)
    if max_shards == 1 or len(selected) <= 1:
        return 1
    cap = min(max_shards, len(selected))
    if total and selected >= total:
        return cap
    named = [float(seconds) for seconds in durations.values() if seconds >= 0]
    fill = statistics.median(named) if named else 1.0

    def weight(name: str) -> float:
        seconds = durations.get(name)
        return float(seconds) if seconds is not None else fill

    selected_seconds = sum(weight(name) for name in selected)
    if fixed > 0.0 and speed > 0.0:

        def _wall(n: int) -> float:
            return fixed + max(other, (selected_seconds / speed + other) / n)

        count = 1
        for n in range(2, cap + 1):
            if _wall(n - 1) - _wall(n) >= fixed:
                count = n
            else:
                break
        return count
    if durations:
        if selected_seconds <= MIN_SHARD_SECONDS:
            return 1
        total_seconds = sum(weight(name) for name in total) if total else 0.0
        if total_seconds > 0.0:
            scaled = round(max_shards * (selected_seconds / total_seconds))
            return min(cap, max(1, scaled))
        return min(cap, max(1, round(selected_seconds / MIN_SHARD_SECONDS)))
    if total:
        scaled = round(max_shards * (len(selected) / len(total)))
        return min(cap, max(1, scaled))
    return 1 if len(selected) <= 5 else cap


@dataclass(frozen=True)
class VerifiedPlan:
    """Verified-tree metadata in ``plan-meta/plan.json`` when checks were skipped."""

    tree: str
    branch: str
    run: str
    kind: str = "direct"
    superseded: bool = False
    skip_docs: bool = False


@dataclass(frozen=True)
class NarrowedPlan:
    """PR narrowing metadata recorded in ``plan-meta/plan.json`` by ``ci.plan``.

    Attributes:
        tier: Narrowing tier (``no-check``, ``platform-neutral``, or ``full``).
        tree: Git tree object id (``HEAD:``) the narrowing decision was made on.
        skip_check: Whether the ``test`` matrix was skipped on this run.
        skip_docs: Whether the ``docs`` build was skipped on this run.
        jobs: The names of the legs the plan started, as the forge lists them.
    """

    tier: str
    tree: str
    skip_check: bool = False
    skip_docs: bool = False
    jobs: tuple[str, ...] = ()

    @property
    def tests(self) -> bool:
        """Whether the plan started a leg of the steps that vary over a dimension."""
        return any(name.startswith("test") for name in self.jobs)


def plan_meta_path(root: Path) -> Path:
    """Path to the ephemeral ``plan-meta/plan.json`` artifact file under *root*."""
    return root / PLAN_META_FILE


def write_plan_meta(
    root: Path,
    run_id: str,
    counts: Mapping[str, int],
    *,
    verified_tree: str = "",
    verified_branch: str = "",
    verified_run: str = "",
    verified_kind: str = "",
    verified_superseded: bool = False,
    scopes: Mapping[str, Mapping[str, Any]] | None = None,
    narrowed_tier: str = "",
    narrowed_tree: str = "",
    skip_check: bool = False,
    skip_docs: bool = False,
    jobs: Sequence[str] = (),
    degraded_runners: Sequence[str] | None = None,
    degraded_tree: str = "",
) -> Path:
    """Write planned shard counts, leg names, and scopes to ``plan-meta/plan.json``."""
    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "run_id": run_id,
        "shards": dict(sorted(counts.items())),
        "jobs": list(jobs),
    }
    if verified_tree:
        payload["verified_tree"] = verified_tree
        payload["verified_branch"] = verified_branch
        payload["verified_run"] = verified_run
        if verified_kind and verified_kind != "direct":
            payload["verified_kind"] = verified_kind
        if verified_superseded:
            payload["verified_superseded"] = True
        if skip_docs:
            payload["skip_docs"] = True
    if scopes:
        payload["scopes"] = {leg: dict(entry) for leg, entry in sorted(scopes.items())}
    if narrowed_tier:
        payload["narrowed_tier"] = narrowed_tier
        payload["narrowed_tree"] = narrowed_tree
        payload["skip_check"] = skip_check
        payload["skip_docs"] = skip_docs
    if degraded_runners:
        cleaned = sorted({runner for runner in degraded_runners if runner})
        if cleaned:
            payload["degraded_runners"] = cleaned
            if degraded_tree:
                payload["degraded_tree"] = degraded_tree
    path = plan_meta_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return path


def _load_plan_meta(root: Path, run_id: str = "") -> tuple[dict[str, Any] | None, str]:
    """Load ephemeral ``plan-meta/plan.json`` if present under *root*."""
    path = plan_meta_path(root)
    if not path.is_file():
        return None, ""
    try:
        loaded: Any = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError) as error:
        return None, f"{PLAN_META_FILE} does not parse ({error})"
    if not isinstance(loaded, dict):
        return None, f"{PLAN_META_FILE} is not a JSON object"
    recorded_run = str(loaded.get("run_id", "") or "")
    if run_id and recorded_run and recorded_run != run_id:
        return None, ""
    return loaded, ""


def _planned_names(data: Mapping[str, Any]) -> tuple[str, ...] | None:
    raw = data.get("jobs")
    return tuple(str(name) for name in raw) if isinstance(raw, list) else None


def read_planned_jobs(
    root: Path,
    run_id: str = "",
) -> tuple[tuple[str, ...] | None, str]:
    """Read the names of the legs the plan started from ``plan-meta/plan.json``.

    Returns:
        The names, as the forge lists the jobs, empty when the plan
        started none; or None, with the reason when there is one, when
        no plan of this run can be read.
    """
    data, why = _load_plan_meta(root, run_id)
    if why or data is None:
        return None, why
    return _planned_names(data), ""


def read_narrowed_plan(
    root: Path,
    run_id: str,
    *,
    store: git.StateStore | None = None,
) -> tuple[NarrowedPlan | None, str]:
    """Read PR narrowing metadata from ``plan-meta/plan.json`` or ``(None, "")``."""
    del store
    data, why = _load_plan_meta(root, run_id)
    if why or data is None:
        return None, why
    tier = str(data.get("narrowed_tier", "") or "")
    tree = str(data.get("narrowed_tree", "") or "")
    if not tier or not tree:
        return None, ""
    return (
        NarrowedPlan(
            tier=tier,
            tree=tree,
            skip_check=bool(data.get("skip_check", False)),
            skip_docs=bool(data.get("skip_docs", False)),
            jobs=_planned_names(data) or (),
        ),
        "",
    )


def read_degraded_runners(
    root: Path,
    run_id: str,
    *,
    expected_tree: str = "",
    store: git.StateStore | None = None,
) -> tuple[tuple[str, ...], str]:
    """Read degraded runner labels recorded in ``plan-meta/plan.json``.

    When *expected_tree* is given and the plan carries a ``degraded_tree``,
    returns ``((), "")`` if the trees do not match so degraded metadata stays
    bound to the exact tree planned.
    """
    del store
    data, why = _load_plan_meta(root, run_id)
    if why or data is None:
        return (), why
    recorded_tree = str(data.get("degraded_tree", "") or "")
    if expected_tree and recorded_tree and recorded_tree != expected_tree:
        return (), ""
    raw = data.get("degraded_runners")
    if not isinstance(raw, list):
        return (), ""
    return tuple(sorted({str(r) for r in raw if str(r)})), ""


def read_verified_plan(
    root: Path,
    run_id: str,
    *,
    store: git.StateStore | None = None,
) -> tuple[VerifiedPlan | None, str]:
    """Read verified-tree metadata from ``plan-meta/plan.json`` or ``(None, "")``."""
    del store
    data, why = _load_plan_meta(root, run_id)
    if why or data is None:
        return None, why
    tree = str(data.get("verified_tree", "") or "")
    if not tree:
        return None, ""
    return (
        VerifiedPlan(
            tree=tree,
            branch=str(data.get("verified_branch", "") or ""),
            run=str(data.get("verified_run", "") or ""),
            kind=str(data.get("verified_kind", "") or "direct"),
            superseded=bool(data.get("verified_superseded", False)),
            skip_docs=bool(data.get("skip_docs", False)),
        ),
        "",
    )


def read_shard_plan(
    root: Path,
    run_id: str,
    *,
    store: git.StateStore | None = None,
) -> tuple[dict[str, int] | None, str]:
    """Read planned shard counts per platform leg from ``plan-meta/plan.json``."""
    del store
    data, why = _load_plan_meta(root, run_id)
    if why or data is None:
        return None, why
    raw = data.get("shards")
    if not isinstance(raw, Mapping):
        return None, f"{PLAN_META_FILE}: carries no shards map"
    counts: dict[str, int] = {}
    for leg, value in raw.items():
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            return None, f"{PLAN_META_FILE}: invalid shard count {value!r} for {leg}"
        counts[str(leg)] = value
    return counts, ""


def read_planned_scope(
    root: Path,
    run_id: str,
    leg: str,
    *,
    store: git.StateStore | None = None,
) -> tuple[Any, str]:
    """Read the pinned `LegScope` for *leg* from ``plan-meta/plan.json``, if present."""
    from livery.workshop import _scope

    del store
    if not leg:
        return None, ""
    data, why = _load_plan_meta(root, run_id)
    if why or data is None:
        return None, why
    raw_scopes = data.get("scopes")
    if not isinstance(raw_scopes, Mapping):
        return None, ""
    base_leg = platform_leg(leg)
    entry = raw_scopes.get(base_leg)
    if not isinstance(entry, Mapping):
        return None, ""
    kind = str(entry.get("scope", "") or "")
    if kind not in _scope.KNOWN:
        return None, f"{PLAN_META_FILE}: invalid planned scope {kind!r} for {base_leg}"
    raw_pkgs = entry.get("packages") or ()
    packages = tuple(str(p) for p in raw_pkgs) if isinstance(raw_pkgs, list) else ()
    return _scope.LegScope(kind, packages, leg=base_leg), ""
