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
    from datetime import datetime

    from livery.workshop._gate_record import Plan
    from livery.workshop._influence import Changes
    from livery.workshop._verified import Verified

import livery.footman as footman
from livery.footman import Forward, doc, fail, group, task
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


def _packages() -> tuple[Package, ...]:
    """The workspace's packages, discovered before anything runs."""
    root = workspace_root()
    if root is None:
        raise ValueError("no workspace: no workshop.toml above the working directory")
    return discover_packages(root)


def _context(
    *,
    subset: tuple[Package, ...] | None = None,
    fix: bool = False,
    files: tuple[str, ...] = (),
    safe: bool = False,
    point: str = "",
    shard: Shard = ONE,
    tests: Mapping[str, tuple[str, ...]] | None = None,
    examples: tuple[str, ...] = (),
    changes: Changes | None = None,
    arguments: tuple[str, ...] = (),
) -> PhaseContext:
    """This workspace's gate context: the root, every package, and the run's scope."""
    root = workspace_root()
    if root is None:
        raise ValueError("no workspace: no workshop.toml above the working directory")
    return PhaseContext(
        root=root,
        packages=_packages(),
        subset=subset,
        tests=tests or {},
        examples=examples,
        fix=fix,
        files=files,
        safe=safe,
        point=point,
        shard=shard,
        changes=changes,
        arguments=arguments,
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


def walk(
    ctx: PhaseContext,
    *,
    between: Callable[[], None] | None = None,
    judge: bool = True,
    only: frozenset[str] | None = None,
    inputs: Mapping[str, Mapping[str, object]] = GATE_INPUTS,
    record_proved: bool = False,
    skip_units: frozenset[str] = frozenset(),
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

    def kept(names: tuple[str, ...]) -> tuple[str, ...]:
        if only is not None:
            names = tuple(n for n in names if n in only)
        return _steps.on_this_shard(_steps.with_files(names, ctx), ctx)

    for name in kept(_steps.rewriters(ctx)):
        walk_steps(ctx, (_steps.step_for(name),), inputs=inputs, fixing=True)
    if ctx.fix and between is not None:
        between()
    if not judge:
        return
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
    after_files = _steps.with_files(candidates, ctx)
    dropped_by_files = tuple(n for n in candidates if n not in after_files)
    # Record steps skipped for having no matching files only on the shard
    # that owns them (shard 1 for unsharded steps), never as green.
    for name in _steps.on_this_shard(dropped_by_files, ctx):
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

    if not outcomes:
        return
    run = run_context()
    if run is None and ctx.shard != ONE:
        return
    try:
        fp_cache = _proved.FingerprintContext.for_root(ctx.root, ctx.packages)
        plat = _proved.current_platform(run.leg if run is not None else "")
        branch = (
            (run.head_ref or run.ref.removeprefix("refs/heads/"))
            if run is not None
            else ""
        )
        trigger = _current_point()
        observations = [
            _proved.Observation(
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
            )
            for outcome in outcomes
        ]
        if run is None:
            why = _proved.write_observations(ctx.root, observations, local=True)
            if not why:
                print(
                    f"  proved: wrote {len(observations)} unit(s) to"
                    f" {_proved.LOCAL.name}"
                )
            elif "not a git repository" not in why:
                print(f"  proved: {why}")
            return
        base = _proved.leg_base(run)
        leg = _proved.leg_key(run)
        why = _proved.write_observations(ctx.root, observations, base=base, leg=leg)
        if why:
            print(f"  proved: {why}")
        else:
            print(
                f"  proved: wrote {len(observations)} unit(s) to"
                f" {_proved.FAMILY.name}/{base}/{leg}"
            )
    except Exception as error:
        print(f"  proved: recording failed ({error})")


def _candidate_units(ctx: PhaseContext) -> list[tuple[_steps.StepRecord, str]]:
    """Every judge unit owned by this shard for *ctx*'s judged packages."""
    from livery.workshop._packages import workspace_suite

    suite = workspace_suite(ctx.root) if ctx.subset is None else None
    units: list[tuple[_steps.StepRecord, str]] = []
    for name in _steps.on_this_shard(_steps.judges(ctx), ctx):
        record = _steps.step_for(name)
        if record.scope == _steps.PACKAGE or record.extensions:
            matched = [p for p in ctx.judged if _steps.judges_unit(record, p)]
            for package in matched:
                units.append((record, package.path))
            if (
                record.scope != _steps.PACKAGE
                and suite is not None
                and _steps.judges_unit(record, suite)
            ):
                units.append((record, suite.path))
        else:
            units.append((record, "."))
    return units


def _proved_decision(
    root: Path,
    *,
    run: RunContext | None,
    point: str,
    shard: Shard,
    pre_fix: Callable[[], None] | None = None,
) -> tuple[PhaseContext, Any, Any] | None:
    """Compute the proved-record gate decision, or ``None`` when no rows exist."""
    from livery.workshop import _proved

    try:
        ctx_all = _context(point=point, shard=shard)
        candidates = _candidate_units(ctx_all)
        if not candidates:
            return None
        plat = _proved.current_platform(run.leg if run is not None else "")
        primary, branch_rows, why = _proved.lookup_proved_rows_for_decision(
            root, run=run, platform=plat
        )
        if not primary and not branch_rows:
            if why and run is not None:
                print(f"  proved: {why}; falling back")
            return None
        if pre_fix is not None:
            pre_fix()
            ctx_all = _context(point=point, shard=shard)
            candidates = _candidate_units(ctx_all)
        decision = _proved.decide_units(
            ctx_all,
            candidate_units=candidates,
            primary_rows=primary,
            branch_rows=branch_rows,
            platform=plat,
            exact_image=run is not None,
        )
        return ctx_all, decision, plat
    except Exception as error:
        print(f"  proved: decision failed ({error}); falling back")
        return None


def _planned_units(ctx: PhaseContext) -> frozenset[str]:
    """Canonical unit ids that today's gate decision will execute for *ctx*."""
    from livery.workshop._proved import unit_id

    running: set[str] = set()
    active = _steps.on_this_shard(_steps.with_files(_steps.judges(ctx), ctx), ctx)
    for name in active:
        record = _steps.step_for(name)
        if record.scope == _steps.PACKAGE or record.extensions:
            matched = [p for p in ctx.judged if _steps.judges_unit(record, p)]
            for package in matched:
                running.add(unit_id(record.name, package.path))
        else:
            running.add(unit_id(record.name, "."))
    return frozenset(running)


def _shadow_compare(
    root: Path,
    *,
    today_ctx: PhaseContext | None,
    run: RunContext | None,
    point: str,
    shard: Shard,
) -> None:
    """Compare today's gate decision against the proved record in shadow.

    Never alters what runs and never fails the gate; prints where the
    proved record differs from today and records the comparison on
    ``proved/differences`` inside CI. When *today_ctx* is ``None``,
    today's decision skips every unit on this shard.
    """
    from livery.workshop import _proved

    try:
        ctx_all = _context(point=point, shard=shard)
        candidates = _candidate_units(ctx_all)
        if not candidates:
            return
        plat = _proved.current_platform(run.leg if run is not None else "")
        rows_by_unit, why = _proved.lookup_proved_rows(root, run=run, platform=plat)
        if why and not rows_by_unit:
            if run is not None:
                print(f"  proved (shadow): {why}")
            return
        today_running = frozenset() if today_ctx is None else _planned_units(today_ctx)
        report = _proved.evaluate_shadow(
            ctx_all,
            today_running=today_running,
            candidate_units=candidates,
            rows_by_unit=rows_by_unit,
            platform=plat,
            exact_image=run is not None,
        )
        for line in report.format_lines():
            print(line)
        if run is not None:
            write_why = _proved.write_shadow_report(
                root,
                report,
                run=run,
                leg=_proved.leg_key(run),
                trigger=_current_point(),
                platform=plat,
            )
            if write_why:
                print(f"  proved (shadow): {write_why}")
    except Exception as error:
        print(f"  proved (shadow): comparison failed ({error})")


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
    the payload names no base. A push's legs take their plan from
    `ci_push_base` instead; the nightly and a dispatch pay the whole
    gate, and say so, so a full leg is never a silent fallback.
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


def ci_push_base(root: Path, run: RunContext | None) -> str:
    """The branch a push's check leg stands on, for its plan; empty off a push.

    Empty outside CI, without ``[ci] affected-legs``, on any event but
    a push, and on a push of a ref that is not a branch. A push's leg
    measures from the nearest tree CI's record proves in HEAD's
    history, the previous push's as a rule, and pays the whole gate
    when the record proves none: on the pushed branch the merge base
    is HEAD itself, so it is never the step's base (`_leg_plan`).
    """
    if run is None or not affected_legs(root) or run.event != "push":
        return ""
    prefix = "refs/heads/"
    return run.ref[len(prefix) :] if run.ref.startswith(prefix) else ""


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
        paths = tuple(git.changed_paths(root, base))
        before = git.merge_base(root, base)
    except git.GitError as error:
        print(
            f"  affected-legs: no diff against origin/{base}; everything is"
            f" judged ({error})"
        )
        return None
    return Changes(root, paths, before)


def verified_already(
    root: Path, leg: str = "", *, before: datetime | None = None
) -> Verified | None:
    """The record's full row for this tree and *leg*, or ``None`` to run the gate.

    Prints the run that proved it when it does, and the reason when
    the record could not decide (an unreadable store, an entry of
    another shape); an absent entry or a narrowed scope is the
    ordinary case and stays quiet. A full entry that names other
    legs and not *leg* is named, and the gate runs: a row proves its
    tree for the platforms that ran it. With *leg* empty any full
    entry counts. Never skips on anything but a full entry for this
    exact tree. The row names the branch whose run proved it. With
    *before*, an entry stamped at or after it reads as absent, so the
    shards of a leg skip together or run together.
    """
    from livery.workshop import _verified

    try:
        tree = _verified.tree_id(root)
    except git.GitError as error:
        print(f"  verified: this checkout has no tree id ({error}); running the gate")
        return None
    found, why = _verified.record(root, tree, before=before)
    if why:
        print(f"  verified: {why}; running the gate")
        return None
    if found is None or found.scope != _verified.FULL:
        return None
    if not _verified.proves(found, leg):
        print(
            f"  verified: tree {tree[:12]} proved green by run {found.run} on"
            f" {', '.join(found.legs)}, not on {leg}; running the gate"
        )
        return None
    basis = f" on top of tree {found.base_tree[:12]}" if found.base_tree else ""
    print(
        f"  verified: tree {tree[:12]} proved green by run {found.run}"
        f" at {found.sha[:12]}{basis}; skipping the gate"
    )
    return found


def _shared_bound(root: Path, run: RunContext) -> datetime | None:
    """The bound every shard of this leg reads CI's record under; ``None`` unsharded.

    The committer time of the commit the leg checked out, which every
    shard of the run checks out alike, and a rerun too: a row another
    run writes while the shards start counts for all of them or for
    none, so they measure from one tree and skip together. An unsharded
    leg reads the whole record, as one leg cannot disagree with itself.
    """
    if run.shard.count <= 1:
        return None
    return checkout_time(root)


def _leg_plan(root: Path, base: str, run: RunContext) -> Plan:
    """Where this CI leg measures its change from, said in one line.

    The reflex's rule over CI's record ([livery.workshop._gate_record.leg_plan][]):
    the proved tree nearest HEAD's, an earlier push's merge included,
    or the merge base with *base* when the record proves none. A merge
    base git cannot compute (a shallow checkout, a base the fetch did
    not bring) falls open to everything, with git's words.
    """
    from livery.workshop import _gate_record
    from livery.workshop._gate_record import Plan

    git.fetch(root)
    step = _gate_record.leg_plan(
        root,
        base=base,
        branch=run.head_ref,
        leg=run.leg,
        before=_shared_bound(root, run),
    )
    if run.event == "push" and step.mode == _gate_record.MERGE_BASE:
        # On the pushed branch the merge base is HEAD itself, and a step
        # from it would judge nothing: a push with no proved tree in
        # reach pays the whole gate.
        step = Plan("full", step.tree, why=f"{step.why}; a push pays the whole gate")
    count = f"{len(step.paths)} path(s) changed"
    if step.mode == _gate_record.MERGE_BASE:
        print(f"  from the merge base, tree {step.base_tree[:12]}: {step.why}; {count}")
    elif step.mode == "step":
        print(f"  since tree {step.base_tree[:12]} ({step.why}): {count}")
    elif run.event == "push":
        print(f"  affected: {step.why}; everything runs")
    else:
        print(f"  affected: {step.why}; failing open to everything")
    return step


def _affected(root: Path, step: Plan) -> tuple[Package, ...] | None:
    """The packages *step*'s paths reach; None means everything."""
    from livery.workshop._graph import affected_by

    if step.mode == "full":
        return None
    scope = affected_by(root, step.paths, before=step.base_tree)
    return None if scope is None else scope.packages


@task
def check(
    *paths: str,
    full: Annotated[bool, doc("run everything, whatever the record proves")] = False,
    fix: Forward[bool] = False,
    safe_fix: Annotated[
        bool, doc("fix, removing no code: safe for an edit in flight")
    ] = False,
    base: Annotated[str, doc("the branch the chain's root is taken from")] = "main",
    point: Annotated[str, doc("run the tests of this CI point, nightly say")] = "",
    shard: Annotated[
        str,
        doc("run this shard's share of a sharded check leg: <i>of<n>, such as 2of4"),
    ] = "",
) -> None:
    """Run the gate: every registered step, the rewriters first under --fix.

    With *paths*, exactly those files are checked, or the files under
    those directories: every step whose claims reach one of them runs
    over them and no other, a step without claims does not run, and
    nothing is recorded as proved. ``--safe-fix`` runs the fixers in
    their in-flight mode, which removes no code, and refuses beside
    ``--fix``. ``--point`` hands a CI point to the test phase, which
    selects that point's tests instead of the gate's.

    ``--shard`` names the shard of a sharded check leg this run is,
    ``2of4``: a step that reads the shard runs its share, every other
    step runs on the first shard alone, and the walk names each step
    it leaves there. Inside CI the leg's label names the shard and the
    flag is not needed. A sharded run records no tree as proved, since
    a share of the gate ran. A shard outside the form, ``0of2``,
    refuses naming it.

    On a machine the gate is the reflex: it runs what the working
    tree changed since the nearest tree this checkout's own green
    gates proved, the packages that delta can influence (their
    dependents' closure), and records the working tree as proved on
    the local gate record ([livery.workshop._gate_record][]). A tree
    the record already proves runs nothing. The chain of records
    rests on a full gate here or on CI's record of the merge base
    with ``--base``, so a fresh branch off main starts proved. A
    change outside the packages configures every gate, so it runs
    everything and roots a new chain; ``--full`` runs everything
    whatever the record says. ty and pyrefly always check their
    configured whole either way.

    Inside CI, when the contract declares ``[ci] affected-legs``, a
    pull request's legs measure by the same rule from CI's own record,
    read for the leg's own platform: from the proved tree nearest the
    checkout's, an earlier push's merge among them, or from the merge
    base with the pull request's base when the record proves none.
    Without the key they run the whole workspace. The local record is
    never read or written there.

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
            paths, fix=fix or safe_fix, safe=safe_fix, point=point, shard=chosen
        )
        return
    root = workspace_root()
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
            point=point,
            safe=safe_fix,
            shard=chosen,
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
    target = Path(path).resolve()
    return target.is_relative_to(root.resolve()) and target.exists()


def _check_files(
    paths: tuple[str, ...],
    *,
    fix: bool,
    safe: bool,
    point: str,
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
    if fix and os.environ.get("CI"):
        fail(
            "check --fix inside CI: the runner's checkout is judged, never rewritten."
            f" Run `{footman.prog()} check --fix` locally and push the result."
        )
    if judge:
        unknown = [path for path in paths if not _in_workspace(root, path)]
        if unknown:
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
    ctx = _context(
        subset=tuple(subset),
        fix=fix,
        files=files,
        safe=safe,
        point=point,
        shard=shard,
        arguments=arguments,
    )
    walk(ctx, judge=judge, only=only, inputs=inputs)


def run_steps(
    names: tuple[str, ...],
    paths: tuple[str, ...] = (),
    *,
    fix: bool = False,
    safe_fix: bool = False,
    point: str = "",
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
    if (fix or safe_fix) and os.environ.get("CI"):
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
            point=point,
            shard=chosen,
            only=only,
            arguments=arguments,
            inputs=VERB_INPUTS,
        )
        return
    context = _context(
        fix=fix or safe_fix,
        safe=safe_fix,
        point=point,
        shard=chosen,
        arguments=arguments,
    )
    walk(context, only=only, inputs=VERB_INPUTS)


def run_phase_over(phase: str, packages: tuple[Package, ...]) -> None:
    """Run the steps of *phase* over *packages* whole; nothing recorded as proved.

    The gate's walk ([livery.workshop._quality.walk][]) narrowed to the
    steps the extensions register for *phase*, and the steps they run
    after, over the named packages alone, with the gate's inputs. A
    package no step of the phase judges is skipped by the walk, and a
    phase with no step runs nothing. An extension runs a phase this
    way over packages the gate did not run it on. Inside CI the leg's
    label names the shard the run is, as `check` reads it without the
    flag.
    """
    names = tuple(
        record.name
        for record in _steps.steps_by_name().values()
        if record.phase == phase
    )
    if not names:
        return
    walk(_context(subset=packages, shard=_current_shard()), only=frozenset(names))


def fix_files(paths: tuple[str, ...], *, safe: bool = True) -> None:
    """Run the gate's fixers over *paths*, judging nothing.

    Every step whose claims reach a file fixes it, and a file no claim
    reaches is left alone. *safe* keeps to the fixes a step marks
    safe, which never remove code an edit in flight still needs; an
    agent's post-edit hook runs it after each edit.
    """
    _check_files(paths, fix=True, safe=safe, point="", judge=False)


def _run_check(
    full: bool,
    fix: bool,
    base: str,
    point: str = "",
    safe: bool = False,
    shard: Shard = ONE,
) -> None:
    """The gate itself; `check` opens the state store's snapshot around it."""
    import os

    if fix and os.environ.get("CI"):
        fail(
            "check --fix inside CI: the runner's checkout is judged,"
            " never rewritten. A fix here would mutate a copy nobody"
            " keeps and hide the finding from the verdict. Run"
            f" `{footman.prog()} check --fix` locally and push the result."
        )
    from livery.workshop import _verified
    from livery.workshop._ci_context import run_context

    root_for_ci = workspace_root()
    run = run_context()
    if root_for_ci is not None and run is not None:
        _leave_empty_share(root_for_ci, shard, attempt=run.attempt)
    # The nightly point pays the whole gate: the record it would skip on
    # was stamped by a run that selected the gate's tests, not its own,
    # and a narrowed nightly would be no nightly. A dispatched run sets
    # the record aside too: a person asked for this tree to be proved
    # now, and a skip would answer with what an earlier run said. Its
    # narrowing is the affected-legs decision's, which pays the full
    # gate on every event but a pull request and says so.
    nightly = _current_point() == "nightly"
    dispatched = run is not None and run.event == "workflow_dispatch"
    if nightly:
        print(
            "  nightly: the whole gate, the verified record and the narrowing set aside"
        )
    elif dispatched:
        print("  dispatched: the whole gate, the verified record set aside")
    if not (nightly or dispatched) and root_for_ci is not None and run is not None:
        from livery.workshop import _proved

        decided = _proved_decision(root_for_ci, run=run, point=point, shard=shard)
        if decided is not None:
            ctx_all, decision, plat = decided
            if _proved.leg_base(run) == _proved.MAIN and decision.copied:
                copy_why = _proved.copy_branch_rows_to_main(
                    root_for_ci,
                    observations=decision.copied,
                    leg=_proved.leg_key(run),
                    matched_branches=decision.matched_branches,
                    platform=plat,
                )
                if copy_why:
                    print(f"  proved: copy to main failed ({copy_why})")
                else:
                    print(
                        f"  proved: copied {len(decision.copied)} unit(s) from"
                        f" branch record onto {_proved.FAMILY.name}/{_proved.MAIN}/"
                        f"{_proved.leg_key(run)}"
                    )
            total_units = len(decision.proved) + len(decision.running)
            if not decision.running:
                say_skipped(
                    f"proved: all {total_units} unit(s) proved green; skipping the gate"
                )
                _verified.write_marker(root_for_ci, _verified.VERIFIED, leg=run.leg)
                return
            print(
                f"  proved: {len(decision.proved)}/{total_units} unit(s) proved"
                f" green; running {len(decision.running)} unit(s)"
            )
            for rec, tgt, why_run in decision.running[:10]:
                print(f"    {rec.name}@{tgt}: {why_run}")
            if len(decision.running) > 10:
                print(f"    ... and {len(decision.running) - 10} more")
            all_test_pkgs = {
                tgt
                for rec, tgt in _candidate_units(ctx_all)
                if rec.phase == "test" and tgt != "."
            }
            running_test_pkgs = {
                tgt
                for rec, tgt, _ in decision.running
                if rec.phase == "test" and tgt != "."
            }
            if not running_test_pkgs:
                _verified.write_marker(root_for_ci, _verified.NOTHING, leg=run.leg)
            elif all_test_pkgs and running_test_pkgs >= all_test_pkgs:
                _verified.write_marker(root_for_ci, _verified.FULL, leg=run.leg)
            else:
                _verified.write_marker(
                    root_for_ci,
                    _verified.AFFECTED,
                    tuple(sorted(running_test_pkgs)),
                    leg=run.leg,
                )
            walk(ctx_all, skip_units=decision.proved, record_proved=True)
            return

        from livery.git import remote_snapshot

        with remote_snapshot(state_store(root_for_ci), fetch=("verified",)):
            proved = verified_already(
                root_for_ci, leg=run.leg, before=_shared_bound(root_for_ci, run)
            )
            if proved is not None:
                _shadow_compare(
                    root_for_ci,
                    today_ctx=None,
                    run=run,
                    point=point,
                    shard=shard,
                )
                _verified.write_marker(root_for_ci, _verified.VERIFIED, leg=run.leg)
                return
    ci_base = push_base = ""
    if not nightly and root_for_ci is not None and run is not None:
        ci_base = ci_affected_base(root_for_ci, run)
        push_base = ci_push_base(root_for_ci, run)
    if (ci_base or push_base) and root_for_ci is not None and run is not None:
        from livery.workshop._influence import Changes

        if ci_base:
            print(f"  affected-legs: the scoped gate against origin/{ci_base}")
        else:
            print(
                "  affected-legs: the scoped gate from the record's nearest proved tree"
            )
        step = _leg_plan(root_for_ci, ci_base or push_base, run)
        subset = _affected(root_for_ci, step)
        if subset is not None:
            packages = _packages()
            changes = Changes(root_for_ci, step.paths, step.base_tree)
            if not subset:
                # The same walk as a local run: the workspace steps whose
                # inputs changed judge, and no package's steps run.
                ws_ctx = _context(subset=(), changes=changes, point=point, shard=shard)
                if _steps.workspace_selected(ws_ctx):
                    _shadow_compare(
                        root_for_ci,
                        today_ctx=ws_ctx,
                        run=run,
                        point=point,
                        shard=shard,
                    )
                    print("  no package affected: the workspace steps run")
                    _scoped_check(
                        (), fix=fix, point=point, shard=shard, changes=changes
                    )
                else:
                    _shadow_compare(
                        root_for_ci,
                        today_ctx=None,
                        run=run,
                        point=point,
                        shard=shard,
                    )
                    say_skipped(f"nothing affected: {_nothing_reason(step.paths)}")
                _verified.write_marker(
                    root_for_ci,
                    _verified.NOTHING,
                    leg=run.leg,
                    base_tree=step.base_tree,
                )
                return
            from livery.workshop._packages import WORKSPACE_TESTS

            members = [p for p in subset if p.path != WORKSPACE_TESTS]
            if len(members) < len(packages):
                names = ", ".join(package.path for package in subset)
                print(f"  affected: {names}")
                _shadow_compare(
                    root_for_ci,
                    today_ctx=_context(
                        subset=subset,
                        changes=changes,
                        point=point,
                        shard=shard,
                    ),
                    run=run,
                    point=point,
                    shard=shard,
                )
                _verified.write_marker(
                    root_for_ci,
                    _verified.AFFECTED,
                    tuple(package.path for package in subset),
                    leg=run.leg,
                    base_tree=step.base_tree,
                )
                _scoped_check(
                    subset, fix=fix, point=point, shard=shard, changes=changes
                )
                return
    proved_tree = ""
    if run is None and root_for_ci is not None:
        from livery.workshop import _gate_record
        from livery.workshop._graph import affected_from_paths

        if full:
            proved_tree = git.working_tree_id(root_for_ci)
            print("  full: everything runs, whatever the record proves")
        else:
            pre_fix = (
                (
                    lambda: walk(
                        _context(fix=True, safe=safe, point=point, shard=shard),
                        judge=False,
                    )
                )
                if fix
                else None
            )
            decided = _proved_decision(
                root_for_ci, run=None, point=point, shard=shard, pre_fix=pre_fix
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
                )
                return
            reflex = _gate_record.plan(root_for_ci, base=base)
            proved_tree = reflex.tree
            if reflex.mode == "proved":
                _shadow_compare(
                    root_for_ci,
                    today_ctx=None,
                    run=None,
                    point=point,
                    shard=shard,
                )
                say_skipped(
                    f"proved: tree {reflex.tree[:12]} is green already"
                    f" ({reflex.why}); nothing to run"
                )
                return
            if reflex.mode == "step":
                packages = _packages()
                print(
                    f"  since tree {reflex.base_tree[:12]}: {len(reflex.paths)}"
                    " path(s) changed"
                )
                scope = affected_from_paths(
                    root_for_ci,
                    packages,
                    reflex.paths,
                    before=reflex.base_tree,
                )
                if scope is not None:
                    from livery.workshop._influence import Changes
                    from livery.workshop._packages import WORKSPACE_TESTS

                    subset = scope.packages
                    members = [p for p in subset if p.path != WORKSPACE_TESTS]
                    changes = Changes(
                        root_for_ci, tuple(reflex.paths), reflex.base_tree
                    )
                    if not subset:
                        # No package's steps: the workspace steps whose
                        # inputs changed still judge what changed.
                        ws_ctx = _context(
                            subset=(), changes=changes, point=point, shard=shard
                        )
                        if not _steps.workspace_selected(ws_ctx):
                            _shadow_compare(
                                root_for_ci,
                                today_ctx=None,
                                run=None,
                                point=point,
                                shard=shard,
                            )
                            say_skipped(
                                "nothing affected: no file a step reads changed"
                                " since the proved tree"
                            )
                        else:
                            _shadow_compare(
                                root_for_ci,
                                today_ctx=ws_ctx,
                                run=None,
                                point=point,
                                shard=shard,
                            )
                            print("  no package affected: the workspace steps run")
                            _scoped_check(
                                (),
                                fix=fix,
                                safe=safe,
                                shard=shard,
                                changes=changes,
                            )
                        _remember_local(
                            root_for_ci,
                            run,
                            tree=reflex.tree,
                            packages=(),
                            base_tree=reflex.base_tree,
                            shard=shard,
                        )
                        return
                    if len(members) < len(packages) or scope.tests:
                        names = ", ".join(package.path for package in subset)
                        print(f"  affected: {names}")
                        _shadow_compare(
                            root_for_ci,
                            today_ctx=_context(
                                subset=subset,
                                tests=scope.tests,
                                examples=scope.examples,
                                changes=changes,
                                point=point,
                                shard=shard,
                            ),
                            run=None,
                            point=point,
                            shard=shard,
                        )
                        for path, files in sorted(scope.tests.items()):
                            print(
                                f"  {path}: {len(files)} test file(s) changed and"
                                " nothing else; they run alone"
                            )
                        for path in scope.examples:
                            print(
                                f"  {path}: its examples changed and nothing else;"
                                " they run and no suite"
                            )
                        tree = reflex.tree

                        def measure_step() -> None:
                            nonlocal tree
                            tree = _rewritten_tree(root_for_ci, run, tree)

                        _scoped_check(
                            subset,
                            fix=fix,
                            tests=scope.tests,
                            examples=scope.examples,
                            between=measure_step,
                            point=point,
                            safe=safe,
                            shard=shard,
                            changes=changes,
                        )
                        _remember_local(
                            root_for_ci,
                            run,
                            tree=tree,
                            packages=tuple(package.path for package in subset),
                            base_tree=reflex.base_tree,
                            shard=shard,
                        )
                        return
                    print("  every package is affected: everything runs")
                else:
                    print("  everything runs, and roots a new chain")
            else:
                print(f"  full: {reflex.why}")
    # The marker is a CI leg's fact for its metrics row and the stamp;
    # a local run leaves none, since an untracked root file would read
    # as a root change on the next affected gate.
    if root_for_ci is not None and run is not None:
        _verified.write_marker(root_for_ci, _verified.FULL, leg=run.leg)

    if root_for_ci is not None and not (nightly or dispatched or full):
        _shadow_compare(
            root_for_ci,
            today_ctx=_context(point=point, shard=shard),
            run=run,
            point=point,
            shard=shard,
        )

    # The whole gate is the registry's walk, the tree measured between
    # the fixers and the judges so the row names what the judges read.
    def measure_whole() -> None:
        nonlocal proved_tree
        proved_tree = _rewritten_tree(root_for_ci, run, proved_tree)

    walk(
        _context(fix=fix, safe=safe, point=point, shard=shard),
        between=measure_whole,
        record_proved=(run is not None) or (shard == ONE),
    )
    _remember_local(root_for_ci, run, tree=proved_tree, packages=None, shard=shard)


def _rewritten_tree(root: Path | None, run: RunContext | None, tree: str) -> str:
    """The working tree's id after the rewriters ran: the tree the judges read.

    The plan measures the tree before a fix run rewrites files, and a
    row naming that tree would leave the proved tree one rewrite
    behind the commit that follows. Measured between the rewriters and
    the judges, so an edit made while the judges run stays unproved.
    Outside a local run there is no row, and *tree* stands as given.
    """
    if root is None or run is not None or not tree:
        return tree

    return git.working_tree_id(root)


def _remember_local(
    root: Path | None,
    run: RunContext | None,
    *,
    tree: str,
    packages: tuple[str, ...] | None,
    base_tree: str = "",
    shard: Shard = ONE,
) -> None:
    """Record a green local gate on this machine's gate record; CI never writes it.

    A sharded run ran a share of the gate, so it records nothing and
    says so.
    """
    if root is None or run is not None or not tree:
        return
    if shard != ONE:
        print(
            f"  shard {shard}: a share of the gate ran; the tree is not recorded"
            " as proved"
        )
        return
    from livery.workshop import _gate_record

    print(
        _gate_record.remember(root, tree=tree, packages=packages, base_tree=base_tree)
    )


def _current_point() -> str:
    """The point this process runs at, as the job runner named it; gate outside CI."""
    import os

    from livery.workshop._ci_context import POINT_VARIABLE

    return os.environ.get(POINT_VARIABLE, "gate")


def _leave_empty_share(root: Path, shard: Shard, *, attempt: str = "") -> None:
    """Leave the shard's record of an empty set, before the gate decides.

    The gate job's fold proves a platform's shards from the record each
    one leaves of what it partitioned, and the test step leaves that
    record only when it runs. A shard whose gate skips on the verified
    record, finds nothing affected, or reaches no suite leaves this one
    instead: no item, no durations row, the checkout's time as the
    bound, the same on every shard of the platform, so the fold folds
    the platform's skipped shards into one skipped leg. The test step's
    own record replaces it when the step runs. One shard of one leaves
    none. *attempt* is the run's attempt, recorded as the test step
    records it.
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
    ([livery.workshop.shard_of][]), and a label without one is one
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


def _nothing_reason(changed: tuple[str, ...]) -> str:
    """Why nothing is affected: only prose and site files changed, or nothing."""
    from livery.workshop._graph import is_prose, is_site

    quiet = [path for path in changed if is_prose(path) or is_site(path)]
    if changed and len(quiet) == len(changed):
        return (
            f"only prose and site files changed ({len(quiet)} file(s) under"
            " notes/, markdown, the root docs/ tree, or zensical.toml); the gate"
            " skips, the site build judges them"
        )
    return "the branch changes no files"


def _scoped_check(
    subset: tuple[Package, ...],
    *,
    fix: bool = False,
    tests: Mapping[str, tuple[str, ...]] | None = None,
    examples: tuple[str, ...] = (),
    between: Callable[[], None] | None = None,
    point: str = "",
    safe: bool = False,
    shard: Shard = ONE,
    changes: Changes | None = None,
) -> None:
    """The gate over *subset* only: the registry's walk, narrowed.

    A workspace step with declared inputs judges what *changes*
    touched of them, and nothing when they touched none
    ([livery.workshop._steps.selected][]). *tests* names, per package
    path, the test files that stand for the package's suite in this
    run; *examples* the packages whose examples alone changed;
    *between* runs after the fixers under ``--fix``, as
    [livery.workshop._quality.walk][] says.
    """
    from livery.workshop._ci_context import run_context

    walk(
        _context(
            subset=subset,
            fix=fix,
            tests=tests,
            examples=examples,
            point=point,
            safe=safe,
            shard=shard,
            changes=changes,
        ),
        between=between,
        record_proved=(run_context() is not None) or (shard == ONE),
    )


def _git_identity(root: Path) -> str:
    """Who is accepting: the git identity, or the user name the shell has."""
    import os

    return git.config_get(root, "user.name") or os.environ.get("USER", "unknown")


caches = group("caches", help="The workspace's derived caches")


@caches.task(name="clear")
def caches_clear() -> None:
    """Remove build artifacts, checker caches, and legacy root cache directories.

    A step's own cache directory, ``.workshop/.cache/<step>/``, goes
    whole; legacy root caches left by older checkouts (``.mypy_cache``,
    ``.ruff_cache``, ``.pytest_cache``, ``.docs-build``, ``.cache``) are
    cleaned alongside ``dist``. Never touches ``.workshop/`` whole so
    tracked ``.workshop/graphs/`` stays intact.
    """
    import shutil

    root = workspace_root()
    if root is None:
        return
    for name in (
        "dist",
        ".workshop/.cache",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".docs-build",
        ".cache",
    ):
        shutil.rmtree(root / name, ignore_errors=True)
