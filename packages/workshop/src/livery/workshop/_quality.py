"""The quality verbs: the gate and its parts, over the packages the contracts declare.

Each verb discovers the packages by their ``workshop.toml`` and runs
its phase's registered steps over them, each step over the packages
whose extensions it judges. ``check`` is the whole local gate; CI runs
the same command.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

from livery import git

if TYPE_CHECKING:
    from livery.workshop._influence import Changes

import livery.footman as footman
from livery.footman import Forward, doc, fail, task
from livery.workshop import _steps
from livery.workshop._ci_context import RunContext, state_store
from livery.workshop._extensions import workspace_root
from livery.workshop._packages import Package, discover_packages
from livery.workshop._phases import PhaseContext, walk_steps
from livery.workshop._shard import (
    ONE,
    Shard,
    checkout_time,
    files_digest,
    leave_shard,
    shard_of,
)

# Re-exported by name: the drift step's body looks it up on this
# module at run time, which is where the gate's characterisation tests
# patch it.
from livery.workshop._templates import drift_check as drift_check
from livery.workshop._variants import BASE_LEG


def _packages(root: Path | None = None) -> tuple[Package, ...]:
    """The workspace's packages, discovered before anything runs."""
    target = workspace_root() if root is None else root
    if target is None:
        raise ValueError("no workspace: no workshop.toml above the working directory")
    return discover_packages(target)


_DEFAULT_PACKAGES = _packages


def _runner_filtered_subset(
    root: Path,
    packages: tuple[Package, ...],
    *,
    announce: bool = False,
) -> tuple[tuple[Package, ...] | None, frozenset[str]]:
    """Filter *packages* to the active CI leg or local host, plus test-route-only."""
    from livery.workshop._ci_context import run_context
    from livery.workshop._contract import load_contract
    from livery.workshop._packages import workspace_suite
    from livery.workshop._runners import (
        filter_packages_for_leg,
        package_runs_test_routes_only_on_leg,
        suite_runs_on_leg,
    )

    active_run = run_context()
    kept = filter_packages_for_leg(root, packages, run=active_run, announce=announce)
    kept_paths = {pkg.path for pkg in kept}
    route_only_paths: set[str] = set()
    if active_run is not None and (root / "workshop.toml").is_file():
        ci = load_contract(root / "workshop.toml").get("ci") or {}
        for pkg in packages:
            if pkg.path not in kept_paths and package_runs_test_routes_only_on_leg(
                pkg, ci, run=active_run
            ):
                route_only_paths.add(pkg.path)
    ws_runs = suite_runs_on_leg(root, run=active_run)
    if len(kept) == len(packages) and ws_runs and not route_only_paths:
        return None, frozenset()
    combined = tuple(
        pkg
        for pkg in packages
        if pkg.path in kept_paths or pkg.path in route_only_paths
    )
    if ws_runs:
        ws = workspace_suite(root)
        if ws is not None:
            return (*combined, ws), frozenset(route_only_paths)
    return combined, frozenset(route_only_paths)


def _sparse_cone_subset(
    root: Path,
    all_packages: tuple[Package, ...],
    base_subset: tuple[Package, ...] | None,
    *,
    announce: bool = False,
) -> tuple[Package, ...]:
    """Filter *base_subset* (or *all_packages*) to materialized sparse-cone packages."""
    from livery.workshop._packages import WORKSPACE_TESTS, workspace_suite
    from livery.workshop._sparse import is_package_materialized

    candidates = all_packages if base_subset is None else base_subset
    materialized = tuple(
        pkg
        for pkg in candidates
        if pkg.path != WORKSPACE_TESTS and is_package_materialized(pkg)
    )
    total = sum(1 for pkg in all_packages if pkg.path != WORKSPACE_TESTS)
    if announce:
        print(
            f"  sparse cone active: checking {len(materialized)}/{total}"
            f" materialized packages (run '{footman.prog()} sparse.reset'"
            " for full workspace)"
        )
    suite = workspace_suite(root)
    if suite is not None and (
        base_subset is None or any(pkg.path == WORKSPACE_TESTS for pkg in base_subset)
    ):
        return (*materialized, suite)
    return materialized


def _context(
    *,
    root: Path | None = None,
    subset: tuple[Package, ...] | None = None,
    fix: bool = False,
    files: tuple[str, ...] = (),
    safe: bool = False,
    trigger: str = "",
    shard: Shard = ONE,
    tests: Mapping[str, tuple[str, ...]] | None = None,
    examples: tuple[str, ...] = (),
    changes: Changes | None = None,
    arguments: tuple[str, ...] = (),
    filter_runners: bool = True,
    announce_runner_skips: bool = False,
    test_only_packages: frozenset[str] = frozenset(),
    include_workspace_tests: bool = True,
) -> PhaseContext:
    """This workspace's gate context: the root, every package, and the run's scope."""
    resolved_root = workspace_root() if root is None else root
    if resolved_root is None:
        raise ValueError("no workspace: no workshop.toml above the working directory")
    all_packages = (
        _DEFAULT_PACKAGES(resolved_root)
        if _packages is _DEFAULT_PACKAGES
        else _packages()
    )
    effective_subset = subset
    effective_test_only = test_only_packages
    if effective_subset is None and filter_runners:
        effective_subset, effective_test_only = _runner_filtered_subset(
            resolved_root, all_packages, announce=announce_runner_skips
        )
    if subset is None and git.is_sparse_checkout(resolved_root):
        effective_subset = _sparse_cone_subset(
            resolved_root,
            all_packages,
            effective_subset,
            announce=announce_runner_skips,
        )
    return PhaseContext(
        root=resolved_root,
        packages=all_packages,
        subset=effective_subset,
        tests=tests or {},
        examples=examples,
        fix=fix,
        files=files,
        safe=safe,
        trigger=trigger,
        shard=shard,
        changes=changes,
        arguments=arguments,
        test_only_packages=effective_test_only,
        include_workspace_tests=include_workspace_tests,
    )


#: What the gate gives its phases: the build phase's tree side, in the
#: instrumented configuration.
GATE_INPUTS: Mapping[str, Mapping[str, object]] = {
    "build": {"isolated": False, "configuration": "instrumented"}
}

#: What a phase's own verb gives its phases: the build phase's tree side,
#: in the debug configuration, so a bare ``fm build`` builds what
#: ``fm run`` starts, and the gate alone instruments.
VERB_INPUTS: Mapping[str, Mapping[str, object]] = {
    "build": {"isolated": False, "configuration": "debug"}
}


def _effective_role(role: str = "") -> str:
    """Resolve optional check role (``""``, ``"base"``, or ``"test"``)."""
    import os

    chosen = (role or os.environ.get("WORKSHOP_CHECK_ROLE", "")).strip()
    if chosen not in ("", BASE_LEG, "test"):
        fail(f"invalid --role {chosen!r}; use {BASE_LEG!r} or 'test'")
    return chosen


def _role_allows(record: Any, role: str) -> bool:
    """Whether *record* belongs to check *role*."""
    if role == BASE_LEG:
        return not record.variants
    if role == "test":
        return bool(record.variants)
    return True


def walk(
    ctx: PhaseContext,
    *,
    between: Callable[[], None] | None = None,
    judge: bool = True,
    only: frozenset[str] | None = None,
    inputs: Mapping[str, Mapping[str, object]] = GATE_INPUTS,
    record_proved: bool = False,
    skip_units: frozenset[str] = frozenset(),
    role: str = "",
) -> None:
    """Walk the registry: the one place the gate's order lives.

    Every gate comes here, the whole one, CI's narrowed legs and a
    machine's narrowed step alike, and runs the registry's steps
    through the one walk ([livery.workshop._phases.walk_steps][]). Each
    step an extension registered is named first. Under ``--fix`` every
    fixer that applies runs, one at a time in the rewriters' order,
    before any judge reads the tree, and a step that rewrote is not
    judged again in the run; then *between* runs, where a machine's
    run measures the tree the judges read; then every judge runs in
    one parallel block, the steps a judge runs after among them, and
    one refusal is the verdict. A step whose claims reach no file in
    scope is said and not started. On a shard other than the first, a
    step that does not read the shard is left to the first shard and
    said ([livery.workshop._steps.on_this_shard][]). Without *judge*
    the walk stops after the fixers, the post-edit hook's run. *only*
    keeps the named steps alone, a generated verb's run. *inputs* are
    the keys the walk gives each phase, the gate's own
    ([livery.workshop._quality.GATE_INPUTS][]) unless another engine
    names its. With *record_proved* inside CI, every step unit outcome
    is written to the ``proved`` store family beside today's records.
    """
    from livery.workshop._phases import StepOutcome

    for line in _steps.narrowings():
        print(line)
    ctx = replace(ctx, catalogue=_steps.catalogue(ctx))

    eff_role = _effective_role(role)

    def kept(names: tuple[str, ...]) -> tuple[str, ...]:
        if only is not None:
            names = tuple(n for n in names if n in only)
        if eff_role:
            names = tuple(
                n for n in names if _role_allows(_steps.step_for(n), eff_role)
            )
        selected = _steps.on_this_shard(_steps.with_files(names, ctx), ctx)
        return (
            _steps.on_this_runner(selected, ctx)
            if only is None and not eff_role
            else selected
        )

    for name in kept(_steps.rewriters(ctx)):
        walk_steps(ctx, (_steps.step_for(name),), inputs=inputs, fixing=True)
    if ctx.fix and between is not None:
        between()
    if not judge:
        return
    for name in _steps.kept_out_of_ci(ctx):
        print(f"  {name}: not run in CI (ci = false in workshop.toml)")
    if not record_proved:
        walk_steps(
            ctx,
            _steps.with_earlier(kept(_steps.judges(ctx))),
            inputs=inputs,
            skip_units=skip_units,
        )
        return
    outcomes: list[StepOutcome] = []
    candidates = _steps.judges(ctx)
    if only is not None:
        candidates = tuple(n for n in candidates if n in only)
    if eff_role:
        candidates = tuple(
            n for n in candidates if _role_allows(_steps.step_for(n), eff_role)
        )
    after_files = _steps.with_files(candidates, ctx)
    dropped_by_files = tuple(n for n in candidates if n not in after_files)
    dropped_here = _steps.on_this_shard(dropped_by_files, ctx)
    if only is None and not eff_role:
        dropped_here = _steps.on_this_runner(dropped_here, ctx)
    for name in dropped_here:
        record = _steps.step_for(name)
        if record.scope == _steps.PACKAGE or record.extensions:
            matched = [p for p in ctx.judged if _steps.judges_unit(record, p)]
            if matched:
                for package in matched:
                    if f"{record.name}@{package.path}" not in skip_units:
                        outcomes.append(StepOutcome(record, package.path, "skipped"))
                continue
        if f"{record.name}@." not in skip_units:
            outcomes.append(StepOutcome(record, ".", "skipped"))
    running = _steps.on_this_shard(after_files, ctx)
    if only is None and not eff_role:
        running = _steps.on_this_runner(running, ctx)
    try:
        walk_steps(
            ctx,
            _steps.with_earlier(running),
            inputs=inputs,
            outcomes=outcomes,
            skip_units=skip_units,
        )
    finally:
        _flush_proved(ctx, outcomes)


def _flush_proved(ctx: PhaseContext, outcomes: Sequence[Any]) -> None:
    """Write *outcomes* to CI's proved store family or local ``proved-local``."""
    from livery.workshop import _proved
    from livery.workshop._ci_context import run_context

    if footman.dry_run() or not outcomes:
        return
    run = run_context()
    if run is None and ctx.shard != ONE:
        return
    try:
        fp_cache = _proved.FingerprintContext.for_root(ctx.root, ctx.packages)
        plat = _proved.current_platform(
            run.leg if run is not None else "", root=ctx.root
        )
        hdesc = _proved.HermeticDescriptor.capture(ctx.root, platform=plat)
        branch = (
            (run.head_ref or run.ref.removeprefix("refs/heads/"))
            if run is not None
            else ""
        )
        trigger = _current_trigger()
        immediate: list[_proved.Observation] = []
        deferred: list[_proved.Observation] = []
        for outcome in outcomes:
            obs = _proved.Observation(
                step=outcome.record.name,
                target=outcome.target,
                verdict=outcome.verdict,
                fingerprint=_proved.step_fingerprint(
                    outcome.record, ctx, outcome.target, cache=fp_cache
                ),
                platform=plat,
                run=run.run_id if run is not None else "",
                sha=run.head_sha if run is not None else "",
                branch=branch,
                attempt=run.attempt if run is not None else "",
                trigger=trigger,
                hermetic_descriptor=hdesc,
            )
            # On a sharded CI leg, shardable steps (e.g. test steps) run only a
            # slice of each unit on each shard. Writing a green whole-unit row
            # mid-run would let a later-starting shard skip its slice and diverge
            # in scope; spool them until ci.fold proves every shard succeeded.
            if (
                run is not None
                and ctx.shard.count > 1
                and outcome.record.scope == _steps.UNIT
                and outcome.verdict != _proved.RED
            ):
                deferred.append(obs)
            else:
                immediate.append(obs)
        if run is None:
            why = _proved.write_observations(ctx.root, immediate, local=True)
            if not why:
                print(
                    f"  proved: wrote {len(immediate)} unit(s) to {_proved.LOCAL.name}"
                )
            elif "not a git repository" not in why:
                print(f"  proved: {why}")
            return
        base = _proved.leg_base(run)
        leg = _proved.leg_key(run)
        if trigger in ("pull-request", "merge", "audit"):
            spooled_all = [*immediate, *deferred]
            if spooled_all:
                _proved.spool_proved_observations(
                    ctx.root, spooled_all, base=base, leg=leg
                )
                print(
                    f"  proved: spooled {len(spooled_all)} unit(s) for gate on"
                    f" {_proved.FAMILY.name}/{base}/{leg}"
                )
            return
        if immediate:
            why = _proved.write_observations(ctx.root, immediate, base=base, leg=leg)
            if why:
                print(f"  proved: {why}")
            else:
                print(
                    f"  proved: wrote {len(immediate)} unit(s) to"
                    f" {_proved.FAMILY.name}/{base}/{leg}"
                )
        if deferred:
            _proved.spool_proved_observations(ctx.root, deferred, base=base, leg=leg)
            print(
                f"  proved: spooled {len(deferred)} sharded unit(s) for fold on"
                f" {_proved.FAMILY.name}/{base}/{leg}"
            )
    except Exception as error:
        print(f"  proved: recording failed ({error})")


def _candidate_units(
    ctx: PhaseContext,
    *,
    leg: str = "",
    role: str = "",
) -> list[tuple[_steps.StepRecord, str]]:
    """Every applicable judge unit owned by this runner for *ctx*'s judged packages."""
    from dataclasses import replace

    from livery.workshop._ci_context import run_context
    from livery.workshop._packages import WORKSPACE_TESTS, workspace_suite
    from livery.workshop._phases import superseded_steps
    from livery.workshop._runners import suite_runs_on_leg
    from livery.workshop._variants import leg_share

    if ctx.catalogue is None:
        cat = _steps.catalogue(ctx)
        if cat is not None:
            ctx = replace(ctx, catalogue=cat)
    active_run = run_context()
    share = leg_share(ctx.root, run=active_run, leg=leg)
    ws_in_subset = ctx.subset is not None and any(
        p.path == WORKSPACE_TESTS for p in ctx.subset
    )
    suite = (
        workspace_suite(ctx.root)
        if (ctx.subset is None and suite_runs_on_leg(ctx.root, run=active_run))
        or ws_in_subset
        else None
    )
    superseded: dict[tuple[str, str], dict[str, tuple[str, str]]] = {}

    def _applicable(record: _steps.StepRecord, package: Package) -> bool:
        key = (package.path, record.phase)
        if key not in superseded:
            superseded[key] = superseded_steps(package, record.phase)
        if record.name in superseded[key]:
            return False
        if not _steps.option_value(record, package, "enabled"):
            return False
        return _steps.reads_files(record, ctx, (package.path,))

    eff_role = _effective_role(role)
    units: list[tuple[_steps.StepRecord, str]] = []
    for name in _steps.judges(ctx):
        record = _steps.step_for(name)
        if eff_role and not _role_allows(record, eff_role):
            continue
        if eff_role != BASE_LEG and not share.runs(record.variants):
            continue
        if ctx.is_test_routes_only and record.phase != "test":
            continue
        if record.scope == _steps.PACKAGE or record.extensions:
            eligible = _steps.members_for_step(ctx, record)
            matched = [
                p
                for p in eligible
                if _steps.judges_unit(record, p) and _applicable(record, p)
            ]
            for package in matched:
                units.append((record, package.path))
            if (
                record.scope != _steps.PACKAGE
                and suite is not None
                and _steps.judges_unit(record, suite)
                and _applicable(record, suite)
            ):
                units.append((record, suite.path))
        elif _steps.reads_files(record, ctx, None):
            units.append((record, "."))
    return units


def _narrow_branch_decision(
    root: Path,
    ctx_all: PhaseContext,
    candidates: Sequence[tuple[_steps.StepRecord, str]],
    decision: Any,
    *,
    base: str,
    has_primary: bool,
) -> tuple[PhaseContext, Any]:
    """Narrow desk ``decision.running`` on feature branches vs ``origin/<base>``."""
    from livery.workshop import _plan, _proved
    from livery.workshop._extensions import extension_provider
    from livery.workshop._graph import affected_from_paths, step_widened_by_scope
    from livery.workshop._influence import Changes, select

    eff_base = base or "main"
    try:
        cur_branch = git.current_branch(root)
    except git.GitError:
        return ctx_all, decision
    if cur_branch in ("", eff_base):
        return ctx_all, decision
    try:
        branch_changed = tuple(
            p
            for p in git.changed_paths(root, eff_base)
            if not p.startswith(".workshop/")
        )
        branch_before = git.merge_base(root, eff_base)
    except git.GitError:
        return ctx_all, decision
    if not branch_changed:
        return ctx_all, decision
    aff = affected_from_paths(
        root, ctx_all.packages, branch_changed, before=branch_before
    )
    if aff is None:
        return ctx_all, decision
    b_hits, b_why = _proved.affected_recorded_items(
        root,
        branch_changed,
        before=branch_before,
        bases=(_proved.MAIN,) if has_primary else (),
        legs=(),
        local=True,
    )
    woken_pkgs: set[str] = set()
    keep_all_tests = False
    if b_why:
        classification = _plan._classify_changes(  # pyright: ignore[reportPrivateUsage]
            root,
            ctx_all.packages,
            branch_changed,
            before=branch_before,
            fetch_reads=False,
        )
        keep_all_tests = not classification.skip_test
    elif b_hits:
        for rec, tgt in candidates:
            if tgt != "." and any(
                item.startswith(tgt + "/") for item in b_hits.get(rec.name, ())
            ):
                woken_pkgs.add(tgt)
    affected_targets = (
        {pkg.path for pkg in aff.packages} | set(aff.examples) | woken_pkgs
    )
    iface_targets = (
        {pkg.path for pkg in aff.interface_packages} | set(aff.examples) | woken_pkgs
        if aff.interface_packages is not None
        else affected_targets
    )
    by_path = {pkg.path: pkg for pkg in ctx_all.packages}
    branch_changes = Changes(root, branch_changed, branch_before)
    kept_running: list[tuple[_steps.StepRecord, str, str]] = []
    narrowed_proved: set[str] = set()
    for rec, tgt, why_run in decision.running:
        if step_widened_by_scope(root, rec, aff):
            kept_running.append((rec, tgt, why_run))
            continue
        if tgt != ".":
            if tgt in aff.test_dependents and tgt not in woken_pkgs:
                dep_pkg = by_path.get(tgt)
                if aff.tests.get(tgt) == () and not b_why:
                    narrowed_proved.add(_proved.unit_id(rec.name, tgt))
                    continue
                if (
                    rec.phase == "test"
                    and dep_pkg is not None
                    and dep_pkg.test_selection == "on"
                    and has_primary
                    and not b_why
                ):
                    narrowed_proved.add(_proved.unit_id(rec.name, tgt))
                    continue
            targets = (
                iface_targets
                if getattr(rec, "dependency_surface", "") == "interface"
                else affected_targets
            )
            if (keep_all_tests and rec.phase == "test") or tgt in targets:
                kept_running.append((rec, tgt, why_run))
            else:
                narrowed_proved.add(_proved.unit_id(rec.name, tgt))
            continue
        if rec.inputs is None or rec.inputs.always:
            kept_running.append((rec, tgt, why_run))
            continue
        provider = (
            extension_provider(rec.extension, ctx_all.packages)
            if rec.extension != _steps.BASE_EXTENSION
            else ""
        )
        if _plan._provider_closure_touched(  # pyright: ignore[reportPrivateUsage]
            ctx_all.packages, provider, branch_changed
        ):
            kept_running.append((rec, tgt, why_run))
            continue
        try:
            sel = select(
                rec.inputs,
                branch_changes,
                provider=provider,
                packages=ctx_all.packages or None,
            )
        except Exception:
            kept_running.append((rec, tgt, why_run))
            continue
        if sel.runs:
            kept_running.append((rec, tgt, why_run))
        else:
            narrowed_proved.add(_proved.unit_id(rec.name, tgt))
    ctx_all = replace(
        ctx_all,
        changes=branch_changes,
        test_only_packages=ctx_all.test_only_packages | aff.test_dependents,
    )
    if not narrowed_proved:
        return ctx_all, decision
    merged_proved = _keep_whole_package_tests_atomic(
        ctx_all.packages, candidates, decision.proved | narrowed_proved
    )
    reopened = [
        item
        for item in decision.running
        if _proved.unit_id(item[0].name, item[1]) in narrowed_proved
        and _proved.unit_id(item[0].name, item[1]) not in merged_proved
    ]
    if reopened:
        kept_ids = {_proved.unit_id(r.name, t) for r, t, _ in kept_running}
        for item in reopened:
            if _proved.unit_id(item[0].name, item[1]) not in kept_ids:
                kept_running.append(item)
    skipped_count = len(decision.running) - len(kept_running)
    if skipped_count > 0:
        print(
            f"  branch: narrowed against origin/{eff_base}; skipping"
            f" {skipped_count} unaffected unit(s) (pass --full for all)"
        )
        decision = replace(
            decision,
            proved=merged_proved,
            running=tuple(kept_running),
        )
    return ctx_all, decision


def _proved_decision(
    root: Path,
    *,
    run: RunContext | None,
    trigger: str,
    shard: Shard,
    pre_fix: Callable[[], None] | None = None,
    announce_runner_skips: bool = False,
    role: str = "",
    base: str = "main",
    narrow_branch: bool = True,
) -> tuple[PhaseContext, Any, Any] | None:
    """Compute the proved-record gate decision, or ``None`` when no rows exist."""
    from livery.workshop import _proved

    try:
        ctx_all = _context(
            root=root if (root / "workshop.toml").is_file() else None,
            trigger=trigger,
            shard=shard,
            announce_runner_skips=announce_runner_skips,
        )
        candidates = (
            _candidate_units(ctx_all, role=role) if role else _candidate_units(ctx_all)
        )
        if not candidates:
            return None
        plat = _proved.current_platform(run.leg if run is not None else "", root=root)
        primary, branch_rows, why = _proved.lookup_proved_rows_for_decision(
            root,
            run=run,
            platform=plat,
            step_variants={rec.name: rec.variants for rec, _ in candidates},
        )
        if not primary and not branch_rows:
            if why and run is not None:
                print(f"  proved: {why}; falling back")
            return None
        if pre_fix is not None:
            pre_fix()
            ctx_all = _context(
                root=root if (root / "workshop.toml").is_file() else None,
                trigger=trigger,
                shard=shard,
            )
            candidates = (
                _candidate_units(ctx_all, role=role)
                if role
                else _candidate_units(ctx_all)
            )
        import os

        has_pinned_scope = bool(os.environ.get("WORKSHOP_PINNED_SCOPE", "").strip())
        # On a sharded leg — or any leg whose scope and tool subset were planned
        # ahead of time by `ci.plan` (`WORKSHOP_PINNED_SCOPE`) — hosted runner
        # pools routinely serve adjacent ImageVersion builds side-by-side during
        # rollouts, so decisions match OS family and Python minor (matching
        # `ci.plan`) instead of per-VM image.
        decision = _proved.decide_units(
            ctx_all,
            candidate_units=candidates,
            primary_rows=primary,
            branch_rows=branch_rows,
            platform=plat,
            exact_image=run is not None and shard == ONE and not has_pinned_scope,
            run=run,
            leg=run.leg if run is not None else "",
        )
        eff_base = base or "main"
        if decision.proved:
            proved_tests = [
                (rec, tgt)
                for rec, tgt in candidates
                if rec.phase == "test"
                and _proved.unit_id(rec.name, tgt) in decision.proved
            ]
            if proved_tests:
                changed_paths: tuple[str, ...] = ()
                if run is not None and run.event == "pull_request" and run.base_ref:
                    try:
                        changed_paths = tuple(
                            p
                            for p in git.changed_paths(root, run.base_ref)
                            if not p.startswith(".workshop/")
                        )
                    except git.GitError:
                        changed_paths = ()
                elif run is None:
                    try:
                        changed_paths = tuple(
                            p
                            for p in git.changed_paths(root, eff_base)
                            if not p.startswith(".workshop/")
                        )
                    except git.GitError:
                        changed_paths = ()
                if changed_paths:
                    bases = (
                        tuple(dict.fromkeys((_proved.MAIN, _proved.leg_base(run))))
                        if run is not None
                        else ((_proved.MAIN,) if primary else ())
                    )
                    legs = (_proved.leg_key(run),) if run is not None else ()
                    before_ref = ""
                    base_name = (
                        run.base_ref
                        if run is not None
                        and run.event == "pull_request"
                        and run.base_ref
                        else (eff_base if run is None else "")
                    )
                    if base_name:
                        try:
                            before_ref = git.merge_base(root, base_name)
                        except git.GitError:
                            before_ref = ""
                    item_hits, item_why = _proved.affected_recorded_items(
                        root,
                        changed_paths,
                        before=before_ref,
                        bases=bases,
                        legs=legs,
                        local=run is None,
                    )
                    woke: list[tuple[_steps.StepRecord, str, str]] = []
                    if item_why:
                        woke = [
                            (
                                rec,
                                tgt,
                                f"recorded item read-sets unavailable ({item_why})",
                            )
                            for rec, tgt in proved_tests
                        ]
                    elif item_hits:
                        for rec, tgt in proved_tests:
                            hit_items = item_hits.get(rec.name, ())
                            if any(item.startswith(tgt + "/") for item in hit_items):
                                woke.append(
                                    (rec, tgt, "recorded item read changed path")
                                )
                    if woke:
                        woke_ids = {
                            _proved.unit_id(rec.name, tgt) for rec, tgt, _ in woke
                        }
                        decision = replace(
                            decision,
                            proved=frozenset(decision.proved - woke_ids),
                            running=(*decision.running, *woke),
                        )
        if run is None and narrow_branch and decision.running:
            ctx_all, decision = _narrow_branch_decision(
                root,
                ctx_all,
                candidates,
                decision,
                base=eff_base,
                has_primary=bool(primary),
            )
        return ctx_all, decision, plat
    except Exception as error:
        print(f"  proved: decision failed ({error}); falling back")
        return None


def _sibling_scope(root: Path, run: RunContext) -> Any:
    """Read a passing sibling shard's scope on attempt > 1 when present locally."""
    from livery import git
    from livery.workshop import _metrics, _scope
    from livery.workshop._shard import platform_leg

    if not run.run_id or not run.leg or run.shard.count <= 1:
        return None
    if not run.attempt.isdigit() or int(run.attempt) <= 1:
        return None
    own_slug = git.slug(run.leg)
    own_platform = git.slug(platform_leg(run.leg))
    for slug, leg_dir in _metrics.run_leg_dirs(root):
        if slug == own_slug or git.slug(platform_leg(slug)) != own_platform:
            continue
        row, why = _metrics.read_leg_json(leg_dir, _metrics.ROW_FILE)
        if why or row is None:
            continue
        raw_scope = row.get("scope")
        if not isinstance(raw_scope, Mapping):
            continue
        kind = str(raw_scope.get("scope", "") or "")
        if not kind:
            continue
        raw_pkgs = raw_scope.get("packages") or ()
        packages = tuple(str(p) for p in raw_pkgs) if isinstance(raw_pkgs, list) else ()
        return _scope.LegScope(
            kind,
            packages,
            leg=str(raw_scope.get("leg", "") or slug),
            base_tree=str(raw_scope.get("base_tree", "") or ""),
            branch=str(raw_scope.get("branch", "") or ""),
        )
    return None


def _planned_scope(root: Path, run: RunContext) -> Any:
    """Read the narrowing scope `ci.plan` pinned via env or ``plan-meta/plan.json``."""
    import os

    from livery.workshop import _scope
    from livery.workshop._shard import platform_leg, read_planned_scope

    raw_env = os.environ.get("WORKSHOP_PINNED_SCOPE", "").strip()
    if raw_env:
        base_leg = platform_leg(run.leg) if run.leg else ""
        if raw_env == _scope.FULL:
            return _scope.LegScope(_scope.FULL, (), leg=base_leg)
        if raw_env == _scope.NOTHING:
            return _scope.LegScope(_scope.NOTHING, (), leg=base_leg)
        if raw_env.startswith(f"{_scope.AFFECTED}:"):
            pkgs = tuple(
                p.strip() for p in raw_env.split(":", 1)[1].split(",") if p.strip()
            )
            return _scope.LegScope(_scope.AFFECTED, pkgs, leg=base_leg)
    if not run.leg or run.shard.count <= 1:
        return None
    planned, why = read_planned_scope(root, run.run_id, run.leg)
    if why:
        print(f"  proved: plan-meta scope unreadable ({why}); deciding locally")
        return None
    return planned


def _keep_whole_package_tests_atomic(
    packages: Sequence[Package],
    candidates: Sequence[tuple[_steps.StepRecord, str]],
    skip_units: frozenset[str] | set[str],
) -> frozenset[str]:
    """Ensure whole-package (``test_selection != "on"``) test steps run atomically.

    When a package has multiple eligible ``phase == "test"`` steps (for example
    a hybrid binding package with both a native test runner and pytest) and any
    eligible step is not in *skip_units*, remove every ``phase == "test"`` unit
    ID for that package from *skip_units* so its coverage ``Unit`` row is never
    left incomplete or empty.
    """
    from livery.workshop import _proved

    selectable = {pkg.path for pkg in packages if pkg.test_selection == "on"}
    unproved_whole = {
        tgt
        for rec, tgt in candidates
        if rec.phase == "test"
        and tgt not in selectable
        and _proved.unit_id(rec.name, tgt) not in skip_units
    }
    if not unproved_whole:
        return frozenset(skip_units)
    return frozenset(
        uid
        for uid in skip_units
        if not (
            (sep := uid.partition("@"))[1]
            and sep[2] in unproved_whole
            and any(
                rec.phase == "test" and rec.name == sep[0] and tgt == sep[2]
                for rec, tgt in candidates
            )
        )
    )


def _record_skipped_whole_packages(
    root: Path,
    packages: Sequence[Package],
    candidates: Sequence[tuple[_steps.StepRecord, str]],
    skip_units: frozenset[str],
    *,
    running_test_pkgs: set[str],
    known_item_fingerprints: Mapping[str, str] | None = None,
    leg: str = "",
) -> None:
    """Record whole-package suites and selectable items skipped via proved verdicts."""
    from livery.workshop import _proved
    from livery.workshop._packages import WORKSPACE_TESTS, workspace_suite
    from livery.workshop._runners import filter_test_files_for_leg
    from livery.workshop._sdk_host import discover_step_units_map

    unit_by_path: dict[str, Package] = {pkg.path: pkg for pkg in packages}
    if any(rec.phase == "test" and tgt == WORKSPACE_TESTS for rec, tgt in candidates):
        ws = workspace_suite(root)
        if ws is not None:
            unit_by_path[WORKSPACE_TESTS] = ws
    selectable = {
        path for path, pkg in unit_by_path.items() if pkg.test_selection == "on"
    }
    all_whole = {
        tgt for rec, tgt in candidates if rec.phase == "test" and tgt not in selectable
    }
    skipped_whole = sorted(
        tgt
        for tgt in all_whole - running_test_pkgs
        if all(
            _proved.unit_id(rec.name, tgt) in skip_units
            for rec, t in candidates
            if rec.phase == "test" and t == tgt
        )
    )
    skipped: dict[str, str] = dict.fromkeys(skipped_whole, "")
    narrowed = False
    skipped_selectable = [
        (rec.name, tgt)
        for rec, tgt in candidates
        if rec.phase == "test"
        and tgt in selectable
        and _proved.unit_id(rec.name, tgt) in skip_units
    ]
    if skipped_selectable:
        target_suites = [
            unit_by_path[tgt]
            for tgt in dict.fromkeys(tgt for _, tgt in skipped_selectable)
            if tgt in unit_by_path
        ]
        by_step = discover_step_units_map(root, target_suites, phase="test")
        fps = known_item_fingerprints or {}
        for step_name, tgt in skipped_selectable:
            items = [it for it in by_step.get(step_name, {}).get(tgt, ()) if it != tgt]
            if not items:
                continue
            suite_pkg = unit_by_path[tgt]
            if items and leg:
                items = list(
                    filter_test_files_for_leg(root, suite_pkg, items, leg=leg)[0]
                )
            for item in items:
                skipped.setdefault(item, fps.get(item, ""))
                narrowed = True
    if skipped:
        _proved.record_ran_items(root, skipped=skipped, narrowed=narrowed)


def _align_with_sibling(
    ctx_all: PhaseContext,
    proved_units: frozenset[str],
    running_units: Sequence[tuple[_steps.StepRecord, str, str]],
    sibling: Any,
    *,
    proving_branch: str,
) -> tuple[frozenset[str], bool, str, tuple[str, ...], str]:
    """Align test-phase units with *sibling*'s scope so shards partition one set."""
    from livery.workshop import _proved, _scope

    candidates = _candidate_units(ctx_all)
    test_units = [(rec, tgt) for rec, tgt in candidates if rec.phase == "test"]
    non_test_running = [
        (rec, tgt) for rec, tgt, _ in running_units if rec.phase != "test"
    ]
    skip_units = set(proved_units)
    branch = sibling.branch or proving_branch

    if sibling.scope == _scope.FULL:
        for rec, tgt in test_units:
            skip_units.discard(_proved.unit_id(rec.name, tgt))
        return frozenset(skip_units), False, _scope.FULL, (), branch

    if sibling.scope == _scope.AFFECTED:
        wanted = set(sibling.packages)
        for rec, tgt, why_run in running_units:
            if rec.phase == "test" and "recorded item" in why_run:
                wanted.add(tgt)
        for rec, tgt in test_units:
            uid = _proved.unit_id(rec.name, tgt)
            if tgt in wanted:
                skip_units.discard(uid)
            else:
                skip_units.add(uid)
        atomic_skip = _keep_whole_package_tests_atomic(
            getattr(ctx_all, "packages", ()), candidates, skip_units
        )
        return (
            atomic_skip,
            False,
            _scope.AFFECTED,
            tuple(sorted(wanted)),
            branch,
        )

    for rec, tgt in test_units:
        skip_units.add(_proved.unit_id(rec.name, tgt))
    skip_gate = sibling.scope == _scope.VERIFIED and not non_test_running
    return frozenset(skip_units), skip_gate, sibling.scope, (), branch


def _refuse_both(fix: bool, safe_fix: bool) -> None:
    if fix and safe_fix:
        fail(
            "--fix and --safe-fix are two answers to one question: --fix"
            " applies every safe fix, --safe-fix withholds the"
            " code-removing ones. Pass one."
        )


#: The contract key that lets CI's check legs run the scoped gate.
AFFECTED_LEGS_KEY = "affected-legs"


def affected_legs(root: Path) -> bool:
    """The contract's ``[ci] affected-legs``; false when undeclared.

    The contract's judge holds the value to a boolean: the legs either
    narrow or they do not, and a stray string would read as true.
    """
    from livery.workshop._contract import load_contract

    ci = load_contract(root / "workshop.toml").get("ci") or {}
    return bool(ci.get(AFFECTED_LEGS_KEY, False))


def ci_affected_base(root: Path, run: RunContext | None) -> str:
    """The base branch a pull request's check leg narrows against, or empty.

    Empty outside CI, when the contract does not declare
    ``[ci] affected-legs``, on any event but a pull request, and when
    the payload names no base.
    """
    if run is None or not affected_legs(root):
        return ""
    if run.event == "push":
        return ""
    if run.event != "pull_request":
        print(
            f"  affected-legs: a {run.event or 'non pull request'} run pays"
            " the full gate"
        )
        return ""
    if not run.base_ref:
        print("  affected-legs: the event payload names no base branch; full gate")
        return ""
    return run.base_ref


def ci_changes(root: Path) -> Changes | None:
    """What this CI run changed against the base it measures from; None for everything.

    A pull request's run in a workspace that declares ``[ci]
    affected-legs`` measures from its base branch: the paths changed
    since the merge base with ``origin/<base>``, committed or not, with
    that merge base, so a ``widen`` reference can read a file as it
    was. None at a desk, on any other event, without
    ``affected-legs``, and when git cannot answer; the run then judges
    everything, and the line printed says why.
    """
    from livery.workshop._ci_context import run_context
    from livery.workshop._influence import Changes

    run = run_context()
    base = ci_affected_base(root, run) if run is not None else ""
    if not base:
        return None
    try:
        git.fetch(root)
        paths = tuple(
            p for p in git.changed_paths(root, base) if not p.startswith(".workshop/")
        )
        before = git.merge_base(root, base)
    except git.GitError as error:
        print(
            f"  affected-legs: no diff against origin/{base}; everything is"
            f" judged ({error})"
        )
        return None
    return Changes(root, paths, before)


@task(rehearse=True)
def check(
    *paths: str,
    full: Annotated[bool, doc("run everything, whatever the record proves")] = False,
    fix: Forward[bool] = False,
    safe_fix: Annotated[
        bool, doc("fix, removing no code: safe for an edit in flight")
    ] = False,
    base: Annotated[str, doc("the branch the chain's root is taken from")] = "main",
    trigger: Annotated[
        str, doc("run the tests of this CI trigger, scheduled say")
    ] = "",
    shard: Annotated[
        str,
        doc("run this shard's share of a sharded check leg: <i>of<n>, such as 2of4"),
    ] = "",
    role: Annotated[
        str,
        doc(
            "filter gate steps by role: 'base' (the steps that vary over nothing)"
            " or 'test' (platform-dependent)"
        ),
    ] = "",
) -> None:
    """Run the gate: every registered step, the rewriters first under --fix.

    With *paths*, exactly those files are checked, or the files under
    those directories: every step whose claims reach one of them runs
    over them and no other, a step without claims does not run, and
    nothing is recorded as proved. ``--safe-fix`` runs the fixers in
    their in-flight mode, which removes no code, and refuses beside
    ``--fix``. ``--trigger`` hands a CI trigger to the test phase, which
    selects that trigger's tests instead of ``pull-request``'s.

    ``--shard`` names the shard of a sharded check leg this run is,
    ``2of4``: a step that reads the shard runs its share, every other
    step runs on the first shard alone, and the walk names each step
    it leaves there. Inside CI the leg's label names the shard and the
    flag is not needed. A sharded run records no tree as proved, since
    a share of the gate ran. A shard outside the form, ``0of2``,
    refuses naming it.

    On a machine and inside CI, the gate reads the proved record
    (`livery.workshop._proved`): each unit whose inputs match an
    existing green row for this platform is skipped, and every unproved
    unit runs and records its verdict. ``--full`` runs everything
    whatever the record says. On a push to ``main``, matched branch rows
    are copied onto ``proved/main/<leg>`` so an already-proved tree
    skips the gate.

    ``--fix`` runs format and lint in their fix modes: each prints
    what it found, rewrites what is mechanical, and still fails on
    what is not. The two rewrite the same files, so under ``--fix``
    they run one after the other before the rest of the gate.

    ``--fix`` refuses inside CI: a runner's checkout is judged,
    never rewritten, because a fix there mutates a copy nobody
    keeps and hides the finding from the verdict. Run the fix
    locally and push the result.

    On a machine the state store is read from what the last ``sync``
    or ``start`` fetched ([livery.git.fetched_snapshot][]):
    nothing the gate runs reaches origin, and a checkout the store was
    never fetched into roots its chain on a full gate and says so.
    Inside CI the legs read the store as the run's own snapshot.
    """
    from contextlib import nullcontext

    from livery.git import fetched_snapshot
    from livery.workshop._ci_context import run_context
    from livery.workshop._steps import arguments_refusal, split_arguments

    _refuse_both(fix, safe_fix)
    chosen = _current_shard(shard)
    paths, arguments = split_arguments(paths)
    if arguments:
        verb = f"{footman.prog()} check"
        fail(arguments_refusal(verb, _steps.steps_by_name().values()))
    if paths:
        _check_files(
            paths, fix=fix or safe_fix, safe=safe_fix, trigger=trigger, shard=chosen
        )
        return
    root = workspace_root()
    if root is not None and run_context() is None and not full:
        from livery.workshop._sync import ensure_fresh_desk_mirror

        ensure_fresh_desk_mirror(root, base=base)
    scope = (
        fetched_snapshot(state_store(root))
        if root is not None and run_context() is None
        else nullcontext()
    )
    with scope:
        _run_check(
            full=full,
            fix=fix or safe_fix,
            base=base,
            trigger=trigger,
            safe=safe_fix,
            shard=chosen,
            role=role,
        )


def named_files(root: Path, paths: tuple[str, ...]) -> tuple[str, ...]:
    """*paths* as the files they name, root-relative: a file, or a directory's files.

    A directory stands for the files git holds under it, tracked or
    untracked and not ignored, or every file under it outside a git
    checkout. A path outside the root, or naming nothing, is left out.
    """
    found: set[str] = set()
    for path in paths:
        target = Path(path).resolve()
        try:
            relative = target.relative_to(root.resolve()).as_posix()
        except ValueError:
            continue
        if target.is_file():
            found.add(relative)
        elif target.is_dir():
            try:
                found.update(git.ls_files(root, relative, others=True))
            except git.GitError:
                found.update(
                    p.relative_to(root.resolve()).as_posix()
                    for p in target.rglob("*")
                    if p.is_file()
                )
    return tuple(sorted(name for name in found if (root / name).is_file()))


def _in_workspace(root: Path, path: str) -> bool:
    """Whether *path* is a file or a directory under *root*."""
    if not path:
        return False
    target = Path(path).resolve()
    return target.is_relative_to(root.resolve()) and target.exists()


def _named_tests(
    root: Path,
    packages: tuple[Package, ...],
    suite: Package | None,
    files: tuple[str, ...],
) -> dict[str, tuple[str, ...]]:
    """Per-unit narrowed test files derived from explicitly named *files*.

    When every named file for a member package (or for the workspace's
    ``tests/`` suite) belongs to its test tree and at least one is a
    test file, map that unit's path to those sorted root-relative test
    files so test steps run only what was named. When a package
    directory, a source file, or only test-support files (such as
    ``conftest.py``) are named for a unit, leave that unit unnarrowed so
    its whole test suite runs.
    """
    from livery.workshop._categories import TEST, TEST_SUPPORT, category_of
    from livery.workshop._packages import WORKSPACE_TESTS
    from livery.workshop._provenance import unit_of

    prefix = f"{WORKSPACE_TESTS}/"
    test_files: dict[str, list[str]] = {}
    has_non_test: set[str] = set()
    for name in files:
        unit, inside = unit_of(root, packages, name)
        if unit is None:
            continue
        if unit == suite:
            if not name.startswith(prefix):
                continue
        elif unit not in packages:
            continue
        category = category_of(unit, inside).name
        if category == TEST:
            test_files.setdefault(unit.path, []).append(name)
        elif category != TEST_SUPPORT:
            has_non_test.add(unit.path)
    return {
        key: tuple(sorted(paths))
        for key, paths in test_files.items()
        if paths and key not in has_non_test
    }


def _unmaterialized_sparse_targets(root: Path, unknown: Sequence[str]) -> list[str]:
    """Return *unknown* paths that match unmaterialized packages in an active cone."""
    if not git.is_sparse_checkout(root):
        return []
    try:
        packages = discover_packages(root)
    except ValueError:
        return []
    from livery.workshop._sparse import is_package_materialized

    unmaterialized = [pkg.path for pkg in packages if not is_package_materialized(pkg)]
    if not unmaterialized:
        return []
    root_resolved = root.resolve()
    matched: list[str] = []
    for raw in unknown:
        try:
            rel = Path(raw).resolve().relative_to(root_resolved).as_posix()
        except ValueError:
            rel = raw.strip().replace("\\", "/").strip("/")
        if any(
            rel == pkg_path
            or rel.startswith(f"{pkg_path}/")
            or pkg_path.startswith(f"{rel}/")
            for pkg_path in unmaterialized
        ):
            matched.append(raw)
    return matched


def _ci_fix_allowed(root: Path | None) -> bool:
    """Whether ``--fix`` is permitted inside CI.

    CI check jobs judge a checkout and never rewrite it. Automated write
    workflows (such as ``workflow.update`` running under ``scheduled-write``)
    commit and push their changes on a reserved ``workflow/`` branch; they opt
    in via ``LIVERY_ALLOW_CI_FIX=1`` or by running on a ``workflow/`` branch.
    """
    import os

    if os.environ.get("LIVERY_ALLOW_CI_FIX"):
        return True
    if root is not None and (root / ".git").exists():
        try:
            branch = git.current_branch(root)
        except Exception:
            return False
        if branch.startswith("workflow/"):
            return True
    return False


def _check_files(
    paths: tuple[str, ...],
    *,
    fix: bool,
    safe: bool,
    trigger: str,
    shard: Shard = ONE,
    judge: bool = True,
    only: frozenset[str] | None = None,
    arguments: tuple[str, ...] = (),
    inputs: Mapping[str, Mapping[str, object]] = GATE_INPUTS,
) -> None:
    """The gate over the named files: the walk narrowed to them, nothing recorded.

    A person's path that names nothing in the workspace refuses, since
    running nothing there would pass: a typo, or a tool's own argument
    after ``--``, which the steps never pass through. The post-edit
    hook, which judges nothing, may name a file already deleted.
    """
    import os

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    if fix and os.environ.get("CI") and not _ci_fix_allowed(root):
        fail(
            "check --fix inside CI: the runner's checkout is judged, never rewritten."
            f" Run `{footman.prog()} check --fix` locally and push the result."
        )
    if judge:
        unknown = [path for path in paths if not _in_workspace(root, path)]
        if unknown:
            unmat = _unmaterialized_sparse_targets(root, unknown)
            if unmat:
                listed = " ".join(unmat)
                fail(
                    f"sparse cone active: {', '.join(unmat)} is not materialized on"
                    f" disk; run `{footman.prog()} sparse.add {listed}` or"
                    f" `{footman.prog()} sparse.reset` first"
                )
            fail(
                "not a file or directory in the workspace:"
                f" {', '.join(unknown)}. Name files or directories; a step's"
                " own verb hands its tool the words after --:"
                f" `{footman.prog()} <phase>.<step> <paths> -- <words>`."
            )
    files = named_files(root, paths)
    if not files:
        print("  nothing to check: no file under the named paths")
        return
    from livery.workshop import _proved
    from livery.workshop._packages import workspace_suite
    from livery.workshop._provenance import unit_of

    packages = _packages()
    holders = {unit_of(root, packages, name)[0] for name in files}
    # The packages holding a named file, and the workspace's tests unit
    # when a root file is named; the unit of a root without tests is no
    # package, and joins no subset.
    subset = [package for package in packages if package in holders]
    suite = workspace_suite(root)
    if suite is not None and suite in holders:
        subset.append(suite)
    tests = _named_tests(root, packages, suite, files)
    ctx = _context(
        subset=tuple(subset),
        fix=fix,
        files=files,
        tests=tests,
        safe=safe,
        trigger=trigger,
        shard=shard,
        arguments=arguments,
    )
    if judge:
        with _proved.without_item_selection():
            walk(ctx, judge=judge, only=only, inputs=inputs)
    else:
        walk(ctx, judge=judge, only=only, inputs=inputs)


def run_steps(
    names: tuple[str, ...],
    paths: tuple[str, ...] = (),
    *,
    fix: bool = False,
    safe_fix: bool = False,
    trigger: str = "",
    shard: str = "",
    arguments: tuple[str, ...] = (),
) -> None:
    """Run the steps *names* through the walk: a generated verb's body.

    Over the named paths, or the whole workspace; nothing is recorded
    as proved, since a part of the gate ran. *arguments*, the words
    after ``--`` on a step's own verb, reach that step's tool. *shard*
    is the ``--shard`` flag's text, read as `check` reads it. The
    phases take the verb's inputs
    ([livery.workshop._quality.VERB_INPUTS][]), not the gate's.
    """
    import os

    _refuse_both(fix, safe_fix)
    if (
        (fix or safe_fix)
        and os.environ.get("CI")
        and not _ci_fix_allowed(workspace_root())
    ):
        fail(
            "a fix inside CI: the runner's checkout is judged, never rewritten."
            f" Run `{footman.prog()} check --fix` locally and push the result."
        )
    chosen = _current_shard(shard)
    only = frozenset(names)
    if paths:
        _check_files(
            paths,
            fix=fix or safe_fix,
            safe=safe_fix,
            trigger=trigger,
            shard=chosen,
            only=only,
            arguments=arguments,
            inputs=VERB_INPUTS,
        )
        return
    context = _context(
        fix=fix or safe_fix,
        safe=safe_fix,
        trigger=trigger,
        shard=chosen,
        arguments=arguments,
        announce_runner_skips=True,
    )
    walk(context, only=only, inputs=VERB_INPUTS)


def run_phase_over(
    phase: str,
    packages: tuple[Package, ...],
    *,
    tests: Mapping[str, tuple[str, ...]] | None = None,
) -> None:
    """Run the steps of *phase* over *packages* whole; nothing recorded as proved.

    The gate's walk (`livery.workshop._quality.walk`) narrowed to the
    steps the extensions register for *phase*, and the steps they run
    after, over the named packages alone, with the gate's inputs. A
    package no step of the phase judges is skipped by the walk, and a
    phase with no step runs nothing. An extension runs a phase this
    way over packages the gate did not run it on. When *tests* names
    specific test items per package, only those items run and live
    per-item selection is bypassed so every requested item executes.
    Inside CI the leg's label names the shard the run is, as `check`
    reads it without the flag.
    """
    from livery.workshop import _proved
    from livery.workshop._packages import WORKSPACE_TESTS

    names = tuple(
        record.name
        for record in _steps.steps_by_name().values()
        if record.phase == phase
    )
    if not names:
        return
    include_workspace_tests = any(pkg.path == WORKSPACE_TESTS for pkg in packages)
    with _proved.without_item_selection():
        walk(
            _context(
                subset=packages,
                shard=_current_shard(),
                tests=tests,
                include_workspace_tests=include_workspace_tests,
            ),
            only=frozenset(names),
        )


def fix_files(paths: tuple[str, ...], *, safe: bool = True) -> None:
    """Run the gate's fixers over *paths*, judging nothing.

    Every step whose claims reach a file fixes it, and a file no claim
    reaches is left alone. *safe* keeps to the fixes a step marks
    safe, which never remove code an edit in flight still needs; an
    agent's post-edit hook runs it after each edit.
    """
    _check_files(paths, fix=True, safe=safe, trigger="", judge=False)


def _check_base(
    root: Path, run: RunContext, shard: Shard, *, full: bool, trigger: str
) -> None:
    """Run a base leg's share of the steps whose verdict is the same everywhere.

    The run's plan names the steps of each shard and the units the record
    already proves. Whole steps are split, never a step's files, so the
    walk itself runs as one shard of one and the shard's record names
    steps. The plan can be unreadable on one shard alone; that shard then
    runs every base step, so no step of the run goes unjudged, and its
    record says it ran one share of a whole it does not know, which the
    gate job refuses to fold.
    """
    from livery.workshop import _proved, _scope
    from livery.workshop._plan import read_run_plan
    from livery.workshop._shard import checkout_time, files_digest, leave_shard

    context = _context(
        root=root if (root / "workshop.toml").is_file() else None, trigger=trigger
    )
    plan, why = read_run_plan(
        root, run.run_id, expected_tree=_proved.head_tree_id(root)
    )
    dry = footman.dry_run()
    if not dry:
        _scope.write_marker(root, _scope.FULL, leg=run.leg)
    if plan is None or len(plan.base) != shard.count:
        reason = why or f"the plan has {len(plan.base) if plan else 0} base leg(s)"
        print(f"  {BASE_LEG}: every step runs here ({reason})")
        walk(context, record_proved=True, role=BASE_LEG)
        return
    mine = plan.base[shard.index - 1].steps
    if shard != ONE and not dry:
        leave_shard(
            root,
            shard=shard,
            digest=files_digest(name for one in plan.base for name in one.steps),
            items=mine,
            rows=(),
            before=checkout_time(root),
            attempt=run.attempt,
        )
    if not mine:
        say_skipped(f"{BASE_LEG}: the plan leaves no step to this leg")
        return
    fresh = (
        full
        or _current_trigger() in ("audit", "scheduled")
        or (run.event == "workflow_dispatch")
    )
    walk(
        context,
        only=frozenset(mine),
        skip_units=frozenset() if fresh else frozenset(plan.base_skip_units),
        record_proved=True,
        role=BASE_LEG,
    )


def _run_check(
    full: bool,
    fix: bool,
    base: str,
    trigger: str = "",
    safe: bool = False,
    shard: Shard = ONE,
    role: str = "",
) -> None:
    """The gate itself; `check` opens the state store's snapshot around it."""
    import os

    root_for_ci = workspace_root()
    if fix and os.environ.get("CI") and not _ci_fix_allowed(root_for_ci):
        fail(
            "check --fix inside CI: the runner's checkout is judged,"
            " never rewritten. A fix here would mutate a copy nobody"
            " keeps and hide the finding from the verdict. Run"
            f" `{footman.prog()} check --fix` locally and push the result."
        )
    from livery.workshop import _proved, _scope
    from livery.workshop._ci_context import run_context

    eff_base = base or "main"
    if full and root_for_ci is not None and git.is_sparse_checkout(root_for_ci):
        fail(
            f"sparse cone active: cannot run `{footman.prog()} check --full` on a"
            f" partial checkout; run `{footman.prog()} sparse.reset` first"
        )
    dry = footman.dry_run()
    if root_for_ci is not None and not dry:
        _proved.clear_ran_items(root_for_ci)
    run = run_context()
    if root_for_ci is not None and run is not None and not dry:
        _leave_empty_share(root_for_ci, shard, attempt=run.attempt)
    eff_role = _effective_role(role)
    if eff_role == BASE_LEG and root_for_ci is not None and run is not None:
        _check_base(root_for_ci, run, shard, full=full, trigger=trigger)
        return
    # Audit and manual dispatch pay the whole gate: the proved record is set
    # aside so an audit or explicit dispatch proves the checkout fresh.
    scheduled = _current_trigger() in ("audit", "scheduled")
    dispatched = run is not None and run.event == "workflow_dispatch"
    if scheduled:
        print(f"  {_current_trigger()}: the whole gate, the proved record set aside")
    elif dispatched:
        print("  dispatched: the whole gate, the proved record set aside")
    if (
        not (full or scheduled or dispatched)
        and root_for_ci is not None
        and run is not None
    ):
        from livery.workshop._plan import read_run_plan
        from livery.workshop._shard import platform_leg

        sibling = _sibling_scope(root_for_ci, run) if shard != ONE else None
        if sibling is None:
            head_tree = ""
            try:
                head_tree = _proved.head_tree_id(root_for_ci)
            except Exception:
                head_tree = ""
            run_plan, _plan_why = read_run_plan(
                root_for_ci, run.run_id, expected_tree=head_tree
            )
            if run_plan is not None:
                ctx_all = _context(
                    root=root_for_ci
                    if (root_for_ci / "workshop.toml").is_file()
                    else None,
                    trigger=trigger,
                    shard=shard,
                )
                base_leg = platform_leg(run.leg) if run.leg else ""
                leg_plan = run_plan.legs.get(base_leg)
                if leg_plan is not None:
                    l_cands = (
                        _candidate_units(ctx_all, role=eff_role)
                        if eff_role
                        else _candidate_units(ctx_all)
                    )
                    l_skip = _keep_whole_package_tests_atomic(
                        ctx_all.packages, l_cands, frozenset(leg_plan.skip_units)
                    )
                    all_l_test_pkgs = {
                        tgt for rec, tgt in l_cands if rec.phase == "test"
                    }
                    run_l_test_pkgs = {
                        tgt
                        for rec, tgt in l_cands
                        if rec.phase == "test"
                        and _proved.unit_id(rec.name, tgt) not in l_skip
                    }
                    marker_scope: str = leg_plan.scope
                    marker_pkgs = leg_plan.packages
                    if marker_scope == _scope.AFFECTED and not run_l_test_pkgs:
                        marker_scope = _scope.NOTHING
                        marker_pkgs = ()
                    elif (
                        marker_scope == _scope.AFFECTED
                        and all_l_test_pkgs
                        and run_l_test_pkgs >= all_l_test_pkgs
                    ):
                        marker_scope = _scope.FULL
                        marker_pkgs = ()
                    elif marker_scope == _scope.AFFECTED:
                        marker_pkgs = tuple(sorted(run_l_test_pkgs))
                    if not dry:
                        _scope.write_marker(
                            root_for_ci,
                            marker_scope,
                            marker_pkgs,
                            leg=run.leg,
                            branch=leg_plan.proving_branch,
                        )
                    if leg_plan.scope in (_scope.NOTHING, _scope.VERIFIED) or (
                        l_cands
                        and all(
                            _proved.unit_id(rec.name, tgt) in l_skip
                            for rec, tgt in l_cands
                        )
                    ):
                        say_skipped(
                            f"proved: {leg_plan.leg} has no units to run"
                            " (from RunPlan); skipping the gate"
                        )
                        return
                    if not dry:
                        flat_fps = {
                            item: fp
                            for by_item in leg_plan.skipped_fingerprints.values()
                            for item, fp in by_item.items()
                        }
                        _record_skipped_whole_packages(
                            root_for_ci,
                            ctx_all.packages,
                            l_cands,
                            l_skip,
                            running_test_pkgs=run_l_test_pkgs,
                            known_item_fingerprints=flat_fps,
                            leg=run.leg,
                        )
                    walk(
                        ctx_all,
                        skip_units=l_skip,
                        record_proved=True,
                        role=eff_role,
                    )
                    return
        has_pinned_scope = bool(os.environ.get("WORKSHOP_PINNED_SCOPE", "").strip())
        planned = (
            _planned_scope(root_for_ci, run)
            if sibling is None and (shard != ONE or has_pinned_scope)
            else None
        )
        anchor = sibling if sibling is not None else planned
        decided = _proved_decision(
            root_for_ci, run=run, trigger=trigger, shard=shard, role=eff_role
        )
        if decided is not None or anchor is not None:
            proving_branch = ""
            if decided is not None:
                ctx_all, decision, plat = decided
                if _proved.leg_base(run) == _proved.MAIN and decision.copied:
                    proving_branch = next(
                        (
                            obs.branch
                            for obs in decision.copied
                            if obs.branch and obs.branch != _proved.MAIN
                        ),
                        "",
                    )
                    if not dry:
                        _proved.spool_proved_observations(
                            root_for_ci,
                            decision.copied,
                            base=_proved.MAIN,
                            leg=_proved.leg_key(run),
                            matched_branches=decision.matched_branches,
                            platform=plat,
                            exact_image=shard == ONE and not has_pinned_scope,
                        )
                        print(
                            f"  proved: spooled {len(decision.copied)} unit(s) from"
                            f" branch record for {_proved.FAMILY.name}/{_proved.MAIN}/"
                            f"{_proved.leg_key(run)}"
                        )
                proved_units = decision.proved
                running_units = decision.running
            else:
                ctx_all = _context(trigger=trigger, shard=shard)
                proved_units = frozenset()
                running_units = tuple(
                    (rec, tgt, "no row") for rec, tgt in _candidate_units(ctx_all)
                )
            if anchor is not None:
                if sibling is not None:
                    print(
                        f"  proved: rerun attempt {run.attempt} aligns test suites"
                        f" with passing sibling ({sibling.scope})"
                    )
                else:
                    print(
                        f"  proved: shard {shard} aligns test suites with"
                        f" plan/{run.run_id} ({anchor.scope})"
                    )
                skip_units, skip_gate, marker_scope, marker_pkgs, marker_branch = (
                    _align_with_sibling(
                        ctx_all,
                        proved_units,
                        running_units,
                        anchor,
                        proving_branch=proving_branch,
                    )
                )
                if skip_gate:
                    say_skipped(
                        "proved: passing sibling proved the gate; skipping the gate"
                    )
                    if not dry:
                        _scope.write_marker(
                            root_for_ci,
                            _scope.VERIFIED,
                            leg=run.leg,
                            branch=marker_branch,
                        )
                    return
                if not dry:
                    _scope.write_marker(
                        root_for_ci,
                        marker_scope,
                        marker_pkgs,
                        leg=run.leg,
                        branch=marker_branch,
                    )
                    a_cands = (
                        _candidate_units(ctx_all, role=eff_role)
                        if eff_role
                        else _candidate_units(ctx_all)
                    )
                    run_a_test_pkgs = {
                        tgt
                        for rec, tgt in a_cands
                        if rec.phase == "test"
                        and _proved.unit_id(rec.name, tgt) not in skip_units
                    }
                    _record_skipped_whole_packages(
                        root_for_ci,
                        ctx_all.packages,
                        a_cands,
                        skip_units,
                        running_test_pkgs=run_a_test_pkgs,
                        leg=run.leg,
                    )
                walk(ctx_all, skip_units=skip_units, record_proved=True, role=eff_role)
                return
            total_units = len(proved_units) + len(running_units)
            if not running_units:
                say_skipped(
                    f"proved: all {total_units} unit(s) proved green; skipping the gate"
                )
                if not dry:
                    _scope.write_marker(
                        root_for_ci,
                        _scope.VERIFIED,
                        leg=run.leg,
                        branch=proving_branch,
                    )
                return
            print(
                f"  proved: {len(proved_units)}/{total_units} unit(s) proved"
                f" green; running {len(running_units)} unit(s)"
            )
            for rec, tgt, why_run in running_units[:10]:
                print(f"    {rec.name}@{tgt}: {why_run}")
            if len(running_units) > 10:
                print(f"    ... and {len(running_units) - 10} more")
            d_cands = (
                _candidate_units(ctx_all, role=eff_role)
                if eff_role
                else _candidate_units(ctx_all)
            )
            all_test_pkgs = {tgt for rec, tgt in d_cands if rec.phase == "test"}
            running_test_pkgs = {
                tgt for rec, tgt, _ in running_units if rec.phase == "test"
            }
            selectable = {
                pkg.path for pkg in ctx_all.packages if pkg.test_selection == "on"
            }
            unproved_whole = running_test_pkgs - selectable
            if unproved_whole:
                effective_skip = frozenset(
                    uid
                    for uid in proved_units
                    if not (
                        (sep := uid.partition("@"))[1]
                        and sep[2] in unproved_whole
                        and any(
                            rec.phase == "test" and rec.name == sep[0] and tgt == sep[2]
                            for rec, tgt in d_cands
                        )
                    )
                )
            else:
                effective_skip = proved_units
            if not dry:
                if not running_test_pkgs:
                    _scope.write_marker(
                        root_for_ci,
                        _scope.NOTHING,
                        leg=run.leg,
                        branch=proving_branch,
                    )
                elif all_test_pkgs and running_test_pkgs >= all_test_pkgs:
                    _scope.write_marker(
                        root_for_ci,
                        _scope.FULL,
                        leg=run.leg,
                        branch=proving_branch,
                    )
                else:
                    _scope.write_marker(
                        root_for_ci,
                        _scope.AFFECTED,
                        tuple(sorted(running_test_pkgs)),
                        leg=run.leg,
                        branch=proving_branch,
                    )
                _record_skipped_whole_packages(
                    root_for_ci,
                    ctx_all.packages,
                    d_cands,
                    effective_skip,
                    running_test_pkgs=running_test_pkgs,
                    leg=run.leg,
                )
            walk(ctx_all, skip_units=effective_skip, record_proved=True, role=eff_role)
            return
    announced_skips = False
    if run is None and root_for_ci is not None:
        if full:
            print("  full: everything runs, whatever the record proves")
        else:
            pre_fix = (
                (
                    lambda: walk(
                        _context(fix=True, safe=safe, trigger=trigger, shard=shard),
                        judge=False,
                        role=eff_role,
                    )
                )
                if fix
                else None
            )
            announced_skips = True
            decided = _proved_decision(
                root_for_ci,
                run=None,
                trigger=trigger,
                shard=shard,
                pre_fix=pre_fix,
                announce_runner_skips=True,
                role=eff_role,
                base=eff_base,
            )
            if decided is not None:
                ctx_all, decision, _plat = decided
                total_units = len(decision.proved) + len(decision.running)
                if not decision.running:
                    say_skipped("proved: every unit is green already; nothing to run")
                    return
                print(
                    f"  proved: {len(decision.proved)}/{total_units} unit(s) proved"
                    f" green; running {len(decision.running)} unit(s)"
                )
                for rec, tgt, why_run in decision.running[:10]:
                    print(f"    {rec.name}@{tgt}: {why_run}")
                if len(decision.running) > 10:
                    print(f"    ... and {len(decision.running) - 10} more")
                walk(
                    ctx_all,
                    skip_units=decision.proved,
                    record_proved=shard == ONE,
                    role=eff_role,
                )
                return
    if root_for_ci is not None and run is not None and not dry:
        _scope.write_marker(root_for_ci, _scope.FULL, leg=run.leg)

    walk(
        _context(
            fix=fix,
            safe=safe,
            trigger=trigger,
            shard=shard,
            announce_runner_skips=not announced_skips,
        ),
        record_proved=(run is not None) or (shard == ONE),
        role=eff_role,
    )


def _current_trigger() -> str:
    """The trigger this process runs at; pull-request outside CI."""
    import os

    from livery.workshop._ci_context import TRIGGER_VARIABLE

    return os.environ.get(TRIGGER_VARIABLE, "pull-request")


def _leave_empty_share(root: Path, shard: Shard, *, attempt: str = "") -> None:
    """Leave the shard's record of an empty set, before the gate decides.

    The gate job's fold proves a platform's shards from the record each
    one leaves of what it partitioned, and the test step leaves that
    record only when it runs. A shard whose gate skips on the verified
    record, finds nothing affected, or reaches no suite leaves this one
    instead: no item, no durations row, the checkout's time as the
    bound, the same on every shard of the platform, so the fold folds
    the platform's skipped shards into one skipped leg. Each step that
    divides its items over the shards adds to it when the step runs. One shard of
    one leaves none. *attempt* is the run's attempt, recorded as the
    steps record it.
    """
    if shard == ONE:
        return
    leave_shard(
        root,
        shard=shard,
        digest=files_digest(()),
        items=(),
        rows=(),
        before=checkout_time(root),
        attempt=attempt,
    )


def _current_shard(given: str = "") -> Shard:
    """The shard this run is: *given* when there is one, else the CI leg's.

    *given* is the ``--shard`` flag's text, ``2of4``. Without it,
    inside CI, the leg's label ends in the shard
    ([livery.workshop._shard.shard_of][]), and a label without one is one
    shard of one; outside CI every run is one shard of one.

    Raises:
        Failed: When *given*, or the label's tail, spells no shard,
            naming it.
    """
    from livery.workshop._ci_context import LEG_VARIABLE, run_context

    if given:
        try:
            return Shard.parse(given)
        except ValueError as error:
            fail(str(error))
    run = run_context()
    if run is None:
        return ONE
    try:
        return shard_of(run.leg)
    except ValueError as error:
        fail(f"{LEG_VARIABLE}={run.leg}: {error}")


def say_skipped(text: str) -> None:
    """Print a skip, and put it on the timeline as an event.

    Work left undone because something already proves it is the one thing
    an account of a run must not show as merely fast: a gate that skipped
    and a gate that flew look identical from outside. The printed line is
    unchanged, so a log reads as it always did, and the mark is what makes
    the picture honest about why a leg was quick.

    Marks only inside a task, since that is where a timeline exists; a
    plain call outside a run prints and nothing more.
    """
    print(f"  {text}")
    if footman.current().in_task:
        footman.mark(f"skipped: {text}")


def _git_identity(root: Path) -> str:
    """Who is accepting: the git identity, or the user name the shell has."""
    import os

    return git.config_get(root, "user.name") or os.environ.get("USER", "unknown")


def check_workspace(
    *paths: str,
    full: bool = False,
    fix: bool = False,
    safe_fix: bool = False,
    base: str = "main",
    trigger: str = "",
    shard: str = "",
) -> None:
    """Run the workspace gate; thin public alias of `check`."""
    kwargs: dict[str, Any] = {"full": full, "fix": fix, "base": base}
    if safe_fix:
        kwargs["safe_fix"] = safe_fix
    if trigger:
        kwargs["trigger"] = trigger
    if shard:
        kwargs["shard"] = shard
    check(*paths, **kwargs)


def proved_decision(
    root: Path,
    *,
    run: RunContext | None,
    trigger: str,
    shard: Shard,
    pre_fix: Callable[[], None] | None = None,
    base: str = "main",
    narrow_branch: bool = True,
) -> tuple[PhaseContext, Any, Any] | None:
    """Compute the proved-record gate decision; public alias of `_proved_decision`."""
    return _proved_decision(
        root,
        run=run,
        trigger=trigger,
        shard=shard,
        pre_fix=pre_fix,
        base=base,
        narrow_branch=narrow_branch,
    )
