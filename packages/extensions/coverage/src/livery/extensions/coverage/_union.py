"""The gate job's half of coverage: every leg's parts and the records', as one union.

The gate job's judge, ``coverage.union``, reads what each check leg
left on its per-run ref, carries every unit a leg did not measure from
the records, merges every unit's parts by the line format's rules, and
writes the merged files to the workspace's union file, which the floors
then judge (`combine_union`). It writes the run's units back onto the
branch's record or main's.
"""

from __future__ import annotations

import gc
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from livery import git
from livery.extensions.coverage._leg import (
    MEASURED,
    _of_unit,
    expand_units,
    leg_units_of,
    suites_that_ran,
    units_of,
)
from livery.extensions.coverage._record import (
    _host_parts_op,
)
from livery.extensions.coverage._record import (
    put_record as _DEFAULT_PUT_RECORD,
)
from livery.extensions.coverage._record import (
    recorded as _DEFAULT_RECORDED,
)
from livery.extensions.coverage._store import state_store
from livery.footman import fail
from livery.workshop_sdk import (
    QUEUE_BATCHES_SERIES,
    allowed_runners,
    batch_member,
    batch_record_bases,
    check_legs,
    ci_run,
    default_runners,
    discover_packages,
    head_tree_id,
    is_degradable_run,
    is_main_push,
    is_platform_neutral,
    is_queue_branch,
    main_check_policy,
    optional_check_legs,
    planned_skipped_runners,
    read_contract,
    read_narrowed_plan,
    read_verified_plan,
    runner_of_leg,
    skipped_runners,
    verified_branch,
)

if TYPE_CHECKING:
    from livery.extensions.coverage._format import Part
    from livery.extensions.coverage._leg import CoverageUnit
    from livery.extensions.coverage._record import Leg, Record, Rollup, Unit
    from livery.workshop_sdk import (
        Package,
        RunContext,
    )


@dataclass(frozen=True)
class _RanScope:
    """Scope marker passed to `suites_that_ran` during union verification."""

    scope: str
    packages: tuple[str, ...]
    leg: str = ""


#: The scope of a leg a pull request did not run: every suite carried.
ABSENT = "absent"


def _read_plan_shards(root: Path, run_id: str) -> tuple[dict[str, int], str]:
    resp = _host_parts_op(root, f"plan-shards:{run_id}")
    if not isinstance(resp, Mapping):
        return {}, "unavailable"
    raw = resp.get("shards")
    shards = (
        {str(k): int(v) for k, v in raw.items()} if isinstance(raw, Mapping) else {}
    )
    return shards, str(resp.get("error") or "")


def _runner_info(root: Path) -> tuple[tuple[str, ...], dict[str, tuple[str, ...]]]:
    resp = _host_parts_op(root, "runner-info")
    if not isinstance(resp, Mapping):
        return (), {}
    raw_opt = resp.get("targeted_optional")
    targeted = tuple(str(x) for x in raw_opt) if isinstance(raw_opt, list) else ()
    raw_pr = resp.get("package_runners")
    pkg_runners = (
        {
            str(k): tuple(str(x) for x in v)
            for k, v in raw_pr.items()
            if isinstance(v, list)
        }
        if isinstance(raw_pr, Mapping)
        else {}
    )
    return targeted, pkg_runners


def _platform_neutral_planned_legs(root: Path, run: RunContext) -> set[str] | None:
    """Return planned leg labels when ``plan.json`` narrowed to platform-neutral."""
    if not run.run_id:
        return None
    narrowed, narrowed_why = read_narrowed_plan(root, run.run_id)
    if (
        narrowed_why
        or narrowed is None
        or narrowed.tier != "platform-neutral"
        or narrowed.tree != head_tree_id(root)
    ):
        return None
    planned, plan_why = _read_plan_shards(root, run.run_id)
    if plan_why or not planned:
        return None
    return set(planned)


def expected_legs(root: Path, run: RunContext) -> tuple[list[str], list[str]]:
    """The check legs the gate produces, and the ones *run*'s event runs.

    Every event starts from ``check_legs(root)`` plus any targeted optional
    runner legs. When ``plan-meta/plan.json`` recorded the legs planned for
    this run (via ``plan_run``), *due* is restricted to those planned legs
    so any leg omitted by per-package ``[ci] runners``, ``platform-neutral``,
    or already-proved checks is carried from the records. Without a plan
    record on a non-audit, non-dispatch run, workspaces whose packages are
    all ``platform-neutral`` expect only the primary runner's leg. On
    degradable runs, bypassed runners (``LIVERY_SKIP_RUNNERS`` or recorded
    in ``plan-meta/plan.json``) are excluded from *due* while remaining in
    *every* so coverage carries their suites from the records. Both empty
    without a root contract, as a test workspace may be.
    """
    if not (root / "workshop.toml").is_file():
        return [], []
    base_every = check_legs(root)
    opt_legs = optional_check_legs(root)
    packages = discover_packages(root)
    if opt_legs:
        targeted_opt, _ = _runner_info(root)
        targeted = set(targeted_opt)
        opt_legs = [leg for leg in opt_legs if runner_of_leg(leg) in targeted]
    every = [*base_every, *opt_legs]
    due = list(base_every)
    planned_map: dict[str, int] | None = None
    if run.run_id:
        narrowed, n_why = read_narrowed_plan(root, run.run_id)
        narrowed_stale = (
            not n_why
            and narrowed is not None
            and bool(narrowed.tree)
            and narrowed.tree != head_tree_id(root)
        )
        if not narrowed_stale:
            raw_planned, plan_why = _read_plan_shards(root, run.run_id)
            if not plan_why and raw_planned:
                planned_map = raw_planned
    if planned_map is not None:
        due = [leg for leg in every if leg in planned_map]
    elif (
        run.event != "workflow_dispatch"
        and packages
        and all(is_platform_neutral(pkg) for pkg in packages)
    ):
        known = allowed_runners(root)
        primary = known[0] if known else ""
        if primary:
            prim_due = [
                leg for leg in base_every if runner_of_leg(leg, known) == primary
            ]
            if prim_due:
                due = prim_due
    if is_degradable_run(run.event, run.ref):
        degraded_names: set[str] = set()
        if run.run_id:
            planned_degraded, _plan_why = planned_skipped_runners(
                root, run.run_id, expected_tree=head_tree_id(root)
            )
            degraded_names.update(planned_degraded)
        degraded_names.update(skipped_runners(root))
        if degraded_names:
            known = allowed_runners(root)
            kept = [
                leg for leg in due if runner_of_leg(leg, known) not in degraded_names
            ]
            if kept:
                due = kept
    return every, due


def _pkg_row_names_in(
    all_names: frozenset[str],
    pkg_path: str,
    pkg_units: Sequence[CoverageUnit],
) -> set[str]:
    """Row filenames in *all_names* belonging to *pkg_path* (suite or item rows)."""
    from livery.extensions.coverage._record import row_name
    from livery.workshop_sdk import (
        WORKSPACE_TESTS,
    )

    direct = {row_name(pkg_path)} | {row_name(cu.path) for cu in pkg_units}
    item_prefix = git.slug(
        f"{WORKSPACE_TESTS}/" if pkg_path == WORKSPACE_TESTS else f"{pkg_path}/tests/"
    )
    return {
        name for name in all_names if name in direct or name.startswith(item_prefix)
    }


def _rollup_for_package(
    pkg_path: str,
    pkg_units: Sequence[CoverageUnit],
    *,
    leg: Leg,
    bases: tuple[str, ...],
    target: str,
    keys: Mapping[str, str],
    read_rec: Callable[[str], Record],
) -> tuple[str, Rollup] | None:
    """Return ``(base, rollup)`` when *pkg_path* can reuse a stored rollup on *leg*.

    Returns ``None`` whenever any unit of *pkg_path* ran fresh on *leg*, when
    no matching rollup exists, when *target* is ``main`` and must copy full
    unit rows from another branch, or when a higher-priority base holds
    unrolled rows for *pkg_path*.
    """
    from livery.extensions.coverage._record import (
        MAIN,
        _facts_named_by,
        rollup_name,
        row_name,
    )

    if any(cu.path in leg.units for cu in pkg_units):
        return None

    def _target_holds_pkg(base: str) -> bool:
        if not target or base == target:
            return False
        if target == MAIN:
            return True
        own = read_rec(target)
        return rollup_name(pkg_path) in own.held_rollups or bool(
            _pkg_row_names_in(own.all_row_names(), pkg_path, pkg_units)
        )

    if leg.scope != ABSENT:
        expected: dict[str, str] = {}
        for cu in pkg_units:
            key = leg.item_keys.get(cu.path, "") if cu.item else keys[cu.path]
            if not key:
                return None
            expected[cu.path] = key
        # Prefer target's own rollup when target is in bases (e.g. main push)
        # so unchanged packages on main never copy from a branch record.
        order = (
            (target, *(b for b in bases if b != target))
            if target and target in bases
            else bases
        )
        for base in order:
            rec = read_rec(base)
            rollup = rec.rollups.get(pkg_path)
            if rollup is None or rollup.units != expected:
                continue
            if _target_holds_pkg(base):
                return None
            present_facts = set(rec.facts) | {
                _facts_named_by(f) for f in rec.held_facts
            }
            if all(fname in present_facts for fname in rollup.named):
                return base, rollup
        return None

    expected_paths = {cu.path for cu in pkg_units}
    owner = pkg_units[0].owner
    has_items = any(cu.item for cu in pkg_units)
    for base in bases:
        rec = read_rec(base)
        all_names = rec.all_row_names()
        pkg_present = _pkg_row_names_in(all_names, pkg_path, pkg_units)
        rollup = rec.rollups.get(pkg_path)
        if rollup is None:
            if pkg_present:
                return None
            continue
        rollup_names = {row_name(p) for p in rollup.units}
        all_live = bool(rollup.units) and set(rollup.units) <= expected_paths
        is_suite_counterpart = set(rollup.units) == {pkg_path}
        is_item_counterpart = (
            not has_items
            and bool(rollup.units)
            and all(_of_unit(owner, p) for p in rollup.units)
        )
        if rollup_names != pkg_present or not (
            all_live or is_suite_counterpart or is_item_counterpart
        ):
            return None
        if _target_holds_pkg(base):
            return None
        present_facts = set(rec.facts) | {_facts_named_by(f) for f in rec.held_facts}
        if all(fname in present_facts for fname in rollup.named):
            return base, rollup
        return None
    return None


def combine_union(root: Path, packages: tuple[Package, ...]) -> tuple[Package, ...]:
    """Union the run's legs' parts with the records; the packages it judges.

    Each check leg's per-run ref carries the scope its gate ran and
    the units it measured, each unit's parts in the line format. A full
    leg measured every suite, a narrowed or measured leg the suites its
    marker names; a leg whose gate skipped (a tree already proved, or
    nothing affected) measured nothing. Every unit a leg did not
    measure is carried from a record on that leg, the branch's own
    before main's, at the unit's current closure identity, so the union
    is the same global union a full run produces and every package is
    judged. A unit no record can supply
    refuses by name: a leg skips a suite only when a record holds it,
    so a miss here is a leg that narrowed without the records, or a
    record moved on since, never a smaller union. A suite a branch's leg
    left out because the change does not reach it is the exception: the
    record's last measurement stands in when none exists at its closure.
    Every unit's parts
    merge by the line format's rules: one file's readings merge at the
    content the checkout holds and by one measurer, a reading at an
    earlier content the checkout's object store holds is carried
    across the change line by line, and every reading left out is
    named. The merged files go to the union file, which the floors
    read; no union file outlives a run that did not write one.

    The union is written back per leg: a pull request's run onto its
    branch's record, main's run onto main's. The leg's fresh units
    replace their rows, the rows carried from the other record are
    copied in, the target's own carried rows stand, and the rows of
    units that no longer exist go. On main's run the branch is the one
    the verified record names for the tree, so the merge copies the
    branch's record into main's. Each row written numbers the tests
    that reached its lines as the row it replaces does, and a unit the
    target lacks as the other record's row of it, so a branch's rows
    number them as main's do; each appends every test the run's rows
    of its unit name on any leg, so every leg's row numbers a test
    alike. A record that cannot be written prints why: the next run
    reruns what it cannot reuse, the safe direction.

    A leg the contract names and a pull request did not run, one
    omitted by planned runner scoping, is carried whole from the
    records, so the narrowed run judges the same global union and a
    line only another platform reaches stays covered by main's
    measurement of it. A file the change touched keeps that leg's
    reading at every line the change left in place, carried across the
    diff; its reading on a line the change touched is dropped by name,
    so a changed line only that platform reaches is red until a run of
    every leg measures it.

    A leg the run runs and that left no ref is red by name, never
    carried: it died before its write, or its write was refused, and
    the union of the legs that did write would judge the floors
    without the lines only its platform reaches.

    Refuses by name when no leg left its parts, when a leg the run
    runs left no ref, when a leg's ref carries no readable file, when
    a leg names no scope the union reads, when a leg that ran a suite
    left its parts out, when a unit is neither the run's nor any
    record's, and when a part is off the line format, naming where it
    came from and the key.

    The store's remote is listed once: every read of the union answers
    from that listing, and every write compares against it.

    Returns:
        The judged packages, in *packages* order; empty when the
        workspace has no unit to union, and then no union file is
        written.
    """
    from livery.extensions.coverage._parts import UNION

    # The floors read the union file this run writes, and no other.
    (root / UNION).unlink(missing_ok=True)
    run = ci_run()
    if run is None:
        fail(
            "the union reads the run's per-run refs, and outside CI there is no"
            " run: the legs' parts are unioned and judged inside CI alone"
        )
    with (
        _collector_paused(),
        git.remote_snapshot(state_store(root), fetch=_read_prefixes(run)),
    ):
        return _combine_union(root, packages, run)


@contextmanager
def _collector_paused() -> Generator[None]:
    """Keep the garbage collector from running; it runs again afterwards if it did.

    The union holds tens of millions of small objects until it is written, and
    almost none of them form a cycle. Each pass of the collector walks them and
    frees nothing, which is a third of the union's time.
    """
    was_on = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_on:
            gc.enable()


def _read_prefixes(run: RunContext) -> tuple[str, ...]:
    """The refs the union of *run* reads, by prefix, for one fetch.

    The legs' per-run refs and the records of the head branch and of
    main. Main's run also reads the record of the branch the verified
    row names, known only once that row is read: its first read brings
    that record, every leg of it, in one more fetch.
    """
    from livery.extensions.coverage._record import record_prefixes

    legs = f"run/{run.run_id}/"
    if run.is_fork_pr:
        return (legs, *record_prefixes(""))
    if run.event == "push" and is_queue_branch(run.ref):
        branch = run.ref.removeprefix("refs/heads/")
        return (legs, QUEUE_BATCHES_SERIES, *record_prefixes(branch))
    return (legs, *record_prefixes(run.head_ref))


def _combine_union(
    root: Path, packages: tuple[Package, ...], run: RunContext
) -> tuple[Package, ...]:
    """Make the union `combine_union` describes, inside its listing."""
    from livery.extensions.coverage import _record as coverage_record
    from livery.extensions.coverage._record import (
        RUN_FILE,
        Leg,
        build_rollup,
        put_record,
        rollup_name,
        row_name,
        run_contexts,
        run_legs,
        unit_keys,
    )

    legs, why = run_legs(root, run)
    if why:
        fail(f"the run's per-run refs could not be read ({why}); nothing to union")
    if not legs:
        if run.run_id:
            verified, verified_why = read_verified_plan(root, run.run_id)
            if not verified_why and verified is not None:
                current_tree = head_tree_id(root)
                if current_tree and verified.tree == current_tree:
                    if verified.kind == "batch-member":
                        note = (
                            "; superseded on origin/main" if verified.superseded else ""
                        )
                        print(
                            f"  coverage: tree {verified.tree[:12]} is a"
                            f" batch-member (run {verified.run},"
                            f" {verified.branch}); check skipped, coverage"
                            f" unchanged{note}"
                        )
                    else:
                        print(
                            f"  coverage: tree {verified.tree[:12]} proved on run"
                            f" {verified.run} ({verified.branch}); check skipped,"
                            " coverage parts promoted to main"
                        )
                    return ()
            narrowed, narrowed_why = read_narrowed_plan(root, run.run_id)
            if (
                not narrowed_why
                and narrowed is not None
                and (narrowed.skip_check or not narrowed.tests)
            ):
                current_tree = head_tree_id(root)
                if current_tree and narrowed.tree == current_tree:
                    print(
                        f"  coverage: {narrowed.tier} PR (tree"
                        f" {narrowed.tree[:12]}); check skipped, coverage"
                        " unchanged"
                    )
                    return ()
        if is_main_push(run):
            member = batch_member(root, run)
            if member is not None:
                note = "; superseded on origin/main" if member.superseded else ""
                print(
                    f"  coverage: tree {member.tree[:12]} is a batch-member"
                    f" of {member.batch_tree[:12]}; check skipped, coverage"
                    f" unchanged{note}"
                )
                return ()
            if main_check_policy(root) == "never":
                print("  coverage: main-check=never; check skipped on main")
                return ()
        fail(
            f"no check leg left its parts on run {run.run_id}'s refs: every leg"
            f" puts its scope and its parts there ({RUN_FILE}) at its end, and"
            " a missing put is a red leg, never a smaller union"
        )
    every, due = expected_legs(root, run)
    present = {leg.label for leg in legs}

    opt_set = (
        set(optional_check_legs(root)) if (root / "workshop.toml").is_file() else set()
    )
    degraded_names: set[str] = set()

    if is_degradable_run(run.event, run.ref):
        if run.run_id:
            planned_degraded, _plan_why = planned_skipped_runners(
                root, run.run_id, expected_tree=head_tree_id(root)
            )
            degraded_names.update(planned_degraded)
        degraded_names.update(skipped_runners(root))
    known_runners = allowed_runners(root) if (root / "workshop.toml").is_file() else ()
    degraded_absent_legs: set[str] = set()
    for label in every:
        if label in present or label in due:
            continue
        is_degraded = (
            bool(degraded_names)
            and runner_of_leg(label, known_runners) in degraded_names
        )
        if is_degraded:
            degraded_absent_legs.add(label)
        cause = (
            "degraded mode / LIVERY_SKIP_RUNNERS"
            if is_degraded
            else (
                "[ci] optional-runners"
                if label in opt_set
                else "planned runner scoping"
            )
        )
        where = "on main" if is_main_push(run) else "on this pull request"
        print(
            f"  coverage: leg {label} did not run {where}"
            f" ({cause}); every suite carried from the records"
        )
        legs.append(Leg(label, label, ABSENT, (), {}))
    units = expand_units(root, units_of(root, packages))
    pkg_units = [cu.owner for cu in units if not cu.item]
    keys = unit_keys(root, packages, pkg_units) if pkg_units else {}
    ordered_legs = sorted(legs, key=lambda item: item.key)
    leg_units_by_key = {
        leg.key: list(
            expand_units(
                root, leg_units_of(root, packages, leg=leg.label), leg=leg.label
            )
        )
        if leg.label and not leg.why
        else []
        for leg in ordered_legs
    }
    any_pending = any(
        leg.scope in ("verified", "nothing", ABSENT)
        or any(unit.path not in leg.units for unit in leg_units_by_key[leg.key])
        for leg in ordered_legs
        if leg.label and not leg.why
    )
    skip_pr_store = (
        run.event == "pull_request"
        and not run.is_fork_pr
        and not any_pending
        and len(due) == len(every)
        and not _workspace_uses_selective_parts(root, packages)
    )
    use_rollups = coverage_record.recorded is _DEFAULT_RECORDED
    unpatched_put = coverage_record.put_record is _DEFAULT_PUT_RECORD
    if skip_pr_store:
        bases: tuple[str, ...] = ()
        target = ""
        preloaded: dict[tuple[str, str], Record] = {}
    else:
        bases, target = _record_bases(root, run)
        preloaded = (
            {}
            if (not any_pending and not target)
            else _preload_records(
                root,
                ordered_legs,
                bases,
                target,
                load_facts=any_pending,
                rollups_only=use_rollups,
            )
        )
    # Every unit and reused per-package rollup the union merges, with sources.
    merged: list[tuple[Unit, str]] = []
    merged_rollups: list[tuple[Rollup, str]] = []
    rollup_fact_requests: dict[tuple[str, str], tuple[Record, set[str]]] = {}
    degraded_sources: set[str] = set()
    rollup_decode_cache: dict[Any, Any] = {}
    rollup_stored_cache: dict[tuple[Any, ...], tuple[str, dict[str, Any]]] = {}
    # The legs and the records hold every stored part until the union is
    # written, so an id names one part all that time.
    decoded_parts: dict[tuple[int, int], Part] = {}

    def _add_merged(unit: Unit, src: str, *, degraded: bool = False) -> None:
        merged.append((unit, src))
        if degraded:
            degraded_sources.add(src)

    def _add_rollup(
        rec: Record,
        base: str,
        label: str,
        rollup: Rollup,
        src: str,
        *,
        degraded: bool = False,
    ) -> None:
        merged_rollups.append((rollup, src))
        if degraded:
            degraded_sources.add(src)
        if rollup.named:
            entry = rollup_fact_requests.get((base, label))
            if entry is None:
                rollup_fact_requests[(base, label)] = (rec, set(rollup.named))
            else:
                entry[1].update(rollup.named)

    reused = 0
    ran = 0
    writes: list[
        tuple[
            str,
            dict[str, Unit],
            dict[str, tuple[str, Unit]],
            Record,
            dict[str, Unit],
            set[str],
            dict[str, Rollup],
            list[str],
        ]
    ] = []
    for leg in ordered_legs:
        if leg.why:
            fail(
                f"leg {leg.key}: {leg.why}; the leg died before its parts, or"
                " its put failed, and a missing put is a red leg, never a"
                " smaller union"
            )
        if not leg.label:
            fail(
                f"leg {leg.key} names no label, so no record can supply what it"
                " skipped; the job runner sets WORKSHOP_LEG for every leg"
            )
        if leg.scope in ("verified", "nothing"):
            print(f"  coverage: leg {leg.label} ran {leg.scope!r}: no suite, no data")
        elif leg.scope == ABSENT:
            pass
        elif leg.scope in ("full", "affected", MEASURED):
            ran_scope = _RanScope(leg.scope, leg.packages, leg=leg.label)
            expected = expand_units(
                root, suites_that_ran(ran_scope, root, packages), leg=leg.label
            )
            missing = [
                unit.path
                for unit in expected
                if unit.path not in leg.units and unit.path not in leg.item_keys
            ]
            if missing:
                fail(
                    f"leg {leg.label} ran {leg.scope!r} and its ref lacks"
                    f" {', '.join(missing)}: a leg that ran a suite puts its"
                    " parts, and a missing put is a red leg, never a smaller union"
                )
            ran += 1
            merged.extend(
                (unit, f"leg {leg.label}'s {path}")
                for path, unit in sorted(leg.units.items())
            )
        else:
            fail(
                f"leg {leg.label}: its ref names a scope the union does not read"
                f" ({leg.scope!r}); the check legs leave full, affected, nothing,"
                " verified, or measured"
            )
        leg_units = leg_units_by_key[leg.key]
        held: dict[str, Record] = {
            base: rec for (base, lbl), rec in preloaded.items() if lbl == leg.label
        }

        def _read_leg_record(
            base: str,
            *,
            _held: dict[str, Record] = held,
            _label: str = leg.label,
        ) -> Record:
            return _read_record(root, _held, base, _label, rollups_only=use_rollups)

        pkg_groups: dict[str, list[CoverageUnit]] = {}
        for cu in leg_units:
            pkg_groups.setdefault(cu.owner.path, []).append(cu)

        leg_valid = {cu.path for cu in leg_units}
        reused_rollup_pkgs: set[str] = set()
        reused_rollup_units = 0
        satisfied_paths: set[str] = set()
        leg_reads: dict[str, tuple[str, str]] = {}
        for pkg_path, pkg_units_list in pkg_groups.items():
            matched = _rollup_for_package(
                pkg_path,
                pkg_units_list,
                leg=leg,
                bases=bases,
                target=target,
                keys=keys,
                read_rec=_read_leg_record,
            )
            if matched is None:
                continue
            rbase, rollup = matched
            rec = _read_leg_record(rbase)
            _add_rollup(
                rec,
                rbase,
                leg.label,
                rollup,
                f"{rbase}'s rollup on {leg.label}, {pkg_path}",
                degraded=leg.label in degraded_absent_legs,
            )
            reused_rollup_pkgs.add(pkg_path)
            reused_rollup_units += len(rollup.units)
            leg_reads.update(
                dict.fromkeys(rollup.units, ("a package's merged parts", ""))
            )
            satisfied_paths.update(cu.path for cu in pkg_units_list)
            leg_valid.update(rollup.units)
            reused += len(rollup.units)
            print(
                f"  coverage: {pkg_path} on {leg.label}: reused rollup"
                f" ({len(rollup.units)} unit(s)), {rbase}'s record"
            )

        pending = [
            unit
            for unit in leg_units
            if unit.path not in leg.units and unit.path not in satisfied_paths
        ]
        if pending:
            for base in bases:
                warm_rec = _read_leg_record(base)
                if warm_rec.unread_rows:
                    wanted_files: set[str] = {row_name(cu.path) for cu in pending}
                    if leg.scope == ABSENT:
                        all_names = warm_rec.all_row_names()
                        for cu in pending:
                            if cu.item:
                                wanted_files.add(row_name(cu.owner.path))
                            else:
                                wanted_files.update(
                                    _pkg_row_names_in(all_names, cu.owner.path, (cu,))
                                )
                    warm_rec.warm_row_files(wanted_files)
        remaining_pairs = [
            (suite.path, key)
            for suite in pending
            if (
                key := (
                    leg.item_keys.get(suite.path, "")
                    if suite.item
                    else keys[suite.path]
                )
            )
        ]
        for base in bases:
            if not remaining_pairs:
                break
            warm_record = _read_leg_record(base)
            warm_record.warm_kept(remaining_pairs)
            remaining_pairs = [
                (path, key)
                for path, key in remaining_pairs
                if warm_record.at(path, key) is None
            ]
        carried: dict[str, tuple[str, Unit]] = {}
        carried_counterparts: set[str] = set()
        for suite in pending:
            key = leg.item_keys.get(suite.path, "") if suite.item else keys[suite.path]
            # A branch's leg names the packages it ran, and the change does not
            # reach one it left out. When no base holds such a suite at its
            # closure, the run that measures it there may still be going, so
            # the record's last measurement stands in.
            last: tuple[str, Unit] | None = None
            if (
                leg.scope in ("affected", "nothing")
                and suite.owner.path not in leg.packages
                and not is_main_push(run)
            ):
                last = next(
                    (
                        (base, row)
                        for base in bases
                        if (row := _read_leg_record(base).units.get(suite.path))
                        is not None
                    ),
                    None,
                )
            if suite.item and not key and leg.scope != ABSENT and last is None:
                fail(
                    f"leg {leg.label}: no proved item key for {suite.path}; a leg"
                    " skips a test item only when its proved row and coverage"
                    " part exist at that key"
                )
            states: list[str] = []
            kept = ""
            counterpart_handled = False
            for base in bases:
                record = _read_leg_record(base)
                row = record.at(suite.path, key) if key else None
                current = record.units.get(suite.path)
                if row is not None:
                    carried[suite.path] = (base, row)
                    if row is not current:
                        # The leg read the current row; a write since
                        # moved it on and kept it at this closure.
                        kept = ", a row kept after its record moved on"
                    break
                if leg.scope == ABSENT and current is not None:
                    # The leg did not run on this pull request, so no
                    # measurement of this closure exists on its
                    # platform: the record's last one stands in, and
                    # the merge trigger measures it afresh.
                    carried[suite.path] = (base, current)
                    kept = (
                        f", at closure {current.closure[:12]} since the leg did not run"
                    )
                    break
                if leg.scope == ABSENT:
                    if not suite.item:
                        item_rows = [
                            u
                            for p, u in sorted(record.units.items())
                            if _of_unit(suite.owner, p)
                        ]
                        if item_rows:
                            for item_u in item_rows:
                                carried[item_u.path] = (base, item_u)
                                leg_valid.add(item_u.path)
                                _add_merged(
                                    item_u,
                                    f"{base}'s record on {leg.label}, {item_u.path}",
                                    degraded=leg.label in degraded_absent_legs,
                                )
                            reused += 1
                            print(
                                f"  coverage: {suite.path} on {leg.label}: reused"
                                f" {len(item_rows)} item row(s) from {base}'s record"
                                " since the leg did not run"
                            )
                            counterpart_handled = True
                            break
                    else:
                        owner_row = record.units.get(suite.owner.path)
                        if owner_row is not None:
                            if suite.owner.path not in carried_counterparts:
                                carried_counterparts.add(suite.owner.path)
                                carried[suite.owner.path] = (base, owner_row)
                                leg_valid.add(suite.owner.path)
                                _add_merged(
                                    owner_row,
                                    f"{base}'s record on {leg.label},"
                                    f" {suite.owner.path}",
                                    degraded=leg.label in degraded_absent_legs,
                                )
                                reused += 1
                                print(
                                    f"  coverage: {suite.owner.path} on {leg.label}:"
                                    f" reused suite row from run {owner_row.run}"
                                    f" ({len(owner_row.files)} files), {base}'s record"
                                    " since the leg did not run"
                                )
                            counterpart_handled = True
                            break
                states.append(
                    f"{base} only at {current.closure[:12]}"
                    if current is not None
                    else f"{base} none"
                )
            else:
                if leg.scope == ABSENT:
                    # The leg did not run and no record of any base has
                    # ever measured this suite on its platform: a package
                    # born on this branch. Nothing stands in, the legs that
                    # ran judge it, and the merge trigger measures it here.
                    print(
                        f"  coverage: leg {leg.label} has no record of"
                        f" {suite.path} yet; the merge trigger measures it"
                    )
                    continue
                if last is None:
                    fail(
                        f"leg {leg.label}: no record holds {suite.path} at closure"
                        f" {key[:12]} ({', '.join(states)}). A leg skips a suite"
                        " only when a record holds it at the suite's closure, and"
                        " a record keeps a row it moved on from for a day, so this"
                        " leg narrowed without the records, or the run outlived"
                        " that day; a run of the full gate measures it again."
                    )
                carried[suite.path] = last
                kept = (
                    f", at closure {last[1].closure[:12]} since the change does"
                    " not reach it"
                )
            if counterpart_handled:
                continue
            base, row = carried[suite.path]
            _add_merged(
                row,
                f"{base}'s record on {leg.label}, {suite.path}",
                degraded=leg.label in degraded_absent_legs,
            )
            reused += 1
            print(
                f"  coverage: {suite.path} on {leg.label}: reused from run"
                f" {row.run} ({len(row.files)} files), {base}'s record{kept}"
            )
            if not kept:
                where = "the current part"
            elif row.closure == key:
                where = "a replaced part"
            else:
                where = "a part with other inputs"
            leg_reads[suite.path] = (where, row.since)
        if leg_reads and not run.is_fork_pr:
            _leave_lookups(root, leg.label, reads=leg_reads)
        if target:
            if leg.label in degraded_absent_legs and target == "main":
                continue
            own = _read_leg_record(target)
            rows_to_write = {
                **leg.units,
                **{
                    path: row for path, (base, row) in carried.items() if base != target
                },
            }
            own_row_names = own.all_row_names()
            like = _numbered_like(
                root,
                held,
                bases,
                target,
                leg.label,
                # A row the target holds is numbered by the target's own.
                paths=[
                    path
                    for path in rows_to_write
                    if row_name(path) not in own_row_names
                ],
                rollups_only=use_rollups,
            )
            leg_rollups: dict[str, Rollup] = {}
            stale_rollups: list[str] = []
            if unpatched_put:
                live_rollup_names = {rollup_name(p) for p in pkg_groups}
                stale_rollups = [
                    rname
                    for rname in own.held_rollups
                    if rname not in live_rollup_names
                ]
                for pkg_path, pkg_units_list in pkg_groups.items():
                    if pkg_path in reused_rollup_pkgs or leg.scope == ABSENT:
                        continue
                    pkg_final = {
                        cu.path: (
                            leg.units[cu.path]
                            if cu.path in leg.units
                            else carried[cu.path][1]
                        )
                        for cu in pkg_units_list
                    }
                    built = build_rollup(
                        pkg_path,
                        pkg_final,
                        facts_cache=rollup_decode_cache,
                        stored_facts_cache=rollup_stored_cache,
                        parts_cache=decoded_parts,
                    )
                    if built is not None and (
                        rollup_name(pkg_path) not in own.held_rollups
                        or own.rollups.get(pkg_path) != built
                    ):
                        leg_rollups[pkg_path] = built
            writes.append(
                (
                    leg.label,
                    dict(leg.units),
                    carried,
                    own,
                    like,
                    leg_valid,
                    leg_rollups,
                    stale_rollups,
                )
            )
    unput = [label for label in due if label not in present]
    if unput:
        which = f"leg {unput[0]}" if len(unput) == 1 else f"legs {', '.join(unput)}"
        fail(
            f"{which} left no parts on run {run.run_id}'s refs: every leg the run"
            f" runs puts its scope and its parts there ({RUN_FILE}) at its end, so"
            " a leg without them died before its write or its write was refused,"
            " and its own log says which; a missing put is a red leg, never a"
            " smaller union"
        )
    if not merged and not merged_rollups:
        print("  coverage: no unit to union; nothing judged")
        return ()
    for (rbase, rlabel), (rec, needed_facts) in rollup_fact_requests.items():
        facts_why = rec.warm_facts(needed_facts)
        if facts_why:
            fail(
                f"{rbase}'s record on {rlabel} fixed facts could not be read"
                f" ({facts_why}); the rollup cannot be merged"
            )
    _write_merged(
        root,
        merged,
        rollups=merged_rollups,
        degraded_sources=degraded_sources,
        decoded=decoded_parts,
    )
    if not run.is_fork_pr and not is_main_push(run):
        _leave_ratchet_candidates(root, run, packages)
    print(f"  coverage: the union of {ran} leg(s) and {reused} reused suite(s)")
    if not target:
        if run.is_fork_pr:
            print("  fork PR: read-only mode, skipping state-store writes")
        elif skip_pr_store:
            print(
                "  coverage record: skipped, selective CI and proved-tree promotion"
                " are off"
            )
        else:
            print(
                f"  coverage record: not written, a {run.event or 'local'} run"
                " that names no branch has no record of its own"
            )
        return tuple(packages)
    # Two runs of one branch overlap when a push follows a push: the
    # older run's gate job can finish last, and its rows would replace
    # the newer run's. Only the run of the branch's current head writes.
    moved, head = _moved_on(root, run, target)
    if moved:
        print(
            f"  coverage record: {target}'s head moved on to {moved[:12]} since"
            f" this run's {head[:12]}; not written, the newer run writes"
        )
        return tuple(packages)
    # The rows carried from another record are copied in; the target's
    # own carried rows already stand.
    puts = [
        (
            label,
            fresh,
            carried,
            own,
            like,
            leg_valid,
            leg_rollups,
            stale_rollups,
            {
                **fresh,
                **{
                    path: row for path, (base, row) in carried.items() if base != target
                },
            },
        )
        for (
            label,
            fresh,
            carried,
            own,
            like,
            leg_valid,
            leg_rollups,
            stale_rollups,
        ) in writes
    ]
    # Every leg's row of a unit numbers its tests alike: each write
    # appends every test the run's rows of the unit name on any leg.
    named = run_contexts([rows for *_, rows in puts])
    for (
        label,
        fresh,
        carried,
        own,
        like,
        leg_valid,
        leg_rollups,
        stale_rollups,
        rows,
    ) in puts:
        stale = own.stale(leg_valid) + stale_rollups
        # A stale row a new row replaces by name (a row of an older
        # shape, say) is replaced, not removed: only the rest go.
        removed = [name for name in stale if name not in {row_name(p) for p in rows}]
        if not rows and not stale and not leg_rollups:
            print(
                f"  coverage record: {target}/{label}: unchanged, {len(carried)}"
                " carried"
            )
            continue
        put_kwargs: dict[str, Any] = {
            "leg": label,
            "fresh": rows,
            "remove": stale,
            "base": target,
            "held": own,
            "numbered_like": like,
            "run_contexts": named,
        }
        if unpatched_put and leg_rollups:
            put_kwargs["rollups"] = leg_rollups
        why = put_record(root, run, **put_kwargs)
        if why:
            if why.startswith("refusing:") and "could not be read" not in why:
                fail(
                    f"coverage record: {target}/{label} refused ({why}); a contract"
                    " refusal inside CI is a workshop bug, never a silent skip"
                )
            print(
                f"  coverage record: {target}/{label} not written ({why}); the"
                " next run reruns what it cannot reuse"
            )
            continue
        print(
            f"  coverage record: {target}/{label}: {len(fresh)} fresh,"
            f" {len(carried)} carried, {len(removed)} removed"
        )
        _leave_lookups(
            root, label, writes={path: unit.closure for path, unit in fresh.items()}
        )
    return tuple(packages)


def _leave_lookups(
    root: Path,
    leg: str,
    *,
    writes: Mapping[str, str] | None = None,
    reads: Mapping[str, tuple[str, str]] | None = None,
) -> None:
    """Leave the parts *leg* stored and reused for the run's lookup log."""
    _host_parts_op(
        root,
        "leave-lookups",
        {
            "store": "coverage",
            "leg": leg,
            "writes": dict(writes or {}),
            "reads": {unit: list(read) for unit, read in (reads or {}).items()},
        },
    )


def _leave_ratchet_candidates(
    root: Path,
    run: RunContext,
    packages: tuple[Package, ...],
) -> None:
    """Spool ``auto-ratchet`` raise candidates onto ``ProvedTree.ratchet_series``."""
    from livery.extensions.coverage import _floors, _marks

    ratcheted: list[tuple[Package, _floors.FloorPolicy]] = []
    try:
        root_contract = _floors.root_contract_of(root)
    except Exception:
        return
    for package in packages:
        try:
            policy = _floors.coverage_policy(package, root_contract=root_contract)
        except Exception:
            continue
        if policy is not None and policy.required and policy.ratchet:
            ratcheted.append((package, policy))
    if not ratcheted:
        return
    try:
        files, units = _floors._measured_files(root, packages)
        figs = _floors.package_figures(root, files, units, packages)
    except Exception:
        return
    current, _marks_why = _marks.marks(root)
    if current is None:
        return
    candidates: dict[str, dict[str, Any]] = {}
    for package, policy in ratcheted:
        fig = figs.get(package.path)
        if fig is None:
            continue
        (verdict,) = _marks.judge(
            {package.path: fig.percent}, current, {package.path: policy.epsilon}
        )
        if verdict.ok and verdict.raises:
            candidates[git.slug(package.path)] = {
                "package": package.path,
                "value": float(fig.percent),
                "kind": "first" if verdict.mark is None else "ratchet",
                "by": f"run {run.run_id}",
                "reason": "",
                "epsilon": float(policy.epsilon),
            }
    if candidates:
        _host_parts_op(
            root,
            "leave-ratchet",
            {"series": _marks.SERIES.name, "candidates": candidates},
        )


def _write_merged(
    root: Path,
    merged: list[tuple[Unit, str]],
    *,
    rollups: Sequence[tuple[Rollup, str]] = (),
    degraded_sources: set[str] | frozenset[str] = frozenset(),
    decoded: Mapping[tuple[int, int], Part] | None = None,
) -> None:
    """Merge every unit's and rollup's parts and write the union file.

    *decoded* holds the units' parts a rollup was already built from, as
    `build_rollup` leaves them; the others are decoded here.

    A file's readings merge at the content the checkout holds, so the
    checkout's digest of every file the parts name is read first. A
    reading at another digest is carried across the change when the
    checkout's object store holds the content it was taken at, read by
    its blob id ([livery.git.blobs_at][]); the checkout's own content
    is read from the file, its CRLF line endings as LF, the bytes its
    digest names. When no kept reading matches the checkout content,
    stale-only readings are dropped (treating the edited file as uncovered)
    unless supplied by a runner actively skipped under ``ci.degrade`` /
    ``LIVERY_SKIP_RUNNERS``, in which case the reading stays carried with
    an explicit warning. Each part is read from its stored form with the
    fixed facts its unit or rollup holds. The union file holds what the
    floors count, so the tests that reached each line stay in the parts:
    the pages read them from the record.

    Raises:
        Failed: when a part is off the line format, or names fixed
            facts its unit does not hold, naming the unit it came from
            and the key at fault.
    """
    from livery.extensions.coverage._format import (
        PartError,
        digest,
        from_stored,
        merge,
    )
    from livery.extensions.coverage._parts import UNION, write_union

    parts: list[Part] = []
    degraded_part_ids: set[int] = set()
    facts_cache: dict[Any, Any] = {}
    for unit, source in merged:
        is_degraded = source in degraded_sources
        for index, raw in enumerate(unit.parts):
            part = (decoded or {}).get((id(raw), id(unit.facts)))
            try:
                if part is None:
                    part = from_stored(
                        raw,
                        unit.facts,
                        source=f"{source}, part {index}",
                        contexts=False,
                        facts_cache=facts_cache,
                    )
            except PartError as error:
                fail(f"coverage: {error}")
            parts.append(part)
            if is_degraded:
                degraded_part_ids.add(id(part))
    for rollup, source in rollups:
        is_degraded = source in degraded_sources
        for index, raw in enumerate(rollup.parts):
            try:
                part = from_stored(
                    raw,
                    rollup.facts,
                    source=f"{source}, part {index}",
                    contexts=False,
                    facts_cache=facts_cache,
                )
            except PartError as error:
                fail(f"coverage: {error}")
            parts.append(part)
            if is_degraded:
                degraded_part_ids.add(id(part))
    names = sorted({name for part in parts for name in part.files})
    current = {
        name: digest((root / name).read_bytes())
        for name in names
        if (root / name).is_file()
    }
    by_digest = {held: name for name, held in current.items()}
    has_current = {
        name
        for part in parts
        for name, entry in part.files.items()
        if entry.digest and entry.digest == current.get(name)
    }
    stale = {
        entry.digest
        for part in parts
        for name, entry in part.files.items()
        if name in has_current
        and entry.digest
        and entry.digest != current[name]
        and entry.digest not in by_digest
    }
    texts: dict[str, str] = _stored_texts(root, stale) if stale else {}

    def text_of(held: str) -> str:
        if held not in texts:
            name = by_digest.get(held)
            texts[held] = _checkout_text(root, name) if name is not None else ""
        return texts[held]

    combined = merge(
        parts,
        current,
        contexts=False,
        source=text_of,
        require_current=True,
        allow_stale_parts=degraded_part_ids,
    )
    for line in combined.left_out:
        print(f"  coverage: {line}")
    unit_paths = [unit.path for unit, _source in merged] + [
        path for rollup, _source in rollups for path in rollup.units
    ]
    write_union(root, combined, unit_paths)
    carried = (
        f", {combined.carried} reading(s) carried across a change"
        if combined.carried
        else ""
    )
    print(
        f"  coverage: {len(combined.files)} file(s) unioned from {len(parts)}"
        f" part(s){carried}, written to {UNION}"
    )


def _checkout_text(root: Path, name: str) -> str:
    """The checkout's text for *name*, its CRLF line endings read as LF."""
    content = (root / name).read_bytes().replace(b"\r\n", b"\n")
    return content.decode("utf-8", "replace")


def _stored_texts(root: Path, held: Collection[str]) -> dict[str, str]:
    """Batch-read store blobs for *held*; empty strings when *root* is no repository."""
    try:
        return git.blobs_at(root, held)
    except git.GitError:
        return dict.fromkeys(held, "")


def _numbered_like(
    root: Path,
    held: dict[str, Record],
    bases: tuple[str, ...],
    target: str,
    label: str,
    *,
    paths: Collection[str] = (),
    rollups_only: bool = False,
) -> dict[str, Unit]:
    """The rows whose numbering a unit takes when *target*'s record lacks it, by path.

    The current rows of the records other than *target* on the leg
    *label*, in the order of *bases*, the first that holds a unit
    winning: main's on a branch's first write, so the branch's rows
    number the tests that reached their lines as main's do. When a
    record was opened in lazy rollup mode, only *paths* are warmed so
    unchanged packages' rows stay unread. A record that cannot be read
    numbers nothing: the write then numbers afresh.
    """
    from livery.extensions.coverage import _record as coverage_record

    found: dict[str, Unit] = {}
    for base in bases:
        if base == target:
            continue
        record = held.get(base)
        if record is None:
            if rollups_only and coverage_record.recorded is _DEFAULT_RECORDED:
                record = coverage_record.recorded(
                    root, leg=label, base=base, rollups_only=True
                )
            else:
                record = coverage_record.recorded(root, leg=label, base=base)
        if record.failed:
            continue
        if paths and record.unread_rows:
            record.warm_rows(paths)
        for path, unit in record.units.items():
            found.setdefault(path, unit)
    return found


def _read_for_preload(
    root: Path,
    *,
    leg: str,
    base: str,
    load_facts: bool,
    rollups_only: bool = False,
) -> Record:
    from livery.extensions.coverage import _record

    if _record.recorded is not _DEFAULT_RECORDED:
        return _record.recorded(root, leg=leg, base=base)
    if rollups_only:
        return _record.recorded(root, leg=leg, base=base, rollups_only=True)
    return _record.recorded(root, leg=leg, base=base, load_facts=load_facts)


def _preload_records(
    root: Path,
    legs: list[Leg],
    bases: tuple[str, ...],
    target: str,
    *,
    always: bool = False,
    load_facts: bool = True,
    rollups_only: bool = False,
) -> dict[tuple[str, str], Record]:
    """Pre-read every leg's coverage records concurrently from the local snapshot.

    Fetches any missing prefixes once on the calling thread, then parses the
    per-platform JSON trees in parallel across worker threads. Skips thread-pool
    overhead on single-leg union runs unless *always* is true (for example
    partial persistence, which still benefits from a single batched fetch).
    """
    from livery.extensions.coverage._record import _PROVED_PARTS_KEYED, EXTENSION

    labels = [leg.label for leg in legs if leg.label and not leg.why]
    if not labels or (not always and len(labels) <= 1):
        return {}
    wanted_bases = tuple(dict.fromkeys((*bases, *([target] if target else ()))))
    pairs = [(base, label) for label in labels for base in wanted_bases]
    ext_slug = git.slug(EXTENSION)
    fetch_prefs = tuple(
        f"{_PROVED_PARTS_KEYED.prefix}{ext_slug}/{git.slug(b)}/" for b in wanted_bases
    )
    with (
        git.remote_snapshot(state_store(root), fetch=fetch_prefs),
        ThreadPoolExecutor(max_workers=min(len(pairs), 6)) as pool,
    ):
        loaded = [
            future.result()
            for future in [
                pool.submit(
                    copy_context().run,
                    _read_for_preload,
                    root,
                    leg=label,
                    base=base,
                    load_facts=load_facts,
                    rollups_only=rollups_only,
                )
                for base, label in pairs
            ]
        ]
    return {
        pair: rec
        for pair, rec in zip(pairs, loaded, strict=True)
        if not rec.failed and not rec.skipped
    }


def _read_record(
    root: Path,
    held: dict[str, Record],
    base: str,
    label: str,
    *,
    rollups_only: bool = False,
) -> Record:
    """*base*'s record on the leg *label*, read once into *held*; red if unreadable."""
    from livery.extensions.coverage import _record as coverage_record

    if base not in held:
        if rollups_only and coverage_record.recorded is _DEFAULT_RECORDED:
            held[base] = coverage_record.recorded(
                root, leg=label, base=base, rollups_only=True
            )
        else:
            held[base] = coverage_record.recorded(root, leg=label, base=base)
        if held[base].failed:
            fail(
                f"{base}'s record on {label} could not be read"
                f" ({held[base].reason}); the suites the leg skipped cannot be"
                " supplied, and a smaller union never passes"
            )
        for skipped in held[base].skipped:
            print(f"  coverage: {base}/{label}: {skipped}")
    return held[base]


def _moved_on(root: Path, run: RunContext, branch: str) -> tuple[str, str]:
    """*branch*'s head on origin and this run's, when they differ; empty otherwise.

    This run's head is the pull request's on a pull request and the
    checkout on a push. Empty too when origin cannot be asked: an
    answer the run cannot get never withholds a write on its own.
    """
    try:
        head = run.head_sha if run.event == "pull_request" else git.head_sha(root)
        git.fetch(root)
        current = git.remote_head(root, branch)
    except git.GitError:
        return "", ""
    return (current, head) if current and current != head else ("", "")


def _record_bases(root: Path, run: RunContext) -> tuple[tuple[str, ...], str]:
    """The records the union carries from, in order, and the one it writes.

    A pull request's run reads its branch's record before main's and
    writes its branch's; a run naming no branch reads main's and
    writes nothing. Main's run reads the record of the branch the
    verified row names for its tree, the branch just merged, before
    main's, and writes main's: that is the copy at the merge. A push
    of a tree the record does not name, a stale squash, reads main's
    alone, and its full gate measured everything anyway.
    """
    from livery.extensions.coverage._record import MAIN, record_bases

    if run.event == "push" and is_queue_branch(run.ref) and not run.is_fork_pr:
        branch = run.ref.removeprefix("refs/heads/")
        return record_bases(
            branch, extra_bases=batch_record_bases(root, branch)
        ), branch
    if run.event == "push":
        proving = verified_branch(root)
        if proving.reason:
            print(
                "  coverage record: the verified row could not be read"
                f" ({proving.reason})"
            )
        elif proving.branch:
            print(
                f"  coverage record: {MAIN} takes {proving.branch}'s record for"
                " the tree it proved"
            )
        return record_bases(proving.branch), MAIN
    if run.event == "pull_request" and run.head_ref and not run.is_fork_pr:
        return record_bases(run.head_ref), run.head_ref
    return (MAIN,), ""


def _should_persist_unit(own: Record, path: str, unit: Unit, run_id: str) -> bool:
    """Whether *unit* from *run_id* should be written to *own* on partial failure."""
    existing = own.units.get(path)
    if existing is None:
        return True
    if existing.closure == unit.closure:
        return False
    if not existing.run or not run_id:
        return True
    if existing.run.isdigit() and run_id.isdigit():
        return int(existing.run) <= int(run_id)
    return existing.run <= run_id


def _workspace_uses_selective_parts(root: Path, packages: tuple[Package, ...]) -> bool:
    """Whether *root*'s contract enables any selective CI or PR-branch part consumer."""
    if not (root / "workshop.toml").is_file():
        return True
    ci_cfg = read_contract(root).get("ci") or {}
    if isinstance(ci_cfg, dict) and bool(ci_cfg.get("affected-legs", False)):
        return True
    if any(unit.test_selection == "on" for unit in units_of(root, packages)):
        return True
    policy = main_check_policy(root)
    if policy == "never":
        return True
    base_every = check_legs(root)
    configured = set(default_runners(root))
    targeted_opt, pkg_runners = _runner_info(root)
    if len(configured) > 1 and any(
        is_platform_neutral(pkg)
        or (
            isinstance(ci_cfg, dict)
            and bool(configured - set(pkg_runners.get(pkg.path, ())))
        )
        for pkg in packages
    ):
        return True
    opt_legs = optional_check_legs(root)
    if opt_legs:
        if policy == "if-unproved":
            return True
        targeted = set(targeted_opt)
        if any(runner_of_leg(leg) in targeted for leg in opt_legs):
            return True
    del base_every
    return False


def persist_partial_legs(
    root: Path, run: RunContext, platforms: tuple[str, ...]
) -> None:
    """Save passing platforms' measured coverage to a branch record on partial failure.

    Invoked by ``ci.fold`` via ``ci.fold.partial`` only when at least one other
    platform failed to fold (so ``coverage.union`` will not run). Never writes
    to ``main`` or fork pull requests, and never overwrites a unit already
    recorded by a newer run id.
    """
    from livery.extensions.coverage._record import (
        MAIN,
        put_record,
        run_contexts,
        run_legs,
    )

    bases, target = _record_bases(root, run)
    if not target or target == MAIN or run.is_fork_pr:
        return
    legs, why = run_legs(root, run)
    if why or not legs:
        return
    wanted = set(platforms)
    passing = [
        leg
        for leg in sorted(legs, key=lambda item: item.key)
        if leg.label in wanted and not leg.why and leg.units
    ]
    if not passing:
        return
    if (
        (root / "workshop.toml").is_file()
        and run.event == "pull_request"
        and all(leg.scope == "full" for leg in passing)
    ):
        try:
            pkgs = discover_packages(root)
        except ValueError:
            # A workspace whose packages do not load has no reader of the parts.
            return
        if not _workspace_uses_selective_parts(root, pkgs):
            return
    preloaded = _preload_records(
        root, passing, bases, target, always=True, load_facts=False
    )
    for leg in passing:
        own = preloaded.get((target, leg.label)) or _read_for_preload(
            root, leg=leg.label, base=target, load_facts=False
        )
        if own.failed:
            continue
        fresh = {
            path: unit
            for path, unit in leg.units.items()
            if _should_persist_unit(own, path, unit, run.run_id)
        }
        if not fresh:
            continue
        held = {
            base: preloaded[(base, leg.label)]
            for base in bases
            if (base, leg.label) in preloaded
        }
        like = _numbered_like(root, held, bases, target, leg.label)
        named = run_contexts([fresh])
        put_why = put_record(
            root,
            run,
            leg=leg.label,
            fresh=fresh,
            remove=(),
            base=target,
            held=own,
            numbered_like=like,
            run_contexts=named,
        )
        if put_why:
            print(
                f"  coverage record (partial): {target}/{leg.label} not written"
                f" ({put_why})"
            )
            continue
        print(
            f"  coverage record (partial): {target}/{leg.label}: saved"
            f" {len(fresh)} measured unit(s) from passing leg"
        )


def partial_persisters(
    root: Path,
) -> dict[str, Callable[[Path, RunContext, tuple[str, ...]], None]]:
    """Answer ``ci.fold.partial``: persist passing legs' coverage on partial failure."""
    from livery.extensions.coverage._record import EXTENSION

    del root
    return {EXTENSION: persist_partial_legs}
