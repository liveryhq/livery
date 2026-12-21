"""Predict each check platform's wall at one to several shards, and propose the counts.

The reader behind ``fm ci.balance``. It reads the timing rows the
gate job writes ([livery.workshop._metrics][]) per platform: the os
and Python of a check job's display name, ``check (macos-latest,
3.14)``; ``check (macos-latest, 3.14, 2of4)`` is one shard of that
platform, and a GitLab job's bare name reads its platform from the
row's own leg label. Per platform it takes the newest ten rows whose
jobs for it all ran the full gate and succeeded, folds the shards of
one platform into one, and takes the medians of four measures:

- F, the fixed setup: every step the forge timed except the ``Check``
  call, from the first shard, in seconds.
- O, the summed wall of the gate's steps that are not test steps,
  from the first shard. The gate's steps are the job's
  ``check/<phase>.<step>`` tasks, and the test steps are the test
  phase's, [livery.workshop._metrics.TEST_PHASE][].
- S, the summed test time over every package and every shard.
- p, the measured parallelism: a shard's S over its test steps' wall,
  the median over shards.

The wall at n shards is predicted as F + max(O, (S / p + O) / n). The
first shard runs the unsplit steps, and its tests wait about their
summed wall, so the partition starts the first shard's slice O p item
seconds in ([livery.workshop._metrics.first_shard_head][]): the S + O p
item seconds split evenly over the n shards, and no count brings a
platform under F + O, the first shard with no tests left. The runner
seconds at n are about n F + S / p + O. The slowest platform, the one
with the largest wall at one shard, takes the largest count within
the cap whose every added shard saved at least F, so a shard that
costs more setup than it saves is not proposed. Every other platform
takes the smallest count whose wall is within
[livery.workshop._balance.TOLERANCE][] of the slowest
platform's at its count; one that cannot get there at the cap takes
the cap and is named. The pull request counts apply the same rule
over a pull request's runners when they are fewer than ``[ci]
runners`` names. A platform with fewer than
[livery.workshop._balance.ROWS_NEEDED][] readable rows keeps its count
and takes no part. The cap is ``[ci] shards-max``, which the verb
reads and never writes.

The verb prints the table and the TOML the contract would hold. With
``--write`` it rewrites ``[ci] shards``, and ``[ci]
pull-request-shards`` when the pull request runners are fewer, in the
root ``workshop.toml``, keeping every comment and every other key:
when a count differs from the contract's and the predicted wall at
the proposed counts differs from the wall at the contract's by more
than [livery.workshop._balance.HYSTERESIS][], so a count does not move
back and forth between two readings that predict about the same
wall. With ``--submit`` the change lands on the day's branch,
``chore/balance-<date>``, rendered, committed and submitted unarmed
for a person to merge; the nightly runs that once a day. The
constants here were chosen before the rows could set them.

Reach for `render` for what the verb prints, `read` for the same with
the counts a write judges, `judge` for the write's decision, `write`
and `submit` for the two acts, `readings` for the measures from rows
already in hand, `wall` and `runner_seconds` for the prediction, and
`propose` for the counts.
"""

from __future__ import annotations

import re
import statistics
import tomllib
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from operator import itemgetter
from pathlib import Path
from typing import Any, Literal

from livery import git
from livery.footman import fail
from livery.workshop._ci_context import state_store
from livery.workshop._contract import load_contract
from livery.workshop._metrics import (
    SERIES,
    TEST_PHASE,
    gate_steps,
    read_tail,
    read_tail_window,
    tests_ms,
)
from livery.workshop._narrowing_report import (
    SplitCandidate,
    _read_leg_duration_stats,
    find_split_candidates,
    render_split_advisory,
    split_threshold_seconds,
)
from livery.workshop._triggers import pull_request_runners, shard_counts, shards_max

#: The step the forge times for the gate's own call. Every other step
#: the forge times is the job's setup and teardown, F. Compiled CI names
#: the test-matrix step ``"Test leg"`` and the audit workflow step
#: ``"Audit suite"``; legacy rows named the combined step ``"Check"``.
CALL_STEP = "Check"
CALL_STEPS = frozenset({CALL_STEP, "Test leg", "Audit suite"})

#: The newest full green rows read per platform.
ROWS_READ = 10

#: A platform with fewer readable rows than this keeps its count: a
#: median of two says little. Chosen before the rows could set it.
ROWS_NEEDED = 3

#: Another platform's wall within this fraction of the slowest
#: platform's counts as level with it. Chosen before the rows could
#: set it; a reading of a month of rows may move it.
TOLERANCE = 0.15

#: The write happens only when the predicted wall at the proposed
#: counts differs from the wall at the contract's counts by more than
#: this fraction of the latter, so two readings that predict about the
#: same wall do not move a count back and forth. Chosen before the rows
#: could set it.
HYSTERESIS = 0.10

#: Baseline store fetch, union, and record-push wall overhead (in seconds)
#: that ``[ci] affected-legs`` must save on a median pull request to pay off.
SELECTIVE_OVERHEAD = 30.0

#: Minimum selectable test files a package suite needs before per-item
#: ``[tests] selection = "on"`` can be proposed.
MIN_SELECTION_ITEMS = 3

#: Neutral cold-start skip-share prior used only when neither ``measures``
#: nor narrowed ``metrics`` rows exist yet.
_COLD_START_SKIP_SHARE = 0.50

#: Progressive tail-read batch sizes for ``metrics`` in `read`.
_BALANCE_TAIL_BATCHES = (50, 150)

#: Maximum newest ``measures`` rows read when calibrating selection share.
_MEASURES_TAIL_LIMIT = 200

#: The comment written above a key the balancer adds to the contract.
COMMENTS = {
    "shards": (
        "# The shards each runner's check leg runs as; fm ci.balance --write sets them."
    ),
    "pull-request-shards": (
        "# The shards a pull request's check legs run as; fm ci.balance --write"
        " sets them."
    ),
    "affected-legs": (
        "# Narrow pull requests to affected packages; fm ci.balance --write sets it."
    ),
}

_DISPLAY = re.compile(
    r"^test \((?P<os>[^,()]+), (?P<version>[^,()]+)(?:, (?P<shard>\d+)of\d+)?\)$"
)
_LABEL = re.compile(
    r"^test-(?P<os>.+?)-(?P<version>\d+(?:\.\d+)*)(?:-(?P<shard>\d+)of\d+)?$"
)


def static_wall_seconds(rows: Sequence[Mapping[str, Any]]) -> float:
    """Median wall time in seconds of the unsharded ``static`` job across *rows*."""
    walls: list[float] = []
    for row in rows:
        jobs = row.get("jobs")
        if not isinstance(jobs, Mapping):
            continue
        static_job = jobs.get("static")
        if not isinstance(static_job, Mapping):
            continue
        raw_wall = static_job.get("wall")
        if isinstance(raw_wall, (int, float)) and not isinstance(raw_wall, bool):
            walls.append(float(raw_wall))
    return round(statistics.median(walls), 1) if walls else 0.0


@dataclass(frozen=True)
class Reading:
    """One platform's measures, medians over its readable rows.

    Attributes:
        os: The runner label (``macos-latest``).
        python: The leg's Python (``3.14``).
        seen: The full green rows the platform had among the newest
            [livery.workshop._balance.ROWS_READ][] read.
        rows: Those among them that carry the test steps' wall in
            every shard; the medians are over these.
        fixed: F, the setup and teardown the forge timed around the
            call, in seconds.
        other: O, the summed wall of the gate steps that are not test
            steps, in seconds; zero when the rows name none.
        tests: S, the summed test time over every package and shard,
            in seconds.
        speed: p, the measured parallelism: a shard's S over its test
            steps' wall, the median over shards.
    """

    os: str
    python: str
    seen: int
    rows: int
    fixed: float
    other: float
    tests: float
    speed: float

    @property
    def platform(self) -> str:
        """The platform as the table names it: ``macos-latest, 3.14``."""
        return f"{self.os}, {self.python}"

    @property
    def enough(self) -> bool:
        """Whether the platform has the rows a proposal needs."""
        return self.rows >= ROWS_NEEDED


@dataclass(frozen=True)
class ShardProposal:
    """The counts a set of readings proposes.

    Attributes:
        counts: The count per runner label, one entry per runner with
            enough rows; a runner with two Pythons takes the larger.
        slowest: The slowest platform, as the table names it; empty
            when no platform had enough rows.
        wall: The slowest platform's predicted wall at its count, in
            seconds.
        unsharded: Its predicted wall at one shard.
        capped: The platforms that took the cap without reaching the
            tolerance, as the table names them.
    """

    counts: dict[str, int]
    slowest: str = ""
    wall: float = 0.0
    unsharded: float = 0.0
    capped: tuple[str, ...] = ()


@dataclass(frozen=True)
class Proposal:
    """One proposed CI tuning change from ``ci.balance`` or an extension.

    Separates performance proposals (such as shard counts, eligible to
    auto-merge under ``[ci] auto-balance = true``) from policy/safety
    proposals (such as ``[ci] main-check = "never"``), which must keep
    ``auto_merge = False`` so policy tuning never silently auto-merges.

    Attributes:
        name: Short machine identifier for the proposal (e.g. ``"shards"``).
        summary: One-line human summary used in commit/PR subjects and reports.
        apply: Callable ``(root: Path) -> None`` that writes the change into
            the workspace.
        needs_sync: Whether ``fm sync`` must run after ``apply`` before
            committing.
        auto_merge: Whether this proposal may arm auto-merge when
            ``[ci] auto-balance = true``. Defaults to False.
        detail: Optional longer explanation (for commit body or reports).
        kind: Proposal classification: ``"performance"`` or ``"policy"``.
            Policy proposals refuse ``auto_merge = True``.
    """

    name: str
    summary: str
    apply: Callable[[Path], None]
    needs_sync: bool = True
    auto_merge: bool = False
    detail: str = ""
    kind: Literal["performance", "policy"] = "performance"

    def __post_init__(self) -> None:
        if self.kind == "policy" and self.auto_merge:
            raise ValueError(
                f"policy proposal {self.name!r} must set auto_merge=False:"
                " policy tuning never silently auto-merges"
            )


def wall(reading: Reading, shards: int) -> float:
    """The leg's predicted wall at *shards*, in seconds: F + max(O, (S / p + O) / n)."""
    spread = (reading.tests / reading.speed + reading.other) / shards
    return reading.fixed + max(reading.other, spread)


def runner_seconds(reading: Reading, shards: int) -> float:
    """About what *shards* runners spend together, in seconds: n F + S / p + O."""
    return shards * reading.fixed + reading.tests / reading.speed + reading.other


def _unsharded(reading: Reading) -> float:
    return wall(reading, 1)


def propose(readings: Sequence[Reading], *, cap: int) -> ShardProposal:
    """The counts for *readings* within *cap*; a platform short of rows takes no part.

    The slowest platform's count stops at the first added shard that
    saves less than its setup. Every other platform takes the smallest
    count within the tolerance of the slowest platform's wall, or the
    cap, named in ``capped``.
    """
    cap = max(1, cap)
    able = [reading for reading in readings if reading.enough]
    if not able:
        return ShardProposal({})
    slowest = max(able, key=_unsharded)
    count = 1
    while (
        count < cap and wall(slowest, count) - wall(slowest, count + 1) >= slowest.fixed
    ):
        count += 1
    target = wall(slowest, count) * (1 + TOLERANCE)
    counts: dict[str, int] = {}
    capped: list[str] = []
    for reading in able:
        if reading is slowest:
            chosen = count
        else:
            chosen = next(
                (n for n in range(1, cap + 1) if wall(reading, n) <= target), cap
            )
            if wall(reading, chosen) > target:
                capped.append(reading.platform)
        counts[reading.os] = max(counts.get(reading.os, 0), chosen)
    return ShardProposal(
        counts, slowest.platform, wall(slowest, count), wall(slowest, 1), tuple(capped)
    )


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _platform(name: str, job: Mapping[str, Any]) -> tuple[str, str, int] | None:
    """The os, Python and shard index of a check job; None for another job.

    The display name first (``check (ubuntu-latest, 3.14, 2of4)``),
    then the leg label the job's row carries under ``scope.leg``,
    which is how a GitLab job, displayed as the bare ``check``, names
    its runner. An unsharded job is shard 1.
    """
    match = _DISPLAY.match(name)
    if match is None:
        scope = job.get("scope")
        leg = str(scope.get("leg") or "") if isinstance(scope, Mapping) else ""
        match = _LABEL.match(leg)
    if match is None:
        return None
    return match["os"], match["version"], int(match["shard"] or 1)


def _full_green(job: Mapping[str, Any]) -> bool:
    scope = job.get("scope")
    return (
        job.get("conclusion") == "success"
        and isinstance(scope, Mapping)
        and scope.get("scope") == "full"
        and not scope.get("narrowed")
    )


def _traced_check_ms(job: Mapping[str, Any]) -> float:
    """Traced gate wall inside the ``Check`` step, in ms; 0 when unavailable."""
    total = _number(job.get("total_ms"))
    if total is not None and total > 0.0:
        return total
    tasks = job.get("tasks")
    if isinstance(tasks, Mapping):
        check = _number(tasks.get("check"))
        if check is not None and check > 0.0:
            return check
    return 0.0


def _untraced_check_ms(job: Mapping[str, Any]) -> float:
    """Untraced overhead inside the ``Check`` step, in ms; 0 when unavailable."""
    traced = _traced_check_ms(job)
    if traced <= 0.0:
        return 0.0
    raw_steps = job.get("steps")
    call_ms = sum(
        _number(step.get("ms")) or 0.0
        for step in raw_steps or []
        if isinstance(step, Mapping) and step.get("name") in CALL_STEPS
    )
    if call_ms <= 0.0:
        return 0.0
    return max(0.0, call_ms - traced)


def _fixed_ms(job: Mapping[str, Any]) -> float:
    """Fixed per-shard overhead in ms: non-``Check`` steps plus untraced ``Check`` wall.

    Untraced ``Check`` overhead covers wrapper work inside the ``Check`` step
    outside the profiled gate trace. When forge step timings are absent, falls
    back to ``wall_ms - traced``.
    """
    traced = _traced_check_ms(job)
    raw_steps = job.get("steps")
    steps = [step for step in raw_steps or [] if isinstance(step, Mapping)]
    if steps:
        other = 0.0
        call_ms = 0.0
        for step in steps:
            ms = _number(step.get("ms")) or 0.0
            if step.get("name") in CALL_STEPS:
                call_ms += ms
            else:
                other += ms
        untraced = max(0.0, call_ms - traced) if call_ms > 0.0 and traced > 0.0 else 0.0
        return other + untraced
    wall_ms = _number(job.get("wall_ms"))
    if wall_ms is not None and wall_ms > 0.0 and traced > 0.0:
        return max(0.0, wall_ms - traced)
    return 0.0


def _other_ms(job: Mapping[str, Any], steps: Mapping[str, float]) -> float:
    """Wall-clock ms of unsplit (non-test) gate steps: ``unsplit_ms`` union or sum."""
    recorded = _number(job.get("unsplit_ms"))
    if recorded is not None and recorded >= 0.0:
        return recorded
    return sum(ms for key, ms in steps.items() if not key.startswith(TEST_PHASE))


@dataclass(frozen=True)
class _Measures:
    fixed: float
    other: float
    tests: float
    speed: float


def _measure(shards: Sequence[Mapping[str, Any]]) -> _Measures | None:
    """One row's measures for a platform from its shards' jobs, the first shard first.

    None when a shard carries no test step's wall or no test time: p
    cannot be read from it. A shard's test wall is its test steps'
    summed.
    """
    speeds: list[float] = []
    total = 0.0
    for job in shards:
        steps = gate_steps(job)
        test_ms = sum(ms for key, ms in steps.items() if key.startswith(TEST_PHASE))
        tests = tests_ms(job.get("packages"))
        if test_ms <= 0 or tests <= 0:
            return None
        speeds.append(tests / test_ms)
        total += tests
    steps = gate_steps(shards[0])
    other = _other_ms(shards[0], steps)
    return _Measures(
        _fixed_ms(shards[0]) / 1000.0,
        other / 1000.0,
        total / 1000.0,
        statistics.median(speeds),
    )


def _measure_folded(job: Mapping[str, Any]) -> _Measures | None:
    """One row's measures from a folded sharded leg.

    ``ci.fold`` keeps the first shard's ``task_steps`` and ``steps`` on
    the folded entry, sums ``packages`` across every shard, and lists
    each shard's own ``packages`` under ``shard.shards``. The total test
    time comes from the folded ``packages``; ``p`` comes from the first
    shard's own ``packages`` over its test step wall so the ratio stays
    on one shard's scale.
    """
    shard_meta = job.get("shard")
    if not isinstance(shard_meta, Mapping):
        return None
    sub_shards = shard_meta.get("shards")
    if not isinstance(sub_shards, list | tuple) or not sub_shards:
        return None
    first_sub = sub_shards[0]
    if not isinstance(first_sub, Mapping):
        return None
    steps = gate_steps(job)
    test_ms = sum(ms for key, ms in steps.items() if key.startswith(TEST_PHASE))
    total = tests_ms(job.get("packages"))
    first_tests = tests_ms(first_sub.get("packages"))
    if test_ms <= 0 or total <= 0 or first_tests <= 0:
        return None
    other = _other_ms(job, steps)
    return _Measures(
        _fixed_ms(job) / 1000.0,
        other / 1000.0,
        total / 1000.0,
        first_tests / test_ms,
    )


def readings(rows: Sequence[Mapping[str, Any]]) -> list[Reading]:
    """Each platform's reading from *rows*, newest first; the platforms in name order.

    A row counts for a platform when every job of that platform in it
    ran the full gate and succeeded, and the newest
    [livery.workshop._balance.ROWS_READ][] such rows are read. Among
    them, a row whose shard carries no test step's wall is seen and
    not read. A job that is not a check leg is skipped.
    """
    seen: dict[tuple[str, str], int] = defaultdict(int)
    measures: dict[tuple[str, str], list[_Measures]] = defaultdict(list)
    for row in rows:
        jobs = row.get("jobs")
        if not isinstance(jobs, Mapping):
            continue
        by_platform: dict[tuple[str, str], list[tuple[int, Mapping[str, Any]]]] = (
            defaultdict(list)
        )
        for name, job in jobs.items():
            if not isinstance(job, Mapping):
                continue
            found = _platform(str(name), job)
            if found is not None:
                by_platform[found[:2]].append((found[2], job))
        for key, shards in by_platform.items():
            if seen[key] >= ROWS_READ:
                continue
            folded = [job for _, job in shards if isinstance(job.get("shard"), Mapping)]
            if folded:
                row_job = folded[0]
                raw_shards = [
                    job
                    for _, job in shards
                    if not isinstance(job.get("shard"), Mapping)
                ]
                if not _full_green(row_job) or any(
                    job.get("conclusion") != "success" for job in raw_shards
                ):
                    continue
                seen[key] += 1
                measured = _measure_folded(row_job)
                if measured is not None:
                    measures[key].append(measured)
                continue
            shards.sort(key=itemgetter(0))
            if not all(_full_green(job) for _, job in shards):
                continue
            seen[key] += 1
            measured = _measure([job for _, job in shards])
            if measured is not None:
                measures[key].append(measured)
    out: list[Reading] = []
    for key in sorted(seen):
        taken = measures.get(key, [])
        out.append(
            Reading(
                key[0],
                key[1],
                seen[key],
                len(taken),
                fixed=statistics.median([m.fixed for m in taken]) if taken else 0.0,
                other=statistics.median([m.other for m in taken]) if taken else 0.0,
                tests=statistics.median([m.tests for m in taken]) if taken else 0.0,
                speed=statistics.median([m.speed for m in taken]) if taken else 0.0,
            )
        )
    return out


def _platform_lines(reading: Reading, cap: int) -> list[str]:
    """The table of one platform, or the line saying why it keeps its count."""
    if not reading.enough:
        if reading.rows < reading.seen:
            return [
                f"  {reading.platform}: keeps its count: {reading.seen} full green"
                f" row(s), {reading.rows} with the test steps' wall ({TEST_PHASE}*),"
                f" {ROWS_NEEDED} needed"
            ]
        return [
            f"  {reading.platform}: keeps its count: {reading.seen} full green"
            f" row(s), {ROWS_NEEDED} needed"
        ]
    lines = [
        f"  {reading.platform}: {reading.rows} row(s): F {reading.fixed:.0f} s,"
        f" O {reading.other:.0f} s, S {reading.tests:.0f} s, p {reading.speed:.1f}",
        f"    {'shards':>6} {'wall':>8} {'runner s':>10}",
    ]
    lines.extend(
        f"    {n:>6} {wall(reading, n):>6.0f} s {runner_seconds(reading, n):>8.0f} s"
        for n in range(1, cap + 1)
    )
    return lines


def _toml_line(
    key: str,
    proposal: ShardProposal,
    runners: Sequence[str],
    current: Mapping[str, int] | None = None,
) -> str:
    """The TOML the contract would hold for *key*, or why there is none."""
    if not proposal.counts:
        return (
            f"  nothing proposed: no platform has {ROWS_NEEDED} full green rows"
            " with the test steps' wall"
        )
    merged = (
        {
            runner: proposal.counts.get(runner, current.get(runner, 1))
            for runner in runners
        }
        if current is not None
        else proposal.counts
    )
    sharded = _ordered(merged, runners)
    if not sharded:
        return f"  [ci] {key}: none, every platform runs as one shard"
    return f"  [ci] {key} = {spell(sharded)}"


def _ordered(counts: Mapping[str, int], runners: Sequence[str]) -> dict[str, int]:
    """The counts above one, in the order of *runners*, as the contract holds them."""
    return {runner: counts[runner] for runner in runners if counts.get(runner, 1) > 1}


def spell(table: Mapping[str, int]) -> str:
    """*table* as the contract spells an inline table; ``none`` when empty."""
    if not table:
        return "none"
    return "{ " + ", ".join(f'"{runner}" = {n}' for runner, n in table.items()) + " }"


def _wall_line(what: str, proposal: ShardProposal) -> list[str]:
    if not proposal.counts:
        return []
    return [
        f"  predicted {what} wall: {proposal.wall:.0f} s for the slowest leg,"
        f" from {proposal.unsharded:.0f} s"
    ]


def report(
    readings: Sequence[Reading],
    *,
    cap: int,
    runners: Sequence[str],
    pull_request_runners: Sequence[str] | None = None,
    current: Mapping[str, int] | None = None,
    pull_request_current: Mapping[str, int] | None = None,
) -> list[str]:
    """The lines the verb prints below the window line: the tables, then the proposal.

    Every reading gets its table or its reason; a runner in *runners*
    without a reading keeps its count and says so. The proposal is
    over the readings of *runners*; the pull request proposal over
    *pull_request_runners* when that list is shorter, else the counts
    are the same and say so. When *current* (or *pull_request_current*)
    is given, runners that kept their count retain their contract count
    in the printed TOML line.
    """
    cap = max(1, cap)
    lines: list[str] = []
    for reading in readings:
        lines.extend(_platform_lines(reading, cap))
    present = {reading.os for reading in readings}
    lines.extend(
        f"  {runner}: keeps its count: 0 full green row(s), {ROWS_NEEDED} needed"
        for runner in runners
        if runner not in present
    )
    full = propose([r for r in readings if r.os in runners], cap=cap)
    lines.extend(_named_capped(readings, full, cap))
    lines.append(_toml_line("shards", full, runners, current))
    narrower = pull_request_runners is not None and len(pull_request_runners) < len(
        runners
    )
    pulls = (
        propose([r for r in readings if r.os in (pull_request_runners or ())], cap=cap)
        if narrower
        else None
    )
    if pulls is not None:
        lines.extend(_named_capped(readings, pulls, cap))
        lines.append(
            _toml_line(
                "pull-request-shards",
                pulls,
                pull_request_runners or (),
                pull_request_current,
            )
        )
    elif full.counts:
        lines.append("  [ci] pull-request-shards: the same")
    lines.extend(_wall_line("run", full))
    if pulls is not None:
        lines.extend(_wall_line("pull request", pulls))
    return lines


def _named_capped(
    readings: Sequence[Reading], proposal: ShardProposal, cap: int
) -> list[str]:
    """One line per platform that took the cap without reaching the tolerance."""
    by_platform = {reading.platform: reading for reading in readings}
    percent = round(TOLERANCE * 100)
    return [
        f"  {platform} takes the cap, {cap}: {wall(by_platform[platform], cap):.0f} s"
        f" is not within {percent}% of {proposal.wall:.0f} s"
        for platform in proposal.capped
    ]


def _day(entry: Mapping[str, Any]) -> str:
    """The day a row's run was created, else the day the store stamped it."""
    stamp = str(entry.get("created_at") or entry.get("when") or "")
    return stamp[:10] or "an unknown day"


@dataclass(frozen=True)
class Counts:
    """One key's count per runner: the contract's, the proposal's, walls, and runner s.

    Attributes:
        key: ``shards`` or ``pull-request-shards``.
        runners: The runners the key covers, in the contract's order.
        current: The count per runner the contract gives, one where it
            is silent.
        proposed: The count per runner the proposal gives; a runner
            whose platform keeps its count has its current one.
        before: The predicted wall of the slowest leg at the current
            counts, in seconds, over the platforms with enough rows.
        after: The same at the proposed counts.
        runner_before: Summed predicted runner seconds across all able
            platforms at the current counts; 0 when omitted.
        runner_after: Summed predicted runner seconds across all able
            platforms at the proposed counts; 0 when omitted.
    """

    key: str
    runners: tuple[str, ...]
    current: dict[str, int]
    proposed: dict[str, int]
    before: float
    after: float
    runner_before: float = 0.0
    runner_after: float = 0.0

    @property
    def changed(self) -> bool:
        """Whether a count differs between the proposal and the contract."""
        return self.proposed != self.current

    @property
    def runner_improved(self) -> bool:
        """Whether summed runner seconds drop past the hysteresis threshold."""
        return (
            self.runner_before > 0.0
            and (self.runner_before - self.runner_after)
            > HYSTERESIS * self.runner_before
        )

    @property
    def moved(self) -> bool:
        """Whether the wall or summed runner seconds move past the hysteresis."""
        return (
            abs(self.after - self.before) > HYSTERESIS * self.before
            or self.runner_improved
        )

    @property
    def runner_acceptable(self) -> bool:
        """Whether runner seconds drop or buy at least 1 s of wall gain per runner s."""
        if self.runner_before <= 0.0 and self.runner_after <= 0.0:
            return True
        wall_saved = self.before - self.after
        runner_saved = self.runner_before - self.runner_after
        if wall_saved > 0.0:
            return runner_saved >= 0.0 or (-runner_saved) <= wall_saved
        return (
            runner_saved > HYSTERESIS * self.runner_before
            and (-wall_saved) <= runner_saved
        )

    @property
    def table(self) -> dict[str, int]:
        """The proposed counts as the contract holds them: those above one, in order."""
        return _ordered(self.proposed, self.runners)

    @property
    def held(self) -> dict[str, int]:
        """The current counts as the contract holds them."""
        return _ordered(self.current, self.runners)


@dataclass(frozen=True)
class Balance:
    """One reading of the record: the verb's lines and the counts a write judges.

    Attributes:
        lines: The window line, the tables and the proposal, as `render`
            prints them.
        shards: The counts of ``[ci] shards`` over ``[ci] runners``;
            None when the record proposed nothing, and ``reason`` says
            why.
        pull_request: The counts of ``[ci] pull-request-shards`` over
            ``[ci] pull-request-runners`` when that list is shorter than
            ``[ci] runners``; None otherwise, and a write leaves the key
            as it is.
        reason: Why the record proposed nothing; empty when it did.
        rows: The newest-first raw metrics rows read from the store, forwarded
            to ``ci.balance.proposals`` contributors.
        measures: The newest-first selection measure rows read from the store,
            used to calibrate per-runner selection thresholds.
        split_advisories: Slow multi-test files exceeding platform thresholds.
    """

    lines: list[str]
    shards: Counts | None = None
    pull_request: Counts | None = None
    reason: str = ""
    rows: tuple[Mapping[str, Any], ...] = ()
    measures: tuple[Mapping[str, Any], ...] = ()
    split_advisories: tuple[SplitCandidate, ...] = ()


@dataclass(frozen=True)
class Verdict:
    """A write's decision on a `Balance`: the tables for the contract, or why none.

    Attributes:
        tables: The table per key the write puts in the contract, an
            empty one removing the key; None when nothing is written.
        why: Why nothing is written; empty when something is.
        what: The wall the decision read, ``run`` or ``pull request``.
        before: That wall at the contract's counts, in seconds.
        after: That wall at the proposed counts.
        runner_before: Summed predicted runner seconds at the current counts.
        runner_after: Summed predicted runner seconds at the proposed counts.
    """

    tables: dict[str, dict[str, int]] | None
    why: str = ""
    what: str = ""
    before: float = 0.0
    after: float = 0.0
    runner_before: float = 0.0
    runner_after: float = 0.0


def counts(
    readings: Sequence[Reading],
    *,
    key: str,
    runners: Sequence[str],
    current: Mapping[str, int],
    cap: int,
) -> Counts:
    """One key's counts over *runners*: *current*, the proposal, walls, and runner s.

    A runner whose platform has too few rows keeps its current count.
    The walls are the slowest leg's among the platforms with enough
    rows, at the current counts and at the proposed ones.
    """
    proposal = propose([r for r in readings if r.os in runners], cap=cap)
    proposed = {
        runner: proposal.counts.get(runner, current[runner]) for runner in runners
    }
    able = [r for r in readings if r.os in runners and r.enough]
    return Counts(
        key,
        tuple(runners),
        dict(current),
        proposed,
        max((wall(r, current[r.os]) for r in able), default=0.0),
        max((wall(r, proposed[r.os]) for r in able), default=0.0),
        sum(runner_seconds(r, current[r.os]) for r in able),
        sum(runner_seconds(r, proposed[r.os]) for r in able),
    )


def _cap(ci: dict[str, Any], cap: int) -> int:
    """The cap the proposal stays within: ``[ci] shards-max``, or *cap* when under it.

    Zero reads the contract's. A *cap* above the contract's refuses by
    name: a count above ``[ci] shards-max`` is one the contract refuses
    at its next load.
    """
    most = shards_max(ci)
    if cap <= 0:
        return most
    if cap > most:
        fail(
            f"--max={cap} is above [ci] shards-max, {most}: raise the cap in the"
            " contract, or lower --max"
        )
    return cap


def split_advisories(
    root: Path,
    *,
    runners: Sequence[str],
    measured: Sequence[Reading] = (),
    store: git.StateStore | None = None,
) -> tuple[SplitCandidate, ...]:
    """Collect slow multi-test file advisories for configured check legs."""
    from livery.workshop._shard import DURATIONS

    target_store = state_store(root) if store is None else store
    legs: list[str] = []
    seen_slugs: set[str] = set()
    for reading in measured:
        if reading.os not in runners or split_threshold_seconds(reading.os) is None:
            continue
        leg = f"test-{reading.os}-{reading.python}"
        slug = git.slug(leg)
        if slug not in seen_slugs:
            seen_slugs.add(slug)
            legs.append(leg)
    try:
        listed = DURATIONS.listed(target_store)
    except git.GitError:
        listed = None
    for key in listed or ():
        leg = key[0]
        slug = git.slug(leg)
        if (
            slug not in seen_slugs
            and split_threshold_seconds(leg) is not None
            and any(git.slug(runner) in slug or runner in leg for runner in runners)
        ):
            seen_slugs.add(slug)
            legs.append(leg)
    candidates: list[SplitCandidate] = []
    for leg in legs:
        try:
            durations, item_tests = _read_leg_duration_stats(target_store, leg)
        except git.GitError:
            continue
        if not durations:
            continue
        candidates.extend(
            find_split_candidates(durations, leg=leg, item_tests=item_tests, root=root)
        )
    candidates.sort(key=lambda entry: (-entry.duration, entry.item, entry.leg))
    return tuple(candidates)


def _read_measures_tail(store: git.StateStore) -> tuple[Mapping[str, Any], ...]:
    """Read newest selection measure rows via ``only=``; empty when unavailable."""
    from livery.workshop._proved import MEASURES

    try:
        found = read_tail(store, limit=_MEASURES_TAIL_LIMIT, series=MEASURES)
    except git.GitError:
        return ()
    if found.failed:
        return ()
    return tuple(row.data for row in found.rows)


def _target_runners_if_readable(root: Path) -> tuple[str, ...] | None:
    """Configured ``[ci] runners`` when ``workshop.toml`` is readable, else None."""
    contract_path = root / "workshop.toml"
    if not contract_path.is_file():
        return None
    try:
        ci = load_contract(contract_path).get("ci") or {}
    except (OSError, ValueError, SystemExit):
        return None
    return tuple(str(runner) for runner in ci.get("runners") or ["ubuntu-latest"])


def read(root: Path, *, cap: int = 0) -> Balance:
    """Read the record and the contract: what ``fm ci.balance`` prints, and the counts.

    Reads the newest metrics tail via ``only=`` batches (avoiding full-history
    blob scans) alongside selection measures and the root contract's ``[ci]
    runners``, ``[ci] pull-request-runners``, ``[ci] shards``, ``[ci]
    pull-request-shards`` and ``[ci] shards-max``. *cap* is ``--max``,
    zero for the contract's cap. An unreadable series prints its reason
    and proposes nothing; an empty one says so.
    """
    target_store = state_store(root)
    target_runners = _target_runners_if_readable(root)

    def _enough_metrics(seen_rows: Sequence[git.Row]) -> bool:
        found_readings = readings([row.data for row in seen_rows])
        if not found_readings:
            return False
        by_os: dict[str, int] = {}
        for item in found_readings:
            by_os[item.os] = max(by_os.get(item.os, 0), item.seen)
        if target_runners is not None:
            return all(by_os.get(runner, 0) >= ROWS_READ for runner in target_runners)
        return all(seen >= ROWS_READ for seen in by_os.values())

    found = read_tail_window(
        target_store,
        batch_sizes=_BALANCE_TAIL_BATCHES,
        series=SERIES,
        done=_enough_metrics,
    )
    if found.failed:
        return Balance(
            [f"  {found.reason}", "  nothing proposed: the record could not be read"],
            reason="the record could not be read",
        )
    entries = [row.data for row in found.rows]
    if not entries:
        return Balance(
            [
                "  no timing rows yet: the gate job writes one per run",
                "  nothing proposed: the record holds no row",
            ],
            reason="the record holds no row",
        )
    lines = [f"  {line}" for line in found.skipped]
    lines.append(
        f"  {len(entries)} run(s) in the window, {_day(entries[-1])} to"
        f" {_day(entries[0])}; the newest {ROWS_READ} full green row(s) per platform"
        " are read"
    )
    ci = load_contract(root / "workshop.toml").get("ci") or {}
    runners = [str(runner) for runner in ci.get("runners") or ["ubuntu-latest"]]
    pulls = pull_request_runners(ci)
    cap = _cap(ci, cap)
    measured = readings(entries)
    measure_rows = _read_measures_tail(target_store)
    advisories = split_advisories(
        root, runners=runners, measured=measured, store=target_store
    )
    if not any(r.enough and r.os in runners for r in measured):
        lines.extend(
            report(measured, cap=cap, runners=runners, pull_request_runners=pulls)
        )
        lines.extend(render_split_advisory(advisories))
        return Balance(
            lines,
            reason=(
                f"no platform has {ROWS_NEEDED} full green rows with the test"
                " steps' wall"
            ),
            rows=tuple(entries),
            measures=measure_rows,
            split_advisories=advisories,
        )
    current = shard_counts(ci, key="shards", runners=runners, listed="[ci] runners")
    shards = counts(measured, key="shards", runners=runners, current=current, cap=cap)
    pull_request = None
    held: dict[str, int] | None = None
    if len(pulls) < len(runners):
        if ci.get("pull-request-shards") is None:
            held = {runner: current[runner] for runner in pulls}
        else:
            held = shard_counts(
                ci,
                key="pull-request-shards",
                runners=pulls,
                listed="[ci] pull-request-runners",
            )
        pull_request = counts(
            measured, key="pull-request-shards", runners=pulls, current=held, cap=cap
        )
    lines.extend(
        report(
            measured,
            cap=cap,
            runners=runners,
            pull_request_runners=pulls,
            current=current,
            pull_request_current=held,
        )
    )
    lines.extend(render_split_advisory(advisories))
    return Balance(
        lines,
        shards,
        pull_request,
        rows=tuple(entries),
        measures=measure_rows,
        split_advisories=advisories,
    )


def render(root: Path, *, cap: int = 0) -> list[str]:
    """What ``fm ci.balance`` prints: the window, the tables, the proposal.

    `read` with the counts left out; *cap* means what it means there.
    """
    return read(root, cap=cap).lines


def judge(balance: Balance) -> Verdict:
    """Decide what a write puts in the contract for *balance*, or why nothing.

    Nothing is written when the record proposed nothing, when every
    count is the contract's, when the predicted wall and runner seconds
    stay within the hysteresis of the contract's counts, or when the
    change inflates runner seconds more than it reduces predicted wall.
    The run wall decides, over ``[ci] runners``; when the run's counts
    are the contract's and only the pull request's differ, the pull
    request wall decides. Otherwise the tables are ``[ci] shards`` and,
    when the pull request runners are fewer, ``[ci]
    pull-request-shards``, both at the proposal.
    """
    shards = balance.shards
    if shards is None:
        return Verdict(None, f"nothing written: {balance.reason}")
    pulls = balance.pull_request
    if shards.changed:
        judged, what = shards, "run"
    elif pulls is not None and pulls.changed:
        judged, what = pulls, "pull request"
    else:
        return Verdict(None, "nothing written: every count is the contract's")
    if not judged.moved:
        return Verdict(
            None,
            f"nothing written: the predicted {what} wall moves from"
            f" {judged.before:.0f} s to {judged.after:.0f} s, within"
            f" {round(HYSTERESIS * 100)}%",
        )
    if not judged.runner_acceptable:
        wall_saved = judged.before - judged.after
        runner_added = judged.runner_after - judged.runner_before
        if wall_saved > 0.0:
            reason = (
                f"nothing written: runner seconds move from"
                f" {judged.runner_before:.0f} s to {judged.runner_after:.0f} s"
                f" (+{runner_added:.0f} s), exceeding the {wall_saved:.0f} s"
                f" predicted {what} wall gain"
            )
        else:
            reason = (
                f"nothing written: runner seconds move from"
                f" {judged.runner_before:.0f} s to {judged.runner_after:.0f} s"
                f" without justifying the predicted {what} wall change"
                f" ({judged.before:.0f} s to {judged.after:.0f} s)"
            )
        return Verdict(None, reason)
    tables = {"shards": shards.table}
    if pulls is not None:
        tables["pull-request-shards"] = pulls.table
    return Verdict(
        tables,
        "",
        what,
        judged.before,
        judged.after,
        judged.runner_before,
        judged.runner_after,
    )


#: The ``[ci]`` header, on a line of its own, a comment after it allowed.
_CI_HEADER = re.compile(r"^[ \t]*\[[ \t]*ci[ \t]*\][ \t]*(?:#.*)?$")

#: Any table header: the line's first character after its indent is ``[``.
_HEADER = re.compile(r"^[ \t]*\[")

#: A key's line, bare or quoted, up to its ``=``.
_KEY_LINE = re.compile(r'^([ \t]*)(?:([A-Za-z0-9_-]+)|"([^"]*)")[ \t]*=')


def _value_end(
    lines: Sequence[str], first: int, end: int, column: int
) -> tuple[int, str]:
    """Where the value at *column* of line *first* ends, and its trailing comment.

    The value ends on the first line that closes every bracket it
    opened, brackets inside strings and comments not counted; the
    comment is the one after the value on that line, empty without
    one.
    """
    depth = 0
    quote = ""
    line = first
    at = column
    while line < end:
        text = lines[line]
        comment = ""
        while at < len(text):
            char = text[at]
            if quote:
                if char == "\\" and quote.startswith('"'):
                    at += 2
                elif text.startswith(quote, at):
                    at += len(quote)
                    quote = ""
                else:
                    at += 1
                continue
            if char == "#":
                comment = text[at:].rstrip()
                break
            if char in "\"'":
                quote = char * 3 if text.startswith(char * 3, at) else char
                at += len(quote)
                continue
            if char in "[{":
                depth += 1
            elif char in "]}":
                depth -= 1
            at += 1
        if depth <= 0 and not quote:
            return line, comment
        line += 1
        at = 0
    return end - 1, ""


@dataclass(frozen=True)
class _Key:
    """One key of the ``[ci]`` table as written.

    Attributes:
        name: The key, unquoted.
        first: The line its name stands on.
        last: The line its value ends on, the same for a one-line value.
        comment: The comment after the value on its last line; empty
            without one.
        indent: What stands before the name on its line.
    """

    name: str
    first: int
    last: int
    comment: str
    indent: str


def _keys(lines: Sequence[str], start: int, end: int) -> list[_Key]:
    """The keys of the lines *start* to *end*, in order."""
    found: list[_Key] = []
    line = start
    while line < end:
        match = _KEY_LINE.match(lines[line])
        if match is None:
            line += 1
            continue
        last, comment = _value_end(lines, line, end, match.end())
        found.append(
            _Key(match.group(2) or match.group(3), line, last, comment, match.group(1))
        )
        line = last + 1
    return found


def _section_table(lines: Sequence[str], section: str) -> tuple[int, int] | None:
    """The ``[<section>]`` header's line and the line after its last; None without."""
    pattern = re.compile(rf"^[ \t]*\[[ \t]*{re.escape(section)}[ \t]*\][ \t]*(?:#.*)?$")
    header = next((i for i, line in enumerate(lines) if pattern.match(line)), None)
    if header is None:
        return None
    end = next(
        (i for i in range(header + 1, len(lines)) if _HEADER.match(lines[i])),
        len(lines),
    )
    return header, end


def _ci_table(lines: Sequence[str]) -> tuple[int, int] | None:
    """The ``[ci]`` header's line and the line after its last; None without one."""
    return _section_table(lines, "ci")


def holds_section_key(text: str, section: str, key: str) -> bool:
    """Whether *text*'s ``[<section>]`` table spells *key* as one of its own keys."""
    lines = text.split("\n")
    table = _section_table(lines, section)
    if table is None:
        return False
    header, end = table
    return any(found.name == key for found in _keys(lines, header + 1, end))


def holds_key(text: str, key: str) -> bool:
    """Whether *text*'s ``[ci]`` table spells *key* as one of its own keys."""
    return holds_section_key(text, "ci", key)


def rewrite_scalar(
    text: str,
    section: str,
    key: str,
    value: str | None,
    *,
    comment: str = "",
) -> str:
    """*text* with ``[<section>] <key> = <value>`` (or removed when *value* is None).

    Preserves comments and unrelated keys. When removing the only key in
    ``[<section>]`` and no comments remain inside that table, removes the
    empty ``[<section>]`` header as well.
    """
    lines = text.split("\n")
    found = _section_table(lines, section)
    if found is None:
        if value is None:
            return text
        base = text.rstrip("\n")
        prefix = base + "\n\n" if base else ""
        note = f"{comment}\n" if comment else ""
        return f"{prefix}[{section}]\n{note}{key} = {value}\n"
    header, end = found
    keys = _keys(lines, header + 1, end)
    for held in keys:
        if held.name != key:
            continue
        if value is not None:
            spelled = f"{key} = {value}"
            after = f"  {held.comment}" if held.comment else ""
            lines[held.first : held.last + 1] = [held.indent + spelled + after]
            return "\n".join(lines)
        above = held.first
        while above > header + 1 and lines[above - 1].strip().startswith("#"):
            above -= 1
        del lines[above : held.last + 1]
        new_end = end - (held.last + 1 - above)
        remaining = [line for line in lines[header + 1 : new_end] if line.strip()]
        if not remaining:
            sec_above = header
            while sec_above > 0 and not lines[sec_above - 1].strip():
                sec_above -= 1
            del lines[sec_above:new_end]
            if sec_above > 0 and sec_above < len(lines) and lines[sec_above].strip():
                lines.insert(sec_above, "")
        return "\n".join(lines)
    if value is None:
        return text
    spelled = f"{key} = {value}"
    if keys:
        indent, at = keys[-1].indent, keys[-1].last + 1
    else:
        indent, at = "", header + 1
    insert = [indent + comment, indent + spelled] if comment else [indent + spelled]
    lines[at:at] = insert
    return "\n".join(lines)


def rewrite(text: str, key: str, table: Mapping[str, int]) -> str:
    """*text* with ``[ci] <key>`` at *table*, every other line kept as written.

    A key the table holds is rewritten in place as one inline table,
    its trailing comment kept, however many lines it spanned; an
    empty *table* removes the key with the comment lines directly
    above it, since a comment on a key that is gone misleads. A key
    the table lacks is added after its last key, under its own comment
    ([livery.workshop._balance.COMMENTS][]), or under the header when
    the table has none; a contract without a ``[ci]`` table gains one
    at its end. An absent key with an empty *table* changes nothing.
    """
    lines = text.split("\n")
    spelled = f"{key} = {spell(table)}"
    found = _ci_table(lines)
    if found is None:
        if not table:
            return text
        base = text.rstrip("\n")
        return (base + "\n\n" if base else "") + f"[ci]\n{COMMENTS[key]}\n{spelled}\n"
    header, end = found
    keys = _keys(lines, header + 1, end)
    for held in keys:
        if held.name != key:
            continue
        if table:
            after = f"  {held.comment}" if held.comment else ""
            lines[held.first : held.last + 1] = [held.indent + spelled + after]
        else:
            above = held.first
            while above > header + 1 and lines[above - 1].strip().startswith("#"):
                above -= 1
            del lines[above : held.last + 1]
        return "\n".join(lines)
    if not table:
        return text
    if keys:
        indent, at = keys[-1].indent, keys[-1].last + 1
    else:
        indent, at = "", header + 1
    lines[at:at] = [indent + COMMENTS[key], indent + spelled]
    return "\n".join(lines)


def write(root: Path, balance: Balance) -> dict[str, dict[str, int]] | None:
    """Rewrite the contract's counts when `judge` says to; the tables written, or None.

    Prints what each key becomes and the wall the decision read, or
    why nothing is written. Refuses by name when a key the contract
    holds is not spelled as a key of the ``[ci]`` table, as a
    ``[ci.shards]`` table or a dotted key: the rewrite keeps the
    contract's text and cannot reach it there.
    """
    verdict = judge(balance)
    if verdict.tables is None:
        print(f"  {verdict.why}")
        return None
    path = root / "workshop.toml"
    text = path.read_text(encoding="utf-8")
    ci = load_contract(path).get("ci") or {}
    for key, table in verdict.tables.items():
        if ci.get(key) is not None and not holds_key(text, key):
            fail(
                f"[ci] {key} is not a key of the [ci] table in {path.name} (a"
                f" [ci.{key}] table, or a dotted key): spell it `{key} = {{ ... }}`"
                " under [ci] for the balancer to rewrite it"
            )
        text = rewrite(text, key, table)
    path.write_text(text, encoding="utf-8")
    for found in (balance.shards, balance.pull_request):
        if found is not None and found.key in verdict.tables:
            print(
                f"  [ci] {found.key}: {spell(found.held)} becomes"
                f" {spell(verdict.tables[found.key])}"
            )
    print(
        f"  the predicted {verdict.what} wall moves from {verdict.before:.0f} s to"
        f" {verdict.after:.0f} s"
    )
    return verdict.tables


def on_default_branch(root: Path) -> bool:
    """Whether HEAD is on the history of origin's default branch.

    Origin's default branch is fetched as ``HEAD``, so no branch name
    is needed and a checkout a merge moved on since still answers; a
    detached HEAD at a commit of that history answers True.

    Raises:
        Failed: when origin cannot be fetched, in git's words.
    """
    try:
        git.fetch(root, "HEAD")
    except git.GitError as error:
        fail(f"origin could not be fetched: {error}")
    answer = git.call(root, "merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD")
    if answer.code not in (0, 1):
        said = (answer.stderr or answer.stdout).strip()
        fail(f"git merge-base exited {answer.code}: {said}")
    return answer.code == 0


def auto_balance(root: Path) -> bool:
    """Whether ``[ci] auto-balance`` arms auto-merge on balancer pull requests."""
    from livery.workshop._contract import load_contract

    ci = load_contract(root / "workshop.toml").get("ci") or {}
    return bool(ci.get("auto-balance", False))


def _apply_shards(root: Path, balance: Balance) -> None:
    """Apply the builtin shard proposal to *root*."""
    write(root, balance)


def shard_proposal(balance: Balance) -> Proposal | None:
    """Wrap the builtin shard balancer's due change as a `Proposal`, or None."""
    verdict = judge(balance)
    if verdict.tables is None:
        return None
    return Proposal(
        name="shards",
        summary=_subject(balance, verdict.tables),
        apply=lambda target_root: _apply_shards(target_root, balance),
        needs_sync=True,
        auto_merge=True,
        detail=(
            f"the predicted {verdict.what} wall moves from {verdict.before:.0f} s"
            f" to {verdict.after:.0f} s"
        ),
        kind="performance",
    )


def _package_metric_keys(pkg_path: str) -> tuple[str, ...]:
    """Candidate keys under ``job['packages']`` for *pkg_path*."""
    short = pkg_path.removeprefix("packages/")
    return (pkg_path, short) if short != pkg_path else (pkg_path,)


def package_walls(
    packages: Sequence[Any],
    measured: Sequence[Reading],
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, float]]:
    """Median single-shard wall-equivalent test seconds per package and OS."""
    speed_by_os = {r.os: r.speed for r in measured if r.enough and r.speed > 0}
    if not speed_by_os or not packages:
        return {}
    key_to_path: dict[str, str] = {}
    for pkg in packages:
        for mkey in _package_metric_keys(pkg.path):
            key_to_path[mkey] = pkg.path

    seen: dict[tuple[str, str], int] = defaultdict(int)
    samples: dict[tuple[str, str], list[float]] = defaultdict(list)
    for row in rows:
        jobs = row.get("jobs")
        if not isinstance(jobs, Mapping):
            continue
        by_platform: dict[tuple[str, str], list[tuple[int, Mapping[str, Any]]]] = (
            defaultdict(list)
        )
        for name, job in jobs.items():
            if not isinstance(job, Mapping):
                continue
            found = _platform(str(name), job)
            if found is not None and found[0] in speed_by_os:
                by_platform[found[:2]].append((found[2], job))
        for plat_key, shards in by_platform.items():
            if seen[plat_key] >= ROWS_READ:
                continue
            os_name = plat_key[0]
            speed = speed_by_os[os_name]
            folded = [job for _, job in shards if isinstance(job.get("shard"), Mapping)]
            if folded:
                row_job = folded[0]
                raw_shards = [
                    job
                    for _, job in shards
                    if not isinstance(job.get("shard"), Mapping)
                ]
                if not _full_green(row_job) or any(
                    job.get("conclusion") != "success" for job in raw_shards
                ):
                    continue
                seen[plat_key] += 1
                pkg_map = row_job.get("packages")
                if isinstance(pkg_map, Mapping):
                    for raw_name, info in pkg_map.items():
                        target_path = key_to_path.get(str(raw_name))
                        ms = (
                            _number(info.get("tests_ms"))
                            if isinstance(info, Mapping)
                            else None
                        )
                        if target_path is not None and ms is not None and ms >= 0:
                            samples[(target_path, os_name)].append(
                                (ms / 1000.0) / speed
                            )
                continue
            shards.sort(key=itemgetter(0))
            if not all(_full_green(job) for _, job in shards):
                continue
            seen[plat_key] += 1
            summed: dict[str, float] = defaultdict(float)
            for _, job in shards:
                pkg_map = job.get("packages")
                if not isinstance(pkg_map, Mapping):
                    continue
                for raw_name, info in pkg_map.items():
                    target_path = key_to_path.get(str(raw_name))
                    ms = (
                        _number(info.get("tests_ms"))
                        if isinstance(info, Mapping)
                        else None
                    )
                    if target_path is not None and ms is not None and ms >= 0:
                        summed[target_path] += ms
            for target_path, ms in summed.items():
                samples[(target_path, os_name)].append((ms / 1000.0) / speed)

    out: dict[str, dict[str, float]] = {}
    for (pkg_path, os_name), vals in samples.items():
        if vals:
            out.setdefault(pkg_path, {})[os_name] = statistics.median(vals)
    return out


def _affected_closures(packages: Sequence[Any]) -> dict[str, frozenset[str]]:
    """Reverse-dependency closure of affected package paths per changed package."""
    known = {pkg.path for pkg in packages}
    rev_deps: dict[str, set[str]] = {path: set() for path in known}
    for pkg in packages:
        for edge in getattr(pkg, "depends", ()):
            dep_path = getattr(edge, "path", "")
            if dep_path in rev_deps:
                rev_deps[dep_path].add(pkg.path)
    closures: dict[str, frozenset[str]] = {}
    for path in known:
        visited = {path}
        stack = [path]
        while stack:
            cur = stack.pop()
            for nxt in rev_deps.get(cur, ()):
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append(nxt)
        closures[path] = frozenset(visited)
    return closures


def _count_suite_items(root: Path, pkg: Any) -> int:
    """Count selectable test items in *pkg*'s suite."""
    from livery.workshop._queries import TEST_ITEMS, QueryError, answer

    try:
        listers = answer(root, TEST_ITEMS)
    except QueryError:
        listers = {}
    if listers:
        seen: set[str] = set()
        for _step_name, lister in sorted(listers.items()):
            seen.update(lister(pkg))
        if seen:
            return len(seen)
    tests_dir = pkg.directory / "tests"
    if not tests_dir.is_dir():
        return 0
    return sum(
        1
        for path in tests_dir.rglob("*.py")
        if path.is_file()
        and (path.name.startswith("test_") or path.name.endswith("_test.py"))
    )


def _apply_affected_legs(root: Path, enabled: bool) -> None:
    """Rewrite ``[ci] affected-legs`` in *root*'s ``workshop.toml``."""
    path = root / "workshop.toml"
    text = path.read_text(encoding="utf-8")
    ci = load_contract(path).get("ci") or {}
    if ci.get("affected-legs") is not None and not holds_key(text, "affected-legs"):
        fail(
            f"[ci] affected-legs is not a key of the [ci] table in {path.name}"
            " (a [ci.affected-legs] table, or a dotted key): spell it"
            " `affected-legs = ...` under [ci] for the balancer to rewrite it"
        )
    spelled = "true" if enabled else "false"
    updated = rewrite_scalar(
        text,
        "ci",
        "affected-legs",
        spelled,
        comment=COMMENTS["affected-legs"],
    )
    path.write_text(updated, encoding="utf-8")
    print(f"  [ci] affected-legs becomes {spelled}")


def affected_legs_proposal(
    root: Path,
    balance: Balance,
    rows: Sequence[Mapping[str, Any]],
) -> tuple[Proposal | None, bool]:
    """Propose ``[ci] affected-legs`` tuning and return ``(proposal, effective)``."""
    from livery.workshop._packages import discover_packages

    contract_path = root / "workshop.toml"
    if not contract_path.is_file():
        return None, False
    ci = load_contract(contract_path).get("ci") or {}
    current = bool(ci.get("affected-legs", False))
    try:
        packages = discover_packages(root)
    except ValueError:
        return None, current
    suites = [pkg for pkg in packages if (pkg.directory / "tests").is_dir()]
    if not suites:
        return None, current
    measured = readings(rows)
    pulls = pull_request_runners(ci)
    able = [r for r in measured if r.os in pulls and r.enough]
    if not able:
        return None, current

    if len(suites) < 2:
        saved = 0.0
        total_runner_saved = 0.0
        total_overhead = len(able) * SELECTIVE_OVERHEAD
    else:
        walls = package_walls(packages, measured, rows)
        closures = _affected_closures(packages)
        pr_counts = (
            balance.pull_request.proposed
            if balance.pull_request is not None
            else (balance.shards.proposed if balance.shards is not None else {})
        )
        suite_paths = [pkg.path for pkg in suites]
        saved_by_os: list[float] = []
        runner_saved_by_os: list[float] = []
        for reading in able:
            n_shards = max(1, pr_counts.get(reading.os, 1))
            pkg_os_sum = sum(
                walls.get(path, {}).get(reading.os, 0.0) for path in suite_paths
            )
            full_test_wall = (
                pkg_os_sum / n_shards
                if pkg_os_sum > 0
                else (reading.tests / reading.speed) / n_shards
            )
            if pkg_os_sum <= 0:
                aff_median = full_test_wall / len(suites)
            else:
                closure_walls = [
                    min(
                        full_test_wall,
                        sum(
                            walls.get(member, {}).get(reading.os, 0.0)
                            for member in closures.get(path, frozenset({path}))
                        )
                        / n_shards,
                    )
                    for path in suite_paths
                ]
                aff_median = statistics.median(closure_walls)
            os_saved = max(0.0, full_test_wall - aff_median)
            saved_by_os.append(os_saved)
            runner_saved_by_os.append(os_saved * n_shards)
        saved = max(saved_by_os, default=0.0)
        total_runner_saved = sum(runner_saved_by_os)
        total_overhead = len(able) * SELECTIVE_OVERHEAD

    if (
        not current
        and len(suites) >= 2
        and saved > SELECTIVE_OVERHEAD * (1 + HYSTERESIS)
        and total_runner_saved > total_overhead * (1 + HYSTERESIS)
    ):
        wanted = True
    elif current and (
        saved < SELECTIVE_OVERHEAD * (1 - HYSTERESIS)
        or total_runner_saved < total_overhead * (1 - HYSTERESIS)
    ):
        wanted = False
    else:
        return None, current

    word = "true" if wanted else "false"
    summary = f"[ci] affected-legs becomes {word}"
    detail = (
        f"median pull request test wall saves {saved:.0f} s against"
        f" {SELECTIVE_OVERHEAD:.0f} s selective-CI store overhead"
    )
    return (
        Proposal(
            name="affected-legs",
            summary=summary,
            apply=lambda target_root: _apply_affected_legs(target_root, wanted),
            needs_sync=True,
            auto_merge=True,
            detail=detail,
            kind="performance",
        ),
        wanted,
    )


def _rewrite_tests_selection(path: Path, value: str | None) -> None:
    """Set or remove ``[tests] selection`` in *path*, refusing dotted spellings."""
    text = path.read_text(encoding="utf-8")
    tests_tbl = load_contract(path).get("tests") or {}
    if (
        isinstance(tests_tbl, Mapping)
        and tests_tbl.get("selection") is not None
        and not holds_section_key(text, "tests", "selection")
    ):
        fail(
            f"[tests] selection is not a key of the [tests] table in {path.name}"
            " (a dotted key): spell it `selection = ...` under [tests] for the"
            " balancer to rewrite it"
        )
    spelled = f'"{value}"' if value is not None else None
    updated = rewrite_scalar(text, "tests", "selection", spelled)
    path.write_text(updated, encoding="utf-8")


def _apply_selection_plan(
    root: Path,
    *,
    root_value: str | None,
    enable_paths: tuple[str, ...],
    clear_paths: tuple[str, ...],
) -> None:
    """Apply planned root and per-package ``[tests] selection`` contract edits."""
    if root_value is not None:
        _rewrite_tests_selection(root / "workshop.toml", root_value)
        print(f'  root [tests] selection becomes "{root_value}"')
    for pkg_path in enable_paths:
        _rewrite_tests_selection(root / pkg_path / "workshop.toml", "on")
        print(f'  {pkg_path}: [tests] selection becomes "on"')
    for pkg_path in clear_paths:
        _rewrite_tests_selection(root / pkg_path / "workshop.toml", None)
        print(f"  {pkg_path}: [tests] selection override removed")


@dataclass(frozen=True)
class SelectionCalibration:
    """Per-runner calibration for ``[tests] selection = "on"`` cost and benefit.

    Derived from measured ``measures`` and ``metrics`` rows rather than fixed
    cross-platform constants.

    Attributes:
        os: Runner label (``ubuntu-latest``, ``windows-latest``, ...).
        skip_share: Expected fraction of a multi-file suite's test wall skipped
            when per-item selection narrows an affected run.
        base_cost: Per-suite overhead (seconds) of maintaining per-item proof
            and selection rows on this runner.
        item_cost: Marginal per-item overhead (seconds) per extra selectable
            test file on this runner.
        measure_rows: Count of ``measures`` rows contributing to ``skip_share``.
        metric_rows: Count of green ``metrics`` rows contributing to overhead.
    """

    os: str
    skip_share: float
    base_cost: float
    item_cost: float
    measure_rows: int = 0
    metric_rows: int = 0


def _measure_skip_sample(entry: Mapping[str, Any]) -> tuple[str, float] | None:
    """Extract ``(os, skip_share)`` from one ``measures`` row, or None."""
    measure = entry.get("measure")
    if measure is not None and measure != "selected":
        return None
    leg = str(entry.get("leg") or "")
    matched = _LABEL.match(leg)
    if matched is None:
        return None
    items_total = _number(entry.get("items-total")) or 0.0
    if items_total <= 0.0:
        return None
    items_skipped = _number(entry.get("items-skipped")) or 0.0
    items_selected = _number(entry.get("items-selected")) or 0.0
    items_ratio = _number(entry.get("items-ratio"))
    if items_ratio is None:
        items_ratio = items_selected / items_total
    seconds_total = _number(entry.get("seconds-total")) or 0.0
    seconds_skipped = _number(entry.get("seconds-skipped")) or 0.0
    seconds_ratio = _number(entry.get("seconds-ratio"))
    use_seconds = (
        seconds_ratio is not None
        and seconds_total > 0.0
        and (items_skipped == 0.0 or seconds_skipped > 0.0 or items_selected == 0.0)
    )
    selected_ratio = (
        seconds_ratio if use_seconds and seconds_ratio is not None else items_ratio
    )
    skip_share = max(0.0, min(1.0, 1.0 - selected_ratio))
    return matched["os"], skip_share


def _first_shard_item_count(job: Mapping[str, Any], *, total_items: int) -> int:
    """Count of test items run on the first shard of *job*, or *total_items*."""
    shard = job.get("shard")
    if isinstance(shard, Mapping):
        listed = shard.get("shards")
        if isinstance(listed, list | tuple) and listed:
            first = listed[0]
            if isinstance(first, Mapping):
                items = first.get("items")
                if isinstance(items, int) and not isinstance(items, bool) and items > 0:
                    return items
    scope = job.get("scope")
    if (
        isinstance(scope, Mapping)
        and scope.get("scope") == "full"
        and not scope.get("narrowed")
    ):
        return total_items
    return 0


def calibrate_selection(
    measured: Sequence[Reading],
    rows: Sequence[Mapping[str, Any]],
    *,
    measures: Sequence[Mapping[str, Any]] = (),
    suite_count: int = 1,
    total_items: int = 1,
) -> dict[str, SelectionCalibration]:
    """Calibrate per-runner selection thresholds from measured metrics and measures.

    Reads actual skipped-work share from ``measures`` rows (falling back to
    narrowed vs full test-wall ratios in ``metrics``, then a neutral cold-start
    prior) and per-suite / per-item wrapper overhead from untraced ``Check``
    wall on green ``metrics`` rows (falling back to runner-scaled fixed setup
    overhead when untraced ``Check`` wall is zero).
    """
    able_by_os: dict[str, Reading] = {}
    for reading in measured:
        if reading.enough and reading.os not in able_by_os:
            able_by_os[reading.os] = reading
    if not able_by_os:
        return {}

    skip_by_os: dict[str, list[float]] = defaultdict(list)
    all_skips: list[float] = []
    for entry in measures:
        sample = _measure_skip_sample(entry)
        if sample is not None:
            os_name, share = sample
            skip_by_os[os_name].append(share)
            all_skips.append(share)

    base_by_os: dict[str, list[float]] = defaultdict(list)
    item_by_os: dict[str, list[float]] = defaultdict(list)
    full_tests_by_os: dict[str, list[float]] = defaultdict(list)
    narrow_tests_by_os: dict[str, list[float]] = defaultdict(list)
    seen_green: dict[str, int] = defaultdict(int)

    for row in rows:
        jobs = row.get("jobs")
        if not isinstance(jobs, Mapping):
            continue
        by_platform: dict[tuple[str, str], list[tuple[int, Mapping[str, Any]]]] = (
            defaultdict(list)
        )
        for name, job in jobs.items():
            if not isinstance(job, Mapping):
                continue
            found = _platform(str(name), job)
            if found is not None and found[0] in able_by_os:
                by_platform[found[:2]].append((found[2], job))
        for (os_name, _python), shards in by_platform.items():
            folded = [job for _, job in shards if isinstance(job.get("shard"), Mapping)]
            if folded:
                job = folded[0]
            else:
                shards.sort(key=itemgetter(0))
                job = shards[0][1]
            if job.get("conclusion") != "success":
                continue
            scope = job.get("scope")
            if not isinstance(scope, Mapping):
                continue
            scope_kind = str(scope.get("scope", "") or "")
            narrowed = bool(scope.get("narrowed"))
            job_tests = tests_ms(job.get("packages"))
            if job_tests > 0.0:
                if scope_kind == "full" and not narrowed:
                    if len(full_tests_by_os[os_name]) < ROWS_READ:
                        full_tests_by_os[os_name].append(job_tests)
                elif (scope_kind == "affected" or narrowed) and len(
                    narrow_tests_by_os[os_name]
                ) < ROWS_READ:
                    narrow_tests_by_os[os_name].append(job_tests)
            if seen_green[os_name] >= ROWS_READ:
                continue
            untraced_ms = _untraced_check_ms(job)
            if untraced_ms <= 0.0:
                continue
            seen_green[os_name] += 1
            untraced_s = untraced_ms / 1000.0
            pkgs = job.get("packages")
            pkg_count = (
                len(pkgs)
                if isinstance(pkgs, Mapping) and len(pkgs) > 0
                else max(1, suite_count)
            )
            base_by_os[os_name].append(untraced_s / pkg_count)
            first_items = _first_shard_item_count(job, total_items=total_items)
            if first_items > 0:
                item_by_os[os_name].append(untraced_s / first_items)

    out: dict[str, SelectionCalibration] = {}
    safe_suites = max(1, suite_count)
    safe_items = max(1, total_items)
    for os_name, reading in able_by_os.items():
        os_skips = skip_by_os.get(os_name, [])
        if len(os_skips) >= ROWS_NEEDED:
            skip_share = statistics.median(os_skips)
            measure_count = len(os_skips)
        elif len(all_skips) >= ROWS_NEEDED:
            skip_share = statistics.median(all_skips)
            measure_count = len(all_skips)
        elif (
            len(narrow_tests_by_os[os_name]) >= ROWS_NEEDED
            and len(full_tests_by_os[os_name]) >= ROWS_NEEDED
            and statistics.median(full_tests_by_os[os_name]) > 0.0
        ):
            ratio = statistics.median(narrow_tests_by_os[os_name]) / statistics.median(
                full_tests_by_os[os_name]
            )
            skip_share = max(0.0, min(1.0, 1.0 - ratio))
            measure_count = 0
        else:
            skip_share = _COLD_START_SKIP_SHARE
            measure_count = 0

        os_base = base_by_os.get(os_name, [])
        if len(os_base) >= ROWS_NEEDED:
            base_cost = statistics.median(os_base)
        else:
            base_cost = reading.fixed / max(4, safe_suites)

        os_item = item_by_os.get(os_name, [])
        if len(os_item) >= ROWS_NEEDED:
            item_cost = statistics.median(os_item)
        else:
            item_cost = (reading.fixed / max(20, safe_items)) / max(1.0, reading.speed)

        out[os_name] = SelectionCalibration(
            os=os_name,
            skip_share=round(skip_share, 4),
            base_cost=round(base_cost, 3),
            item_cost=round(item_cost, 3),
            measure_rows=measure_count,
            metric_rows=len(os_base),
        )
    return out


def selection_proposal(
    root: Path,
    rows: Sequence[Mapping[str, Any]],
    *,
    affected_enabled: bool,
    measures: Sequence[Mapping[str, Any]] = (),
) -> Proposal | None:
    """Propose ``[tests] selection`` overrides when wall and runner time improve."""
    from livery.workshop._contract import (
        _root_tables,  # pyright: ignore[reportPrivateUsage]
    )
    from livery.workshop._packages import (
        _validate_test_selection,  # pyright: ignore[reportPrivateUsage]
        discover_packages,
        holds_runtime_language,
    )

    contract_path = root / "workshop.toml"
    if not contract_path.is_file():
        return None
    try:
        packages = discover_packages(root)
    except ValueError:
        return None
    suites = [pkg for pkg in packages if (pkg.directory / "tests").is_dir()]
    if not suites:
        return None
    ci = load_contract(contract_path).get("ci") or {}
    runners = [str(r) for r in ci.get("runners") or ["ubuntu-latest"]]
    measured = readings(rows)
    able = [r for r in measured if r.os in runners and r.enough]
    if not able:
        return None

    item_counts = {pkg.path: _count_suite_items(root, pkg) for pkg in suites}
    calibrations = calibrate_selection(
        able,
        rows,
        measures=measures,
        suite_count=len(suites),
        total_items=max(1, sum(item_counts.values())),
    )
    walls = package_walls(packages, measured, rows)
    qualifying: set[str] = set()
    for pkg in suites:
        if not affected_enabled or not holds_runtime_language(pkg):
            continue
        k = item_counts[pkg.path]
        if k < MIN_SELECTION_ITEMS:
            continue
        pkg_walls = walls.get(pkg.path, {})
        per_runner: list[tuple[float, float]] = []
        for reading in able:
            cal = calibrations.get(reading.os)
            w = pkg_walls.get(reading.os, 0.0)
            if cal is None or w <= 0.0:
                continue
            benefit_r = cal.skip_share * ((k - 1) / k) * w
            cost_r = cal.base_cost + cal.item_cost * (k - 1)
            per_runner.append((benefit_r, cost_r))
        if not per_runner:
            continue
        total_benefit = sum(b for b, _ in per_runner)
        total_cost = sum(c for _, c in per_runner)
        if pkg.test_selection == "on":
            factor = 1.0 - HYSTERESIS
            if total_benefit >= total_cost * factor and any(
                b >= c * factor for b, c in per_runner
            ):
                qualifying.add(pkg.path)
        else:
            factor = 1.0 + HYSTERESIS
            if total_benefit > total_cost * factor and any(
                b > c * factor for b, c in per_runner
            ):
                qualifying.add(pkg.path)

    raw_root_tests = _root_tables(contract_path).get("tests") or {}
    raw_root_sel = (
        raw_root_tests.get("selection") if isinstance(raw_root_tests, Mapping) else None
    )
    root_edit: str | None = None
    if raw_root_sel == "on" and (not affected_enabled or len(qualifying) < len(suites)):
        root_edit = "off"
    new_root_default = (
        root_edit
        if root_edit is not None
        else _validate_test_selection(".", raw_root_sel)
    )

    enable_list: list[str] = []
    clear_list: list[str] = []
    for pkg in suites:
        pkg_contract = load_contract(pkg.directory / "workshop.toml")
        pkg_tests = pkg_contract.get("tests") or {}
        pkg_raw_sel = (
            pkg_tests.get("selection") if isinstance(pkg_tests, Mapping) else None
        )
        if pkg.path in qualifying:
            if new_root_default != "on" and pkg_raw_sel != "on":
                enable_list.append(pkg.path)
        elif pkg_raw_sel == "on":
            clear_list.append(pkg.path)

    if root_edit is None and not enable_list and not clear_list:
        return None

    enable_paths = tuple(enable_list)
    clear_paths = tuple(clear_list)
    on_count = len(qualifying)
    summary = (
        f"[tests] selection enabled on {on_count} of {len(suites)} suite(s)"
        if on_count
        else "[tests] selection disabled across all suites"
    )
    detail = f"{len(enable_paths)} enabled, {len(clear_paths)} cleared" + (
        f', root [tests] selection="{root_edit}"' if root_edit else ""
    )
    return Proposal(
        name="test-selection",
        summary=summary,
        apply=lambda target_root: _apply_selection_plan(
            target_root,
            root_value=root_edit,
            enable_paths=enable_paths,
            clear_paths=clear_paths,
        ),
        needs_sync=True,
        auto_merge=True,
        detail=detail,
        kind="performance",
    )


def collect_proposals(
    root: Path,
    balance: Balance,
    rows: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[Proposal, ...]:
    """Collect builtin performance proposals and ``ci.balance.proposals`` contributions.

    Enforces Contract 7: policy proposals must keep ``auto_merge = False``.
    """
    proposals: list[Proposal] = []
    builtin = shard_proposal(balance)
    if builtin is not None:
        proposals.append(builtin)
    effective_rows = balance.rows if rows is None else rows
    if (root / "workshop.toml").is_file():
        aff_prop, aff_enabled = affected_legs_proposal(root, balance, effective_rows)
        if aff_prop is not None:
            proposals.append(aff_prop)
        sel_prop = selection_proposal(
            root,
            effective_rows,
            affected_enabled=aff_enabled,
            measures=balance.measures,
        )
        if sel_prop is not None:
            proposals.append(sel_prop)
        from livery.workshop._queries import BALANCE_PROPOSALS, answer

        for proposer in answer(root, BALANCE_PROPOSALS):
            for item in proposer(root, effective_rows):
                if item.kind == "policy" and item.auto_merge:
                    fail(
                        f"policy proposal {item.name!r} set auto_merge=True:"
                        " policy tuning never silently auto-merges"
                    )
                proposals.append(item)
    return tuple(proposals)


def allows_auto_merge(proposals: Sequence[Proposal]) -> bool:
    """Whether every proposal permits auto-merge under ``[ci] auto-balance``."""
    return bool(proposals) and all(
        proposal.auto_merge and proposal.kind != "policy" for proposal in proposals
    )


def proposal_lines(proposals: Sequence[Proposal]) -> list[str]:
    """Summary lines for non-builtin proposals (the shard table already printed)."""
    lines: list[str] = []
    for item in proposals:
        if item.name == "shards":
            continue
        tag = " [unarmed]" if not item.auto_merge or item.kind == "policy" else ""
        detail = f" — {item.detail}" if item.detail else ""
        lines.append(f"  proposal ({item.name}): {item.summary}{tag}{detail}")
    return lines


def _commit_words(proposals: Sequence[Proposal]) -> tuple[str, str]:
    """The commit subject and body for one or more proposals."""
    if len(proposals) == 1:
        return proposals[0].summary, proposals[0].detail
    subject = "; ".join(p.summary for p in proposals)
    body = "\n".join(
        f"- {p.name}: {p.summary}" + (f" ({p.detail})" if p.detail else "")
        for p in proposals
    )
    return subject, body


def submit(root: Path, *, cap: int = 0, on: date | None = None) -> None:
    """Land due balance proposals on the day's branch and open a pull request.

    Armed when ``[ci] auto-balance = true`` in the root contract AND every
    due proposal allows auto-merge (``auto_merge = True`` and not a policy
    proposal); unarmed otherwise. Policy tuning proposals (``auto_merge = False``)
    never silently auto-merge even when ``[ci] auto-balance = true``.

    The act, each step printed: off origin's default branch nothing is
    read or written, the line names the branch, and the verb exits
    green, so a scheduled run dispatched on another branch skips it. On it,
    the record is read and proposals are collected (the builtin shard
    balancer plus ``ci.balance.proposals`` contributors); nothing due
    means no branch and no pull request. Otherwise origin is asked for
    the day's branch, ``chore/balance-<date>``, before anything in the
    checkout changes. Then, from a clean tree, the change is delivered
    through the workspace's ``change.send`` seam
    ([livery.workshop.send_change][]), applying every due proposal and
    running ``sync_checkout`` if any proposal sets ``needs_sync``, and
    the checkout returns to where it was. *on* is the day, today when None; *cap* is
    ``--max``.

    Raises:
        Failed: naming what stopped it, with nothing written when it
            stops before the write.
    """
    from livery.git import remote_snapshot

    if not on_default_branch(root):
        where = git.current_branch(root) or "(detached)"
        print(
            f"  not on origin's default branch (on {where}): nothing is written or"
            " submitted; the balancer submits from the default branch alone"
        )
        return
    with remote_snapshot(
        state_store(root), fetch=("metrics", "measures", "durations/")
    ):
        balance = read(root, cap=cap)
    for line in balance.lines:
        print(line)
    proposals = collect_proposals(root, balance)
    for line in proposal_lines(proposals):
        print(line)
    verdict = judge(balance)
    if not proposals:
        print(f"  {verdict.why}")
        print("  no branch, no pull request")
        return
    day = on or date.today()
    branch = f"chore/balance-{day:%Y%m%d}"
    if _origin_holds(root, branch):
        if verdict.tables is not None:
            held = _held(root, branch, verdict.tables)
            if held == verdict.tables:
                print(
                    f"  the day's balance is already submitted: {branch} on origin"
                    " holds these counts; nothing is written"
                )
                return
            if held != verdict.tables:
                fail(
                    f"{branch} on origin holds other counts ({_spell_tables(held)})"
                    f" than this reading proposes ({_spell_tables(verdict.tables)}):"
                    " merge or close its pull request, then run the balancer again;"
                    " nothing is written"
                )
        else:
            print(
                f"  the day's balance is already submitted: {branch} on origin already"
                " exists; nothing is written"
            )
            return
    if not git.is_clean(root):
        fail(
            "the working tree has uncommitted changes: commit or stash them, then"
            " run the balancer again; nothing is written"
        )
    from livery.workshop._queries import ChangeRequest, send_change
    from livery.workshop._sync import sync_checkout

    subject, body = _commit_words(proposals)
    wants_auto = auto_balance(root)
    can_auto = allows_auto_merge(proposals)
    arm = wants_auto and can_auto
    if arm:
        reason = "[ci] auto-balance"
    elif wants_auto and not can_auto:
        blocked = ", ".join(
            p.name for p in proposals if not p.auto_merge or p.kind == "policy"
        )
        reason = f"policy proposal ({blocked}), which never auto-merges"
    else:
        reason = "the balancer, which never arms"

    def _apply_proposals(target_root: Path) -> None:
        for item in proposals:
            item.apply(target_root)
        if any(item.needs_sync for item in proposals):
            sync_checkout(target_root)

    result = send_change(
        root,
        ChangeRequest(
            branch=branch,
            type="chore",
            subject=subject,
            scope="ci",
            body=body,
            apply=_apply_proposals,
            armed=arm,
            armed_reason=reason,
            local_check=True,
        ),
    )
    if result.kind == "pull-request":
        if result.armed:
            print(f"  submitted armed: PR #{result.pr_number} merges when green")
        else:
            print(f"  submitted unarmed: PR #{result.pr_number} waits for a person")
    else:
        print(f"  sent ({result.kind}): {result.reference}")


def _subject(balance: Balance, tables: Mapping[str, Mapping[str, int]]) -> str:
    """The commit subject's words: the counts, and a pull request's that differ."""
    shards = tables["shards"]
    words = f"the check legs run as {_spoken(shards)}"
    pulls = balance.pull_request
    if pulls is not None:
        same = {r: n for r, n in shards.items() if r in pulls.runners}
        if tables["pull-request-shards"] != same:
            words += f", pull requests as {_spoken(tables['pull-request-shards'])}"
    return words


def _spoken(table: Mapping[str, int]) -> str:
    return ", ".join(f"{runner} {n}" for runner, n in table.items()) or "one shard each"


def _spell_tables(tables: Mapping[str, Mapping[str, int]]) -> str:
    return "; ".join(f"[ci] {key} {spell(table)}" for key, table in tables.items())


def _origin_holds(root: Path, branch: str) -> bool:
    """Whether origin holds *branch*, asked of origin itself; a refusal names it."""
    try:
        return bool(git.ls_remote(root, f"refs/heads/{branch}"))
    except git.GitError as error:
        fail(f"could not ask origin for {branch}: {error}\n  nothing is written")


def _held(
    root: Path, branch: str, tables: Mapping[str, Mapping[str, int]]
) -> dict[str, dict[str, int]]:
    """The counts origin's *branch* holds for the keys of *tables*, as written."""
    git.fetch(root, f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
    text = git.file_at(root, f"refs/remotes/origin/{branch}", "workshop.toml")
    loaded: dict[str, Any] = tomllib.loads(text) if text else {}
    ci = _table_or_empty(loaded.get("ci"))
    return {key: _table_of(ci.get(key)) for key in tables}


def _table_or_empty(value: Any) -> dict[str, Any]:
    """*value* when it is a table, else an empty one."""
    if isinstance(value, dict):
        table: dict[str, Any] = value
        return table
    return {}


def _table_of(value: Any) -> dict[str, int]:
    """The counts above one in *value*, a table of runner to count; none otherwise."""
    return {
        runner: n
        for runner, n in _table_or_empty(value).items()
        if isinstance(n, int) and not isinstance(n, bool) and n > 1
    }
