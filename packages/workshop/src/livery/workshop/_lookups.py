"""What each CI run looked up among the stored test results, and what it stored.

A run skips a test unit when the store already holds its result: a
green proof, and the coverage measured with it, both under one key made
from what the unit read. This module keeps a log of those lookups, so a
decision about how long to keep results rests on what runs asked for.

The log is written in three places and published once. The planning job
records each leg's hits and misses in the run plan (`LegLookups`). The
gate job's fold and its coverage union leave the keys they stored in the
checkout (`leave`). The gate job's last step joins them into one file per
run and puts it on the day's ref (`publish`).

A miss is recorded with the planner's reason alone. Why the result was
missing is decided by the reader (`classify`), which compares the key the
run stored afterwards with every earlier write in the log.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple

from livery import git

if TYPE_CHECKING:
    from pathlib import Path

    from livery.workshop._ci_context import RunContext

#: The log: one ref per UTC day, one file per run attempt, so a gate job
#: fetches one day's files to add its own. A day's ref goes after 30 days.
LOOKUPS: git.Keyed = git.Keyed("lookups", ("day",), stale_after=timedelta(days=30))

#: Where the gate job's steps leave the keys they stored, one file per store.
LEFT = ".workshop/run-lookups"

#: How many characters of a key the log holds: 64 bits tell the results
#: of one unit apart.
KEY_LENGTH = 16

#: The stores a unit's result lives in.
PROOFS = "proofs"
COVERAGE = "coverage"

#: The planner's reason for a unit it runs without a lookup.
FULL_RUN = "full run"
SELECTION_OFF = "test selection is off"
ESCAPED = "the package escaped an audit"
_FORCED = frozenset({FULL_RUN, SELECTION_OFF, ESCAPED})

#: The planner's reason for a unit no stored row names.
NO_ROW = "no row"

#: How the planner's reason starts when the proof is there and a part is not.
MISSING_PART = "missing required part: "

#: Why a result was missing, in the order the report lists them.
NEW = "new"
CHANGED = "changed"
EXPIRED = "expired"
IN_PROGRESS = "in progress"
ELSEWHERE = "elsewhere"
FAILED = "failed before"
UNUSABLE = "unusable"
FORCED = "forced"
NOT_STORED = "not stored"
KINDS: Mapping[str, str] = {
    NEW: "no run in the log measured the unit before",
    CHANGED: "the unit was measured before, never with these inputs",
    EXPIRED: "a run stored this result where this run looks, and it was dropped",
    IN_PROGRESS: "another run was already measuring it",
    ELSEWHERE: "only a branch this run does not read stored it",
    FAILED: "the last result was not green",
    UNUSABLE: "the stored row could not be used",
    FORCED: "the run did not ask",
    NOT_STORED: "the run stored no result, so its key is unknown",
}

#: The keeping times the report replays the log against.
REPLAYED = (
    timedelta(hours=6),
    timedelta(days=1),
    timedelta(days=3),
    timedelta(days=7),
)


class Match(NamedTuple):
    """The stored proof a unit's inputs matched.

    Attributes:
        key: The proof's key, the fingerprint of what the unit read.
        when: When a run last wrote the proof, in ISO 8601.
        superseded: Whether the unit has a newer result with other
            inputs, so only the keeping time keeps this one.
    """

    key: str
    when: str
    superseded: bool


class Hit(NamedTuple):
    """A result a run used: its age in seconds, and whether a newer one exists."""

    age: int
    superseded: bool


class Miss(NamedTuple):
    """A result a run did not find: the planner's reason, and the key when known."""

    reason: str
    key: str = ""


@dataclass(frozen=True)
class LegLookups:
    """What planning one leg looked up, by test unit.

    Attributes:
        at: When the planning job looked, in ISO 8601.
        bases: The branches whose results the run reads, as their refs
            spell them.
        hits: The results found, by unit.
        misses: The results not found, by unit.
    """

    at: str = ""
    bases: tuple[str, ...] = ()
    hits: Mapping[str, Hit] = field(default_factory=dict)
    misses: Mapping[str, Miss] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "at": self.at,
            "bases": list(self.bases),
            "hits": {
                unit: [hit.age, int(hit.superseded)]
                for unit, hit in sorted(self.hits.items())
            },
            "misses": {unit: list(miss) for unit, miss in sorted(self.misses.items())},
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LegLookups:
        """Read what `to_dict` wrote."""
        return cls(
            at=str(data.get("at", "")),
            bases=tuple(str(base) for base in data.get("bases") or ()),
            hits={
                str(unit): Hit(int(age), bool(superseded))
                for unit, (age, superseded) in (data.get("hits") or {}).items()
            },
            misses={
                str(unit): Miss(str(reason), str(key))
                for unit, (reason, key) in (data.get("misses") or {}).items()
            },
        )


def leg_lookups(
    *,
    at: datetime,
    bases: Iterable[str],
    selected: Collection[str],
    skipped: Collection[str],
    reasons: Mapping[str, str],
    matched: Mapping[str, Match],
) -> LegLookups:
    """The lookups of one leg: *selected* units missed, *skipped* ones hit.

    *matched* is the proof each unit matched. A skipped unit without one
    was skipped with its whole package and never looked up, so it is left
    out. A selected unit with one lacked another part of its result.
    """
    return LegLookups(
        at=at.astimezone(UTC).isoformat(timespec="seconds"),
        bases=tuple(dict.fromkeys(git.slug(base) for base in bases if base)),
        hits={
            unit: Hit(_seconds_between(found.when, at), found.superseded)
            for unit in skipped
            if (found := matched.get(unit)) is not None
        },
        misses={
            unit: Miss(
                reasons.get(unit, ""),
                matched[unit].key[:KEY_LENGTH] if unit in matched else "",
            )
            for unit in selected
        },
    )


def _moment(text: str) -> datetime | None:
    """*text* as a time in UTC, or None when it is not one."""
    try:
        found = datetime.fromisoformat(text)
    except ValueError:
        return None
    return found.replace(tzinfo=UTC) if found.tzinfo is None else found.astimezone(UTC)


def _seconds_between(earlier: str, later: datetime) -> int:
    """The whole seconds from *earlier* to *later*; -1 when *earlier* is no time."""
    moment = _moment(earlier)
    return -1 if moment is None else max(0, round((later - moment).total_seconds()))


def leave(
    root: Path,
    run: RunContext,
    store: str,
    leg: str,
    *,
    writes: Mapping[str, str],
    reads: Mapping[str, Sequence[str]] | None = None,
) -> None:
    """Leave the keys this gate job stored in *store* for *leg*, for `publish`.

    *writes* is the key each unit's result was stored under. *reads* is
    where the gate job found each result it reused and when that result was
    written. A second call for the same leg adds to the first.
    """
    path = root / LEFT / f"{store}.json"
    held = _left(root, run, store)
    entry = held.setdefault(git.slug(leg), {"writes": {}, "reads": {}})
    entry["writes"].update(
        {unit: key[:KEY_LENGTH] for unit, key in writes.items() if key}
    )
    entry["reads"].update({unit: list(read) for unit, read in (reads or {}).items()})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"run": run.run_id, "attempt": run.attempt, "legs": held}),
        encoding="utf-8",
    )


def _left(root: Path, run: RunContext, store: str) -> dict[str, dict[str, Any]]:
    """What this attempt of *run* left for *store*, by leg; another run's is ignored."""
    try:
        loaded = json.loads((root / LEFT / f"{store}.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    if (loaded.get("run"), loaded.get("attempt")) != (run.run_id, run.attempt):
        return {}
    legs: dict[str, dict[str, Any]] = loaded.get("legs", {})
    return legs


def publish(
    root: Path,
    run: RunContext,
    *,
    store: git.StateStore | None = None,
    now: datetime | None = None,
) -> str:
    """Put this run's lookups and writes on the day's ref; the line to print.

    Returns an empty line for a run with nothing to record. A refused write
    is named in the line and changes no verdict.
    """
    from livery.workshop._ci_context import is_main_push, state_store
    from livery.workshop._metrics import run_file
    from livery.workshop._plan import read_run_plan
    from livery.workshop._proved import leg_base

    if run.is_fork_pr or not run.run_id:
        return ""
    plan, _why = read_run_plan(root, run.run_id)
    planned = {
        git.slug(leg): (found.lookups, found.durations)
        for leg, found in (plan.legs.items() if plan is not None else ())
        if found.lookups.at
    }
    proofs = _left(root, run, PROOFS)
    coverage = _left(root, run, COVERAGE)
    takes_over = (
        sorted(
            {
                git.slug(branch)
                for branch in (
                    plan.verified_branch,
                    plan.base_proving_branch,
                    *(leg.proving_branch for leg in plan.legs.values()),
                )
                if branch and branch != "main"
            }
        )
        if plan is not None and is_main_push(run)
        else []
    )
    if not (planned or proofs or coverage or takes_over):
        return ""
    table = _Table()
    legs = {
        leg: _encode_leg(
            table,
            *planned.get(leg, (LegLookups(), {})),
            proofs.get(leg, {}),
            coverage.get(leg, {}),
        )
        for leg in sorted({*planned, *proofs, *coverage})
    }
    row = {
        "run": run.run_id,
        "attempt": run.attempt,
        "event": run.event,
        "branch": leg_base(run),
        "takes-over": takes_over,
        "units": list(table.units),
        "reasons": list(table.reasons),
        "legs": legs,
    }
    day = (now or datetime.now(UTC)).strftime("%Y-%m-%d")
    series = LOOKUPS.series(day)
    why = series.put(
        state_store(root) if store is None else store,
        {run_file(run.run_id, attempt=run.attempt): row},
        message=f"lookups: run {run.run_id}",
    )
    if why:
        return f"  {series.ref}: {why}; this run's lookups are not recorded"
    hits = sum(len(leg["hits"]) for leg in legs.values())
    misses = sum(len(leg["misses"]) for leg in legs.values())
    return f"  {series.ref}: {hits} hit(s) and {misses} miss(es) recorded"


class _Table:
    """The units and reasons of one file, each named once and then by number."""

    def __init__(self) -> None:
        self.units: dict[str, int] = {}
        self.reasons: dict[str, int] = {}

    def unit(self, name: str) -> int:
        return self.units.setdefault(name, len(self.units))

    def reason(self, text: str) -> int:
        return self.reasons.setdefault(text, len(self.reasons))


def _encode_leg(
    table: _Table,
    lookups: LegLookups,
    durations: Mapping[str, float],
    proofs: Mapping[str, Any],
    coverage: Mapping[str, Any],
) -> dict[str, Any]:
    """One leg of a run's file, its units and reasons numbered by *table*."""
    return {
        "at": lookups.at,
        "bases": list(lookups.bases),
        "hits": [
            [table.unit(unit), hit.age, int(hit.superseded)]
            for unit, hit in sorted(lookups.hits.items())
        ],
        "misses": [
            [table.unit(unit), table.reason(miss.reason), miss.key]
            for unit, miss in sorted(lookups.misses.items())
        ],
        "seconds": [
            [table.unit(unit), round(durations[unit], 2)]
            for unit in sorted({*lookups.hits, *lookups.misses})
            if unit in durations
        ],
        PROOFS: [
            [table.unit(unit), key]
            for unit, key in sorted(proofs.get("writes", {}).items())
        ],
        COVERAGE: [
            [table.unit(unit), key]
            for unit, key in sorted(coverage.get("writes", {}).items())
        ],
        "reads": [
            [table.unit(unit), *read]
            for unit, read in sorted(coverage.get("reads", {}).items())
        ],
    }


@dataclass(frozen=True)
class LoggedLeg:
    """One leg of one run, as the log holds it.

    Attributes:
        lookups: What planning the leg looked up.
        seconds: How long each looked-up unit usually takes.
        proofs: The key of each proof the run stored, by unit.
        coverage: The key of each coverage part the run stored, by unit.
        reads: Where the gate job found each coverage part it reused, and
            when that part was written, by unit.
    """

    lookups: LegLookups
    seconds: Mapping[str, float]
    proofs: Mapping[str, str]
    coverage: Mapping[str, str]
    reads: Mapping[str, tuple[str, str]]


@dataclass(frozen=True)
class LoggedRun:
    """One run attempt, as the log holds it.

    Attributes:
        run: The forge's run id.
        attempt: The run's attempt.
        branch: The branch the run stored its results for.
        written: When the gate job recorded the run.
        takes_over: The branches whose results this run of main took over.
        legs: The run's legs, by their name as refs spell it.
    """

    run: str
    attempt: str
    branch: str
    written: datetime
    takes_over: tuple[str, ...]
    legs: Mapping[str, LoggedLeg]


def decode_run(data: Mapping[str, Any]) -> LoggedRun:
    """Read one file of the log."""
    units: list[str] = data["units"]
    reasons: list[str] = data["reasons"]
    return LoggedRun(
        run=data["run"],
        attempt=data["attempt"],
        branch=data["branch"],
        written=datetime.fromisoformat(data["when"]),
        takes_over=tuple(data["takes-over"]),
        legs={
            name: _decode_leg(units, reasons, leg) for name, leg in data["legs"].items()
        },
    )


def _decode_leg(
    units: list[str], reasons: list[str], leg: Mapping[str, Any]
) -> LoggedLeg:
    """Read what `_encode_leg` wrote, its numbers as the names they stand for."""
    return LoggedLeg(
        lookups=LegLookups(
            at=leg["at"],
            bases=tuple(leg["bases"]),
            hits={
                units[unit]: Hit(age, bool(superseded))
                for unit, age, superseded in leg["hits"]
            },
            misses={
                units[unit]: Miss(reasons[reason], key)
                for unit, reason, key in leg["misses"]
            },
        ),
        seconds={units[unit]: seconds for unit, seconds in leg["seconds"]},
        proofs={units[unit]: key for unit, key in leg[PROOFS]},
        coverage={units[unit]: key for unit, key in leg[COVERAGE]},
        reads={units[unit]: (where, when) for unit, where, when in leg["reads"]},
    )


def read_runs(
    store: git.StateStore, *, days: int, now: datetime
) -> tuple[list[LoggedRun], str]:
    """The runs of the last *days* days, oldest first, or the reason none was read."""
    first = (now - timedelta(days=days)).strftime("%Y-%m-%d")
    with git.remote_snapshot(store):
        listed = LOOKUPS.listed(store)
        if listed is None:
            return [], "the remote's refs could not be listed"
        runs: list[LoggedRun] = []
        for key in listed:
            if key[0] < first:
                continue
            found = LOOKUPS.at(*key).rows(store)
            if found.failed:
                return [], found.reason
            runs.extend(decode_run(row.data) for row in found.rows)
    return sorted(runs, key=lambda run: run.written), ""


@dataclass(frozen=True)
class Missed:
    """One miss with the reason the log gives for it.

    Attributes:
        unit: The test unit.
        leg: The leg that ran it.
        run: The run that missed it.
        store: The store that lacked the result.
        kind: One of `KINDS`.
        reason: The planner's reason: for a changed unit, the input that
            differs.
        seconds: How long the unit usually takes.
        age: For an expired result, the seconds since it was last stored.
    """

    unit: str
    leg: str
    run: str
    store: str
    kind: str
    reason: str
    seconds: float
    age: int = -1


class _Write(NamedTuple):
    """One stored result: who stored it, when, and when that run had looked."""

    run: str
    branch: str
    looked: datetime | None
    written: datetime


def classify(runs: Sequence[LoggedRun]) -> list[Missed]:
    """Say why each miss in *runs* was one.

    *runs* is the whole log that was read, oldest first. A result stored
    before the log begins is unknown here, so an expired result that old
    counts as changed.
    """
    writes: defaultdict[tuple[str, str, str], list[tuple[str, _Write]]] = defaultdict(
        list
    )
    taken: dict[str, datetime] = {}
    for run in runs:
        for branch in run.takes_over:
            taken.setdefault(branch, run.written)
        for leg, logged in run.legs.items():
            write = _Write(run.run, run.branch, _moment(logged.lookups.at), run.written)
            for store, stored in ((PROOFS, logged.proofs), (COVERAGE, logged.coverage)):
                for unit, key in stored.items():
                    writes[store, leg, unit].append((key, write))
    return [
        _missed(run, leg, logged, unit, miss, writes, taken)
        for run in runs
        for leg, logged in run.legs.items()
        for unit, miss in logged.lookups.misses.items()
    ]


def _missed(
    run: LoggedRun,
    leg: str,
    logged: LoggedLeg,
    unit: str,
    miss: Miss,
    writes: Mapping[tuple[str, str, str], Sequence[tuple[str, _Write]]],
    taken: Mapping[str, datetime],
) -> Missed:
    """Say why *run* missed *unit* on *leg*, from every write in the log."""
    lacked = miss.reason.startswith(MISSING_PART)
    store = COVERAGE if lacked else PROOFS
    key = miss.key if lacked else logged.proofs.get(unit, "")
    looked = _moment(logged.lookups.at) or run.written

    def found(kind: str, age: int = -1) -> Missed:
        return Missed(
            unit=unit,
            leg=leg,
            run=run.run,
            store=store,
            kind=kind,
            reason=miss.reason,
            seconds=logged.seconds.get(unit, 0.0),
            age=age,
        )

    if miss.reason in _FORCED:
        return found(FORCED)
    if miss.reason == "flaky" or miss.reason.startswith("verdict is "):
        return found(FAILED)
    if miss.reason == "hermetic descriptor evicted":
        return found(UNUSABLE)
    others = [
        (stored, write)
        for stored, write in writes.get((store, leg, unit), ())
        if write.run != run.run
    ]
    same = [write for stored, write in others if stored == key] if key else []
    before = [write for write in same if write.written <= looked]
    readable = [
        write
        for write in before
        if write.branch in logged.lookups.bases
        or ((since := taken.get(write.branch)) is not None and since <= looked)
    ]
    if readable:
        last = max(write.written for write in readable)
        return found(EXPIRED, round((looked - last).total_seconds()))
    if before:
        return found(ELSEWHERE)
    if any(
        write.written > looked and write.looked is not None and write.looked < looked
        for write in same
    ):
        return found(IN_PROGRESS)
    if not key:
        return found(NOT_STORED)
    known = miss.reason != NO_ROW or any(write.written <= looked for _, write in others)
    return found(CHANGED if known else NEW)


@dataclass(frozen=True)
class Kept:
    """What one keeping time would have changed.

    Attributes:
        keep: How long a result stays after it was stored.
        lost: How many hits it would have dropped, and their seconds.
        gained: How many expired results it would have kept, and their
            seconds.
    """

    keep: timedelta
    lost: tuple[int, float]
    gained: tuple[int, float]


def replay(
    runs: Sequence[LoggedRun],
    missed: Sequence[Missed],
    keeps: Sequence[timedelta] = REPLAYED,
) -> list[Kept]:
    """Work out which hits and expired results each keeping time would change.

    A unit's newest result stays at any age, so a keeping time loses only
    hits on a superseded result.
    """
    superseded = [
        (hit.age, logged.seconds.get(unit, 0.0))
        for run in runs
        for logged in run.legs.values()
        for unit, hit in logged.lookups.hits.items()
        if hit.superseded
    ]
    expired = [(miss.age, miss.seconds) for miss in missed if miss.kind == EXPIRED]
    found: list[Kept] = []
    for keep in keeps:
        limit = keep.total_seconds()
        lost = [seconds for age, seconds in superseded if age > limit]
        gained = [seconds for age, seconds in expired if age <= limit]
        found.append(Kept(keep, (len(lost), sum(lost)), (len(gained), sum(gained))))
    return found


def _span(age: timedelta) -> str:
    """*age* in hours below one day and in days from there."""
    hours = round(age.total_seconds() / 3600)
    return f"{hours} h" if hours < 24 else f"{hours // 24} d"


def report(
    runs: Sequence[LoggedRun], *, top: int = 10
) -> tuple[list[str], dict[str, Any]]:
    """The lines ``fm ci.lookups`` prints for *runs*, and the same as data."""
    if not runs:
        return ["  lookups: no run recorded yet"], {"runs": 0}
    hits = [
        (hit, logged.seconds.get(unit, 0.0))
        for run in runs
        for logged in run.legs.values()
        for unit, hit in logged.lookups.hits.items()
    ]
    missed = classify(runs)
    by_kind = {kind: [miss for miss in missed if miss.kind == kind] for kind in KINDS}
    causes: defaultdict[str, list[float]] = defaultdict(list)
    for miss in by_kind[CHANGED]:
        causes[miss.reason].append(miss.seconds)
    widest = sorted(causes.items(), key=lambda cause: (-sum(cause[1]), cause[0]))
    kept = replay(runs, missed)
    reads: defaultdict[str, int] = defaultdict(int)
    for run in runs:
        for logged in run.legs.values():
            for where, _when in logged.reads.values():
                reads[where] += 1
    data: dict[str, Any] = {
        "runs": len(runs),
        "since": runs[0].written.isoformat(timespec="seconds"),
        "hits": {
            "count": len(hits),
            "seconds": round(sum(seconds for _, seconds in hits), 1),
            "superseded": sum(hit.superseded for hit, _ in hits),
        },
        "misses": {
            kind: {
                store: {
                    "count": len(found),
                    "seconds": round(sum(miss.seconds for miss in found), 1),
                }
                for store in (PROOFS, COVERAGE)
                if (found := [miss for miss in of_kind if miss.store == store])
            }
            for kind, of_kind in by_kind.items()
            if of_kind
        },
        "changed-by": [
            {"input": name, "count": len(found), "seconds": round(sum(found), 1)}
            for name, found in widest
        ],
        "coverage-reads": dict(sorted(reads.items())),
        "keeping": [
            {
                "hours": keep.keep.total_seconds() / 3600,
                "lost": {"count": keep.lost[0], "seconds": round(keep.lost[1], 1)},
                "gained": {
                    "count": keep.gained[0],
                    "seconds": round(keep.gained[1], 1),
                },
            }
            for keep in kept
        ],
    }
    lines = [
        f"  lookups: {len(runs)} run(s) since {data['since']}",
        f"  hits: {len(hits)} test unit(s), {data['hits']['seconds']:.0f} s not run;"
        f" {data['hits']['superseded']} on a result a newer one had replaced",
        f"  misses: {len(missed)} test unit(s),"
        f" {sum(miss.seconds for miss in missed):.0f} s run",
    ]
    for kind, stores in data["misses"].items():
        lines.append(f"    {kind}: {KINDS[kind]}")
        lines.extend(
            f"      {store}: {found['count']} unit(s), {found['seconds']:.0f} s"
            for store, found in stores.items()
        )
    if widest and top:
        lines.append("  the changed inputs that made the most seconds run:")
        lines.extend(
            f"    {sum(found):.0f} s, {len(found)} unit(s): {name}"
            for name, found in widest[:top]
        )
    avoidable = [
        miss for miss in missed if miss.kind in (EXPIRED, IN_PROGRESS, ELSEWHERE)
    ]
    if avoidable and top:
        lines.append("  the longest units run although a result existed or was coming:")
        lines.extend(
            f"    {miss.seconds:.1f} s  {miss.unit} on {miss.leg}, run {miss.run}:"
            f" {miss.kind} ({miss.store})"
            for miss in sorted(avoidable, key=lambda miss: -miss.seconds)[:top]
        )
    if reads:
        lines.append(
            "  coverage reused by the gate job: "
            + ", ".join(
                f"{count} from {where}" for where, count in sorted(reads.items())
            )
        )
    lines.append("  keeping a replaced result for:")
    lines.extend(
        f"    {_span(keep.keep)}: loses {keep.lost[0]} hit(s), {keep.lost[1]:.0f} s;"
        f" keeps {keep.gained[0]} expired result(s), {keep.gained[1]:.0f} s"
        for keep in kept
    )
    return lines, data
