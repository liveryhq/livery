"""Plan a CI run's check legs and shard counts from the selected test items.

A check leg whose configured shard count is above one does not need all
of its configured shards when only a handful of test items are selected.
`plan_legs` runs in the workflow's opening ``legs`` job (via ``fm
ci.legs``): for each platform leg it asks the proved record which suites
and test items are selected, reads the leg's item durations and balance
measures, and calls [livery.workshop._shard.shards_for_selection][] to
choose ``1 .. max_shards`` shards. It writes the planned shard counts to
``plan/<run_id>`` ([livery.workshop._shard.write_shard_plan][]) so the
gate job's fold validates the exact shards started for the run, and
emits the matrix JSON for ``fromJSON(needs.legs.outputs.matrix)``.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import copy_context
from pathlib import Path
from typing import TYPE_CHECKING, Any

from livery import git
from livery.footman import fail
from livery.workshop._balance import Reading, readings
from livery.workshop._ci_context import (
    RunContext,
    is_main_push,
    run_context,
    state_store,
)
from livery.workshop._contract import load_contract
from livery.workshop._degrade import (
    SKIP_RUNNERS_VAR,
    DegradedRunner,
    active_degraded_runners,
    apply_degraded_runners,
)
from livery.workshop._metrics import SERIES
from livery.workshop._packages import Package, discover_packages, workspace_suite
from livery.workshop._points import (
    EVERY_RUNNER_LABEL,
    main_check_policy,
    pull_request_listed,
    pull_request_runners,
    queue_enabled,
    shard_counts,
)
from livery.workshop._proved import (
    FAMILY as PROVED_FAMILY,
)
from livery.workshop._proved import (
    MAIN as PROVED_MAIN,
)
from livery.workshop._proved import (
    PROVED_PARTS,
    PROVED_TREE_BATCH_MEMBER,
    PROVED_TREE_DIRECT,
    QUEUE_BATCHES,
    Platform,
    ProvedTree,
    _installed_distributions,
    active_escaped_packages,
    current_platform,
    decide_units,
    head_tree_id,
    is_queue_branch,
    is_superseded_on_main,
    leg_base,
    lookup_proved_rows_for_decision,
    promote_proved_tree_to_main,
    read_batch_provenance,
    read_proved_tree,
    shadow_select_items,
    unit_id,
)
from livery.workshop._pythons import gate_pythons
from livery.workshop._queries import LEG_EXTRA_ITEMS, TEST_ITEMS, answer
from livery.workshop._runners import (
    allowed_runners,
    effective_package_runners,
    has_remapped_runners,
    optional_runners,
    package_all_runners,
    package_test_route_runners,
    platform_runners,
    root_runners,
    test_file_runners,
    validate_package_test_routes,
)
from livery.workshop._shard import (
    ONE,
    checkout_time,
    read_durations,
    shards_for_selection,
    write_shard_plan,
)

if TYPE_CHECKING:
    from livery.git import StateStore
    from livery.workshop._graph import PRNarrowing


def _configured_runners_and_shards(
    root: Path, run: RunContext | None
) -> tuple[list[str], dict[str, int]]:
    """Active runners and configured max shard counts for *run*'s event."""
    runners, _opt, counts, _labels, _remapped, _ci = _configured_runner_plan(root, run)
    return runners, counts


def _configured_runner_plan(
    root: Path, run: RunContext | None
) -> tuple[
    list[str],
    list[str],
    dict[str, int],
    dict[str, tuple[str, ...]],
    bool,
    dict[str, Any],
]:
    """Active default runners, optional runners, shard counts, and label mapping."""
    contract = load_contract(root / "workshop.toml")
    ci = contract.get("ci") or {}
    all_runners = list(root_runners(ci))
    opt_runners = list(optional_runners(ci))
    allowed = list(allowed_runners(ci))
    labels = platform_runners(contract)
    include_runs_on = has_remapped_runners(allowed, labels)
    all_listed = (
        "[ci] runners or [ci] optional-runners" if opt_runners else "[ci] runners"
    )
    all_shards = shard_counts(ci, key="shards", runners=allowed, listed=all_listed)
    pr_narrowed = (
        run is not None
        and run.event == "pull_request"
        and EVERY_RUNNER_LABEL not in run.labels
    )
    if not pr_narrowed:
        return all_runners, opt_runners, all_shards, labels, include_runs_on, ci
    runners = pull_request_runners(ci)
    pr_allowed = [*runners, *opt_runners]
    if ci.get("pull-request-shards") is None:
        return (
            runners,
            opt_runners,
            {runner: all_shards[runner] for runner in pr_allowed},
            labels,
            include_runs_on,
            ci,
        )
    pr_listed = (
        f"{pull_request_listed(ci)} or [ci] optional-runners"
        if opt_runners
        else pull_request_listed(ci)
    )
    counts = shard_counts(
        ci,
        key="pull-request-shards",
        runners=pr_allowed,
        listed=pr_listed,
    )
    return runners, opt_runners, counts, labels, include_runs_on, ci


def _prefetch_prefixes(
    runners: list[str],
    versions: list[str],
    run: RunContext | None,
    *,
    extra_bases: Sequence[str] = (),
    extra_part_namespaces: Sequence[str] = (),
) -> tuple[str, ...]:
    """Store ref prefixes `plan_legs` reads, fetched once in a single snapshot."""
    prefixes: list[str] = ["metrics", "escapes"]
    bases = [PROVED_MAIN]
    if run is not None:
        base = leg_base(run)
        if base != PROVED_MAIN:
            bases.append(base)
        branch = run.head_ref or run.ref.removeprefix("refs/heads/")
        if is_queue_branch(branch):
            prefixes.append(QUEUE_BATCHES.name)
    for eb in extra_bases:
        clean = eb.strip().removeprefix("refs/heads/")
        if not clean:
            continue
        slugged = PROVED_MAIN if clean == PROVED_MAIN else git.slug(clean)
        if slugged not in bases:
            bases.append(slugged)
    if extra_bases and QUEUE_BATCHES.name not in prefixes:
        prefixes.append(QUEUE_BATCHES.name)
    namespaces = tuple(
        dict.fromkeys(git.slug(ns) for ns in extra_part_namespaces if ns)
    )
    for runner in runners:
        for version in versions:
            leg_slug = git.slug(f"check-{runner}-{version}")
            prefixes.append(f"durations/{leg_slug}")
            for base in bases:
                prefixes.append(f"{PROVED_FAMILY.name}/{base}/{leg_slug}")
                for ns in namespaces:
                    prefixes.append(f"{PROVED_PARTS.name}/{ns}/{base}/{leg_slug}")
    return tuple(dict.fromkeys(prefixes))


def _balance_readings(
    root: Path, *, store: StateStore | None = None
) -> dict[tuple[str, str], Reading]:
    """Latest per-(os, version) balance readings; empty when store cannot be read."""
    target_store = state_store(root) if store is None else store
    found = SERIES.rows(target_store)
    if found.failed or not found.rows:
        return {}
    return {(r.os, r.python): r for r in readings([row.data for row in found.rows])}


def _selected_items_for_leg(
    root: Path,
    *,
    leg: str,
    os_label: str,
    version: str,
    suites: tuple[Package, ...],
    items_by_step: Mapping[str, Mapping[str, tuple[str, ...]]],
    all_items: tuple[str, ...],
    escaped: frozenset[str],
    run: RunContext | None,
    point: str,
    store: StateStore | None = None,
    installed_dists: Mapping[str, str] | None = None,
    extra_bases: Sequence[str] = (),
) -> tuple[tuple[str, ...], str, str, tuple[str, ...], dict[str, str]]:
    """Compute selected test items and pinned scope for *leg*; fails open."""
    from livery.footman import Failed
    from livery.workshop import _scope, _steps
    from livery.workshop._phases import PhaseContext

    if not all_items:
        return (), "", _scope.NOTHING, (), {}
    if run is not None and run.event == "workflow_dispatch":
        return all_items, "workflow_dispatch runs full gate", _scope.FULL, (), {}

    leg_run = dataclasses.replace(run, leg=leg) if run is not None else None
    target_platform = Platform(os=os_label, image="", python=version)
    local_os_family = current_platform().os_family
    same_os = target_platform.os_family == local_os_family
    suite_by_path = {suite.path: suite for suite in suites}

    # Step-level (B4) proved skip check for each step/suite pair.
    skipped_units: set[str] = set()
    candidates: list[tuple[_steps.StepRecord, str]] = []
    for step_name, by_suite in items_by_step.items():
        try:
            record = _steps.step_for(step_name)
        except (KeyError, Failed):
            continue
        for suite_path in by_suite:
            candidates.append((record, suite_path))

    has_proved_rows = False
    if candidates:
        primary, branch_rows, _why = lookup_proved_rows_for_decision(
            root,
            run=leg_run,
            platform=target_platform,
            store=store,
            extra_bases=extra_bases,
        )
        if primary or branch_rows:
            has_proved_rows = True
            packages = tuple(s for s in suites if s.path != "tests")
            ctx = PhaseContext(
                root=root,
                packages=packages,
                trigger=point,
                shard=ONE,
            )
            decision = decide_units(
                ctx,
                candidate_units=candidates,
                primary_rows=primary,
                branch_rows=branch_rows,
                platform=target_platform,
                exact_image=False,
            )
            skipped_units.update(decision.proved)

    all_test_pkgs = {tgt for _, tgt in candidates}
    running_test_pkgs = {
        tgt for rec, tgt in candidates if unit_id(rec.name, tgt) not in skipped_units
    }
    pinned_pkgs: tuple[str, ...] = ()
    if not has_proved_rows or (all_test_pkgs and running_test_pkgs >= all_test_pkgs):
        pinned_scope = _scope.FULL
    elif not running_test_pkgs:
        pinned_scope = _scope.NOTHING
    else:
        pinned_scope, pinned_pkgs = _scope.AFFECTED, tuple(sorted(running_test_pkgs))

    selected: set[str] = set()
    skipped_fps: dict[str, str] = {}
    file_cache: dict[str, str] = {}
    dir_cache: dict[str, str] = {}
    for step_name, by_suite in items_by_step.items():
        selectable: list[str] = []
        for suite_path, suite_items in by_suite.items():
            if not suite_items:
                continue
            if unit_id(step_name, suite_path) in skipped_units:
                continue
            suite = suite_by_path.get(suite_path)
            if (
                suite is not None
                and suite.test_selection == "on"
                and suite_path not in escaped
            ):
                selectable.extend(suite_items)
            else:
                selected.update(suite_items)
        if selectable:
            sel, why = shadow_select_items(
                root,
                selectable,
                step=step_name,
                run=leg_run,
                store=store,
                exact_image=False,
                platform=target_platform,
                check_missing_dists=same_os,
                extra_bases=extra_bases,
                file_cache=file_cache,
                dir_cache=dir_cache,
                installed_dists=installed_dists,
            )
            if why:
                selected.update(selectable)
            else:
                selected.update(sel.selected)
                for item in sel.skipped:
                    if item in sel.fingerprints:
                        skipped_fps[item] = sel.fingerprints[item]
    return tuple(sorted(selected)), "", pinned_scope, pinned_pkgs, skipped_fps


def _write_legs_output(
    output: Path | None,
    matrix: Mapping[str, Any],
    *,
    skip_check: bool,
    skip_docs: bool = False,
) -> None:
    """Append ``matrix``, ``skip_check``, and ``skip_docs`` outputs for Actions."""
    if output is None:
        return
    encoded = json.dumps(matrix, separators=(",", ":"))
    skip_check_flag = "true" if skip_check else "false"
    skip_docs_flag = "true" if skip_docs else "false"
    with output.open("a", encoding="utf-8") as handle:
        handle.write(f"matrix={encoded}\n")
        handle.write(f"skip_check={skip_check_flag}\n")
        handle.write(f"skip_docs={skip_docs_flag}\n")


def _pr_narrowing(
    root: Path,
    packages: tuple[Package, ...],
    run: RunContext | None,
) -> PRNarrowing | None:
    """Classify a pull request's changed files into its narrowing tier, or ``None``.

    Applies only on non-fork ``pull_request`` runs without
    ``EVERY_RUNNER_LABEL`` in a workspace declaring ``[ci] affected-legs``.
    Fails open to ``None`` (full matrix) if the base ref is absent or git
    cannot diff against it.
    """
    from livery.workshop._graph import classify_pr_changes
    from livery.workshop._quality import affected_legs

    if (
        run is None
        or run.event != "pull_request"
        or run.is_fork_pr
        or EVERY_RUNNER_LABEL in run.labels
        or not run.base_ref
        or not affected_legs(root)
    ):
        return None
    base = run.base_ref
    try:
        paths = tuple(git.changed_paths(root, base))
    except git.GitError:
        try:
            git.fetch(root)
            paths = tuple(git.changed_paths(root, base))
        except git.GitError as error:
            print(f"  legs: no diff against origin/{base} ({error}); full matrix")
            return None
    narrowing = classify_pr_changes(
        root,
        packages,
        paths,
        before=lambda: git.merge_base(root, base),
    )
    return None if narrowing.tier == "full" else narrowing


def main_expected_legs(root: Path) -> tuple[str, ...]:
    """Every ``check-<runner>-<python>`` leg configured for ``main`` runs."""
    contract = load_contract(root / "workshop.toml")
    ci = contract.get("ci") or {}
    runners = [str(runner) for runner in ci.get("runners") or ["ubuntu-latest"]]
    versions = gate_pythons(root)
    return tuple(
        f"check-{runner}-{version}" for runner in runners for version in versions
    )


def _queue_narrowing_error(
    *,
    sha: str,
    tree_id: str,
    policy: str,
    reason: str,
) -> str:
    """Format the loud diagnostic when queue mode's narrowing invariant breaks."""
    short_sha = sha[:12] if sha else "unknown"
    short_tree = tree_id[:12] if tree_id else "unknown"
    return (
        f"queue mode narrowing invariant failed on main: commit {short_sha}"
        f" (tree {short_tree}) is not proved in proved/trees ({reason})."
        f" With queue enabled ([ci] main-check = {policy!r}),"
        " every merge commit on main must match a tree already proved green"
        " across all legs so check narrows away to zero"
        " (for a brand-new repository's initial birth push, merge the setup PR"
        " to seed proved/trees)."
    )


def _verify_batch_member_tree(
    root: Path,
    proved_tree: ProvedTree,
    *,
    expected_legs: tuple[str, ...],
    store: StateStore | None = None,
) -> tuple[ProvedTree | None, str]:
    """Verify a ``batch-member`` tree references a directly proved ``batch_tree``."""
    if not proved_tree.batch_tree:
        return None, "batch-member tree has no batch_tree reference"
    batch_tip, tip_why = read_proved_tree(root, proved_tree.batch_tree, store=store)
    if tip_why:
        return (
            None,
            "could not read referenced batch_tree"
            f" {proved_tree.batch_tree[:12]}: {tip_why}",
        )
    if batch_tip is None:
        return (
            None,
            f"referenced batch_tree {proved_tree.batch_tree[:12]}"
            " is missing from proved/trees",
        )
    if batch_tip.kind != PROVED_TREE_DIRECT:
        return (
            None,
            f"referenced batch_tree {proved_tree.batch_tree[:12]} has kind"
            f" {batch_tip.kind!r}, expected {PROVED_TREE_DIRECT!r}",
        )
    missing = sorted(set(expected_legs) - set(batch_tip.legs))
    if missing:
        return (
            None,
            f"referenced batch_tree {proved_tree.batch_tree[:12]} missing proved"
            f" leg(s): {', '.join(missing)}",
        )
    return batch_tip, ""


def verify_queue_main_narrowing(
    root: Path,
    *,
    active_run: RunContext,
    expected_legs: tuple[str, ...],
    policy: str,
    store: StateStore | None = None,
) -> ProvedTree:
    """Verify HEAD's tree is proved across *expected_legs*, or fail loudly.

    Called on ``push`` to ``main`` whenever the ``queue`` extension is enabled
    (including the default ``[ci] main-check = "never"`` as well as explicit
    ``"if-unproved"`` and ``"always"``). For ``kind == "batch-member"`` trees,
    verifies that the referenced ``batch_tree`` is directly proved across every
    expected leg. Raises [livery.footman.Failed][] with a clear diagnostic
    naming the unproved commit/tree when narrowing did not hold.
    """
    sha = active_run.head_sha or git.head_sha(root)
    tree_id = head_tree_id(root)
    if not tree_id:
        fail(
            _queue_narrowing_error(
                sha=sha,
                tree_id=tree_id,
                policy=policy,
                reason="could not determine HEAD tree SHA",
            )
        )
    target_store = state_store(root) if store is None else store
    fetch = (
        ("proved/trees", "escapes") if policy == "if-unproved" else ("proved/trees",)
    )
    with git.remote_snapshot(target_store, fetch=fetch):
        proved_tree, why = read_proved_tree(root, tree_id, store=store)
        if why:
            fail(
                _queue_narrowing_error(
                    sha=sha,
                    tree_id=tree_id,
                    policy=policy,
                    reason=f"could not read proved/trees: {why}",
                )
            )
        if proved_tree is None:
            fail(
                _queue_narrowing_error(
                    sha=sha,
                    tree_id=tree_id,
                    policy=policy,
                    reason="no proved/trees record for this tree",
                )
            )
        if proved_tree.kind == PROVED_TREE_BATCH_MEMBER:
            _batch_tip, member_why = _verify_batch_member_tree(
                root, proved_tree, expected_legs=expected_legs, store=store
            )
            if member_why:
                fail(
                    _queue_narrowing_error(
                        sha=sha,
                        tree_id=tree_id,
                        policy=policy,
                        reason=member_why,
                    )
                )
        else:
            missing = sorted(set(expected_legs) - set(proved_tree.legs))
            if missing:
                fail(
                    _queue_narrowing_error(
                        sha=sha,
                        tree_id=tree_id,
                        policy=policy,
                        reason=f"missing proved leg(s): {', '.join(missing)}",
                    )
                )
        if policy == "if-unproved":
            escaped, escaped_why = active_escaped_packages(root, store=store)
            if escaped_why:
                fail(
                    _queue_narrowing_error(
                        sha=sha,
                        tree_id=tree_id,
                        policy=policy,
                        reason=f"could not read escapes: {escaped_why}",
                    )
                )
            if escaped:
                listed = ", ".join(sorted(escaped))
                fail(
                    _queue_narrowing_error(
                        sha=sha,
                        tree_id=tree_id,
                        policy=policy,
                        reason=f"active escaped package(s): {listed}",
                    )
                )
    if proved_tree.degraded:
        print(
            f"  note: tree proved in degraded mode"
            f" (skipped: {', '.join(proved_tree.degraded)})"
        )
    return proved_tree


def promote_main_from_proved_tree(
    root: Path,
    *,
    run: RunContext,
    store: StateStore | None = None,
    record: bool = True,
    proved_tree: ProvedTree | None = None,
) -> bool:
    """Directly promote HEAD's proved + coverage records to ``main`` in ``gate``.

    Used on ``push`` to ``main`` when effective ``[ci] main-check == "never"``
    (so ``legs`` and ``check`` were skipped by the workflow). When *proved_tree*
    is already verified by `verify_queue_main_narrowing`, skips re-reading
    ``proved/trees``. Never prematurely promotes a ``batch-member`` tree:
    records a ``batch-member`` verified plan instead and returns ``False``.
    Returns True when a ``direct`` tree promoted cleanly, False otherwise.
    """
    expected_legs = main_expected_legs(root)
    tree_id = head_tree_id(root)
    if not tree_id or not expected_legs:
        print("  fold: main-check=never; no tree or legs to promote")
        return False
    target_store = state_store(root) if store is None else store
    fetch = () if proved_tree is not None else ("proved/trees",)
    with git.remote_snapshot(target_store, fetch=fetch):
        if proved_tree is None:
            found, why = read_proved_tree(root, tree_id, store=store)
            if why or found is None:
                detail = why or "no proved/trees record"
                print(
                    f"  fold: main-check=never; tree {tree_id[:12]}"
                    f" not promoted ({detail})"
                )
                return False
            proved_tree = found
        if proved_tree.kind == PROVED_TREE_BATCH_MEMBER:
            superseded = is_superseded_on_main(root, run.head_sha)
            if record and run.run_id:
                plan_why = write_shard_plan(
                    root,
                    run.run_id,
                    {},
                    store=store,
                    verified_tree=tree_id,
                    verified_branch=proved_tree.branch,
                    verified_run=proved_tree.run,
                    verified_kind=PROVED_TREE_BATCH_MEMBER,
                    verified_superseded=superseded,
                )
                if plan_why:
                    print(
                        f"  fold: main-check=never; plan/{run.run_id} not written"
                        f" ({plan_why})"
                    )
            suffix = "; superseded on origin/main" if superseded else ""
            print(
                f"  fold: main-check=never; tree {tree_id[:12]} is a"
                f" batch-member of {proved_tree.batch_tree[:12]}; skipping"
                f" premature promotion to main{suffix}"
            )
            return False
        promoted, promo_why = promote_proved_tree_to_main(
            root,
            proved_tree,
            expected_legs=expected_legs,
            store=store,
        )
        if not promoted:
            print(
                f"  fold: main-check=never; tree {tree_id[:12]} promotion to"
                f" main failed ({promo_why})"
            )
            return False
        if record and run.run_id:
            plan_why = write_shard_plan(
                root,
                run.run_id,
                {},
                store=store,
                verified_tree=tree_id,
                verified_branch=proved_tree.branch,
                verified_run=proved_tree.run,
            )
            if plan_why:
                print(
                    f"  fold: main-check=never; plan/{run.run_id} not written"
                    f" ({plan_why})"
                )
    promoted_count = (
        sum(
            1
            for leg in expected_legs
            if not any(
                leg.startswith(f"check-{runner}-") for runner in proved_tree.degraded
            )
        )
        if proved_tree.degraded
        else len(expected_legs)
    )
    degraded_note = (
        f" (degraded, skipped: {', '.join(proved_tree.degraded)})"
        if proved_tree.degraded
        else ""
    )
    print(
        f"  fold: main-check=never; promoted tree {tree_id[:12]} from run"
        f" {proved_tree.run} ({proved_tree.branch}) across"
        f" {promoted_count} leg(s){degraded_note}"
    )
    return True


def _try_verified_main_early_out(
    root: Path,
    *,
    active_run: RunContext | None,
    expected_legs: tuple[str, ...],
    placeholder_matrix: dict[str, Any],
    output: Path | None,
    store: StateStore | None,
    record: bool,
) -> tuple[dict[str, Any], dict[str, int]] | None:
    """Apply ``[ci] main-check`` policy and proved-tree early-out on ``main`` pushes.

    - ``never``: promotes direct proved records if present (never promoting
      ``batch-member`` trees) and skips ``check`` (and ``docs`` when a
      ``batch-member`` commit is already superseded on ``origin/main``).
    - ``always``: verifies queue narrowing when ``queue`` is enabled (failing
      loudly if unproved), then returns ``None`` so check legs always run.
    - ``if-unproved``: when ``queue`` is enabled, fails loudly if HEAD's tree
      is not proved across *expected_legs*; otherwise fails open on miss.
      On ``direct`` hit, promotes proved + coverage records to ``main``, writes
      verified plan metadata, and emits ``skip_check=true``. On
      ``batch-member`` hit, verifies ``batch_tree``, skips promotion, writes
      batch-member plan metadata, and emits ``skip_check=true`` (plus
      ``skip_docs=true`` when already superseded on ``origin/main``).
    """
    if (
        active_run is None
        or not is_main_push(active_run)
        or not active_run.run_id
        or not expected_legs
    ):
        return None
    policy = main_check_policy(root)
    in_queue = queue_enabled(root)

    if policy == "never":
        proved_tree = (
            verify_queue_main_narrowing(
                root,
                active_run=active_run,
                expected_legs=expected_legs,
                policy=policy,
                store=store,
            )
            if in_queue
            else None
        )
        promote_main_from_proved_tree(
            root,
            run=active_run,
            store=store,
            record=record,
            proved_tree=proved_tree,
        )
        skip_docs = False
        if (
            proved_tree is not None
            and proved_tree.kind == PROVED_TREE_BATCH_MEMBER
            and is_superseded_on_main(root, active_run.head_sha)
        ):
            skip_docs = True
        _write_legs_output(
            output, placeholder_matrix, skip_check=True, skip_docs=skip_docs
        )
        return placeholder_matrix, {}

    if policy == "always":
        if in_queue:
            proved_tree = verify_queue_main_narrowing(
                root,
                active_run=active_run,
                expected_legs=expected_legs,
                policy=policy,
                store=store,
            )
            print(
                f"  legs: queue mode narrowing verified for tree"
                f" {proved_tree.tree[:12]} (run {proved_tree.run}); running"
                ' checks per [ci] main-check = "always"'
            )
        return None

    tree_id = head_tree_id(root)
    if not tree_id:
        return None
    target_store = state_store(root) if store is None else store

    if in_queue:
        proved_tree = verify_queue_main_narrowing(
            root,
            active_run=active_run,
            expected_legs=expected_legs,
            policy=policy,
            store=store,
        )
        if proved_tree.kind == PROVED_TREE_BATCH_MEMBER:
            superseded = is_superseded_on_main(root, active_run.head_sha)
            if record:
                plan_why = write_shard_plan(
                    root,
                    active_run.run_id,
                    {},
                    store=store,
                    verified_tree=tree_id,
                    verified_branch=proved_tree.branch,
                    verified_run=proved_tree.run,
                    verified_kind=PROVED_TREE_BATCH_MEMBER,
                    verified_superseded=superseded,
                )
                if plan_why:
                    fail(
                        _queue_narrowing_error(
                            sha=active_run.head_sha or git.head_sha(root),
                            tree_id=tree_id,
                            policy=policy,
                            reason=f"plan/{active_run.run_id} not written: {plan_why}",
                        )
                    )
            extra = " and docs (superseded on origin/main)" if superseded else ""
            print(
                f"  legs: tree {tree_id[:12]} is a batch-member of"
                f" {proved_tree.batch_tree[:12]} (run {proved_tree.run});"
                f" skipping check{extra} without premature promotion"
            )
            _write_legs_output(
                output, placeholder_matrix, skip_check=True, skip_docs=superseded
            )
            return placeholder_matrix, {}
        promoted, promo_why = promote_proved_tree_to_main(
            root,
            proved_tree,
            expected_legs=expected_legs,
            store=store,
        )
        if not promoted:
            fail(
                _queue_narrowing_error(
                    sha=active_run.head_sha or git.head_sha(root),
                    tree_id=tree_id,
                    policy=policy,
                    reason=f"promotion to main failed: {promo_why}",
                )
            )
        if record:
            plan_why = write_shard_plan(
                root,
                active_run.run_id,
                {},
                store=store,
                verified_tree=tree_id,
                verified_branch=proved_tree.branch,
                verified_run=proved_tree.run,
            )
            if plan_why:
                fail(
                    _queue_narrowing_error(
                        sha=active_run.head_sha or git.head_sha(root),
                        tree_id=tree_id,
                        policy=policy,
                        reason=f"plan/{active_run.run_id} not written: {plan_why}",
                    )
                )
    else:
        with git.remote_snapshot(target_store, fetch=("proved/trees", "escapes")):
            escaped, escaped_why = active_escaped_packages(root, store=store)
            if escaped_why or escaped:
                return None
            found_tree, why = read_proved_tree(root, tree_id, store=store)
            if why or found_tree is None:
                return None
            proved_tree = found_tree
            if proved_tree.kind == PROVED_TREE_BATCH_MEMBER:
                _tip, member_why = _verify_batch_member_tree(
                    root, proved_tree, expected_legs=expected_legs, store=store
                )
                if member_why:
                    return None
                superseded = is_superseded_on_main(root, active_run.head_sha)
                if record:
                    plan_why = write_shard_plan(
                        root,
                        active_run.run_id,
                        {},
                        store=store,
                        verified_tree=tree_id,
                        verified_branch=proved_tree.branch,
                        verified_run=proved_tree.run,
                        verified_kind=PROVED_TREE_BATCH_MEMBER,
                        verified_superseded=superseded,
                    )
                    if plan_why:
                        print(
                            f"  legs: plan/{active_run.run_id} not written"
                            f" ({plan_why}); running checks"
                        )
                        return None
                extra = " and docs (superseded on origin/main)" if superseded else ""
                print(
                    f"  legs: tree {tree_id[:12]} is a batch-member of"
                    f" {proved_tree.batch_tree[:12]} (run {proved_tree.run});"
                    f" skipping check{extra} without premature promotion"
                )
                _write_legs_output(
                    output, placeholder_matrix, skip_check=True, skip_docs=superseded
                )
                return placeholder_matrix, {}
            if not set(expected_legs).issubset(set(proved_tree.legs)):
                return None
            promoted, promo_why = promote_proved_tree_to_main(
                root,
                proved_tree,
                expected_legs=expected_legs,
                store=store,
            )
            if not promoted:
                print(
                    f"  legs: tree {tree_id[:12]} proved on run {proved_tree.run}"
                    f" ({proved_tree.branch}), but promotion to main failed"
                    f" ({promo_why}); running checks"
                )
                return None
            if record:
                plan_why = write_shard_plan(
                    root,
                    active_run.run_id,
                    {},
                    store=store,
                    verified_tree=tree_id,
                    verified_branch=proved_tree.branch,
                    verified_run=proved_tree.run,
                )
                if plan_why:
                    print(
                        f"  legs: plan/{active_run.run_id} not written ({plan_why});"
                        " running checks"
                    )
                    return None
    print(
        f"  legs: tree {tree_id[:12]} already proved green on run {proved_tree.run}"
        f" ({proved_tree.branch}) across all {len(expected_legs)} leg(s);"
        " skipping check"
    )
    # Emit a valid non-empty placeholder matrix alongside skip_check=true:
    # GitHub Actions validates strategy.matrix even on skipped jobs and
    # rejects an empty include array.
    _write_legs_output(output, placeholder_matrix, skip_check=True)
    return placeholder_matrix, {}


def _pr_affected_package_paths(
    root: Path,
    packages: tuple[Package, ...],
    run: RunContext | None,
) -> frozenset[str] | None:
    """Package paths affected by a PR diff against ``base_ref``, or ``None`` if full."""
    from livery.workshop._graph import affected_from_paths

    if (
        run is None
        or run.event != "pull_request"
        or run.is_fork_pr
        or EVERY_RUNNER_LABEL in run.labels
        or not run.base_ref
    ):
        return None
    base = run.base_ref
    try:
        paths = tuple(git.changed_paths(root, base))
    except git.GitError:
        try:
            git.fetch(root)
            paths = tuple(git.changed_paths(root, base))
        except git.GitError:
            return None
    scope = affected_from_paths(
        root,
        packages,
        paths,
        before=lambda: git.merge_base(root, base),
    )
    if scope is None:
        return None
    return frozenset({pkg.path for pkg in scope.packages} | set(scope.examples))


def _leg_items_for_runner(
    runner: str,
    suites: tuple[Package, ...],
    items_by_step: Mapping[str, Mapping[str, tuple[str, ...]]],
    ci: Mapping[str, Any],
) -> tuple[
    tuple[Package, ...],
    dict[str, dict[str, tuple[str, ...]]],
    tuple[str, ...],
]:
    """Filter *suites* and *items_by_step* to items that run on logical *runner*."""
    leg_suites = tuple(
        suite for suite in suites if runner in package_all_runners(suite, ci)
    )
    suite_by_path = {suite.path: suite for suite in leg_suites}
    leg_items_by_step: dict[str, dict[str, tuple[str, ...]]] = {}
    for step_name, by_suite in items_by_step.items():
        filtered_suites: dict[str, tuple[str, ...]] = {}
        for suite_path, suite_items in by_suite.items():
            suite = suite_by_path.get(suite_path)
            if suite is None:
                continue
            kept_items = tuple(
                item
                for item in suite_items
                if runner in test_file_runners(suite, item, ci)
            )
            if kept_items:
                filtered_suites[suite_path] = kept_items
        if filtered_suites:
            leg_items_by_step[step_name] = filtered_suites
    leg_all_items = tuple(
        sorted(
            {
                item
                for by_suite in leg_items_by_step.values()
                for suite_items in by_suite.values()
                for item in suite_items
            }
        )
    )
    return leg_suites, leg_items_by_step, leg_all_items


def _optional_runner_needed(
    root: Path,
    *,
    runner: str,
    version: str,
    all_packages: tuple[Package, ...],
    leg_packages: tuple[Package, ...],
    test_only_paths: frozenset[str] = frozenset(),
    items_by_step: Mapping[str, Mapping[str, tuple[str, ...]]] = {},
    ci: Mapping[str, Any] = {},
    escaped: frozenset[str] = frozenset(),
    installed_dists: Mapping[str, str] | None = None,
    pr_affected_paths: frozenset[str] | None,
    run: RunContext | None,
    point: str,
    store: StateStore | None = None,
    extra_bases: Sequence[str] = (),
) -> tuple[bool, str]:
    """Decide whether optional runner leg ``check-<runner>-<version>`` needs to run."""
    from livery.workshop._phases import PhaseContext
    from livery.workshop._quality import _candidate_units

    if not leg_packages:
        return False, f"no package targets {runner}"
    if run is not None and run.event == "workflow_dispatch":
        return True, "workflow_dispatch runs full gate"
    leg_pkg_paths = {pkg.path for pkg in leg_packages}
    if pr_affected_paths is not None and not (leg_pkg_paths & pr_affected_paths):
        return False, f"no package targeting {runner} affected by PR"
    leg = f"check-{runner}-{version}"
    leg_run = dataclasses.replace(run, leg=leg) if run is not None else None
    target_platform = Platform(os=runner, image="", python=version)
    ctx = PhaseContext(
        root=root,
        packages=all_packages,
        subset=leg_packages,
        test_only_packages=test_only_paths,
        trigger=point,
        shard=ONE,
    )
    candidates = [
        (rec, tgt) for rec, tgt in _candidate_units(ctx) if tgt in leg_pkg_paths
    ]
    skipped_units: set[str] = set()
    running_units: list[tuple[Any, str]] = list(candidates)
    if candidates:
        primary, branch_rows, _why = lookup_proved_rows_for_decision(
            root,
            run=leg_run,
            platform=target_platform,
            store=store,
            extra_bases=extra_bases,
        )
        if primary or branch_rows:
            decision = decide_units(
                ctx,
                candidate_units=candidates,
                primary_rows=primary,
                branch_rows=branch_rows,
                platform=target_platform,
                exact_image=False,
            )
            if not decision.running:
                return (
                    False,
                    f"all {len(leg_packages)} targeting package(s) proved green",
                )
            skipped_units.update(decision.proved)
            running_units = [(rec, tgt) for rec, tgt, _ in decision.running]
    if any(rec.phase != "test" for rec, _ in running_units):
        return True, f"{len(leg_packages)} targeting package(s) unproved"
    if test_only_paths and items_by_step:
        leg_suites, leg_items_by_step, leg_all_items = _leg_items_for_runner(
            runner, leg_packages, items_by_step, ci
        )
        if not leg_all_items and leg_pkg_paths <= test_only_paths:
            return False, f"no test files routed to {runner}"
        covered_suites = {
            suite_path
            for by_suite in leg_items_by_step.values()
            for suite_path in by_suite
        }
        uncovered_normal = [
            pkg
            for pkg in leg_packages
            if pkg.path not in test_only_paths
            and pkg.path not in covered_suites
            and (not skipped_units or any(tgt == pkg.path for _, tgt in running_units))
        ]
        if uncovered_normal:
            return True, f"{len(leg_packages)} targeting package(s) unproved"
        suite_by_path = {suite.path: suite for suite in leg_suites}
        local_os_family = current_platform().os_family
        same_os = target_platform.os_family == local_os_family
        selected: set[str] = set()
        file_cache: dict[str, str] = {}
        dir_cache: dict[str, str] = {}
        for step_name, by_suite in leg_items_by_step.items():
            selectable: list[str] = []
            for suite_path, suite_items in by_suite.items():
                if not suite_items or unit_id(step_name, suite_path) in skipped_units:
                    continue
                suite = suite_by_path.get(suite_path)
                if (
                    suite is not None
                    and suite.test_selection != "off"
                    and suite_path not in escaped
                    and (suite.test_selection == "on" or suite_path in test_only_paths)
                ):
                    selectable.extend(suite_items)
                else:
                    selected.update(suite_items)
            if selectable:
                sel, why = shadow_select_items(
                    root,
                    selectable,
                    step=step_name,
                    run=leg_run,
                    store=store,
                    exact_image=False,
                    platform=target_platform,
                    check_missing_dists=same_os,
                    extra_bases=extra_bases,
                    file_cache=file_cache,
                    dir_cache=dir_cache,
                    installed_dists=installed_dists,
                )
                if why:
                    selected.update(selectable)
                else:
                    selected.update(sel.selected)
        if not selected:
            return (
                False,
                f"all {len(leg_all_items)} routed test item(s) proved green",
            )
        return (
            True,
            f"{len(selected)} of {len(leg_all_items)} routed test item(s) unproved",
        )
    return True, f"{len(leg_packages)} targeting package(s) unproved"


def plan_legs(
    root: Path,
    *,
    point: str = "pull-request",
    run: RunContext | None = None,
    output: Path | None = None,
    store: StateStore | None = None,
    record: bool = True,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Compute the check matrix and planned shard counts per platform leg.

    Sizes each sharded platform leg to the shards its selected test items
    need, writes the planned counts to ``plan/<run_id>`` when inside CI
    (and *record* is true), prints one summary line per leg, and appends
    ``matrix=<json>`` and ``skip_check=<bool>`` to *output* when given.

    On a ``push`` to ``main``, checks the hybrid proved-tree record first:
    when HEAD's exact git tree was already proved green across every required
    leg (for example on an up-to-date pull request that just merged), promotes
    the branch's proved rows and extension parts to ``main``, records the
    verified tree on ``plan/<run_id>``, and emits ``skip_check=true``.

    Returns:
        ``(matrix_dict, planned_counts)`` where *planned_counts* maps each
        platform leg label (``check-<os>-<version>``) to its shard count.
    """
    from livery.workshop._ci_generate import matrix_for_leg_counts

    active_run = run_context() if run is None else run
    runners, opt_runners, configured, runner_labels, include_runs_on, ci = (
        _configured_runner_plan(root, active_run)
    )
    versions = gate_pythons(root)
    expected_legs = tuple(
        f"check-{runner}-{version}" for runner in runners for version in versions
    )
    has_split = any(
        configured.get(runner, 1) > 1 for runner in (*runners, *opt_runners)
    )
    placeholder_matrix = matrix_for_leg_counts(
        runners[:1],
        versions[:1],
        {},
        sharded=has_split,
        runner_labels=runner_labels,
        include_runs_on=include_runs_on,
    )
    early_out = _try_verified_main_early_out(
        root,
        active_run=active_run,
        expected_legs=expected_legs,
        placeholder_matrix=placeholder_matrix,
        output=output,
        store=store,
        record=record,
    )
    if early_out is not None:
        return early_out

    degraded_skipped: tuple[DegradedRunner, ...] = ()
    if active_run is not None and active_run.event == "pull_request":
        degraded = active_degraded_runners(root)
        if degraded:
            runners, default_skipped = apply_degraded_runners(runners, degraded)
            degraded_names = {entry.runner for entry in degraded}
            opt_skipped = tuple(
                entry for entry in degraded if entry.runner in set(opt_runners)
            )
            opt_runners = [r for r in opt_runners if r not in degraded_names]
            degraded_skipped = (*default_skipped, *opt_skipped)
            for entry in degraded_skipped:
                print(
                    f"WARNING: degraded mode — skipping {entry.runner}"
                    f" until {entry.format_expiry()} ({SKIP_RUNNERS_VAR})"
                )
            has_split = any(
                configured.get(runner, 1) > 1 for runner in (*runners, *opt_runners)
            )
    elif active_run is not None and active_run.event in (
        "schedule",
        "workflow_dispatch",
    ):
        degraded = active_degraded_runners(root)
        if degraded:
            names = ", ".join(entry.runner for entry in degraded)
            print(
                f"  legs: ignoring degraded mode on {active_run.event} run"
                f" ({SKIP_RUNNERS_VAR}: {names})"
            )

    packages = discover_packages(root)
    for pkg in packages:
        if pkg.runners:
            effective_package_runners(pkg, ci)
        if pkg.test_routes:
            validate_package_test_routes(pkg, ci)
    narrowing = _pr_narrowing(root, packages, active_run)
    narrowed_tier = ""
    narrowed_tree = ""
    if narrowing is not None and narrowing.skip_check:
        tree_id = head_tree_id(root)
        if tree_id:
            plan_ok = True
            if record and active_run is not None and active_run.run_id:
                plan_why = write_shard_plan(
                    root,
                    active_run.run_id,
                    {},
                    store=store,
                    narrowed_tier=narrowing.tier,
                    narrowed_tree=tree_id,
                    skip_check=True,
                    skip_docs=narrowing.skip_docs,
                )
                if plan_why:
                    print(
                        f"  legs: plan/{active_run.run_id} not written ({plan_why});"
                        " running checks"
                    )
                    plan_ok = False
            if plan_ok:
                skipped = "check and docs" if narrowing.skip_docs else "check"
                print(
                    f"  legs: {narrowing.tier} PR ({narrowing.reason});"
                    f" skipping {skipped}"
                )
                _write_legs_output(
                    output,
                    placeholder_matrix,
                    skip_check=True,
                    skip_docs=narrowing.skip_docs,
                )
                return placeholder_matrix, {}

    all_runners = list(runners)
    if narrowing is not None and narrowing.single_runner and len(runners) > 1:
        tree_id = head_tree_id(root)
        if tree_id:
            runners = runners[:1]
            narrowed_tier = narrowing.tier
            narrowed_tree = tree_id
            print(
                f"  legs: {narrowing.tier} PR ({narrowing.reason});"
                f" running {runners[0]} alone"
            )

    ws_suite = workspace_suite(root)
    suites = (*packages, ws_suite) if ws_suite is not None else packages

    items_by_step: dict[str, dict[str, tuple[str, ...]]] = {}
    all_items_set: set[str] = set()
    has_test_routes = any(pkg.test_routes for pkg in packages)
    collect_items = has_split or (bool(opt_runners) and has_test_routes)
    if collect_items:
        listers = answer(root, TEST_ITEMS)
        for step_name, lister in sorted(listers.items()):
            by_suite: dict[str, tuple[str, ...]] = {}
            for suite in suites:
                found_items = tuple(sorted(lister(suite)))
                if found_items:
                    by_suite[suite.path] = found_items
                    all_items_set.update(found_items)
            if by_suite:
                items_by_step[step_name] = by_suite

    needs_snapshot = bool(opt_runners) or (has_split and bool(items_by_step))
    batch_extra_bases: tuple[str, ...] = ()
    if needs_snapshot and active_run is not None and not active_run.is_fork_pr:
        run_branch = active_run.head_ref or active_run.ref.removeprefix("refs/heads/")
        if is_queue_branch(run_branch):
            target_store = state_store(root) if store is None else store
            with git.remote_snapshot(target_store, fetch=(QUEUE_BATCHES.name,)):
                prov, prov_why = read_batch_provenance(
                    root, run_branch, store=target_store
                )
            if not prov_why and prov is not None:
                batch_extra_bases = prov.lookup_bases()

    extra_item_providers = (
        answer(root, LEG_EXTRA_ITEMS) if has_split and items_by_step else {}
    )
    prefetch_runners = [*runners, *opt_runners]
    snapshot_ctx = (
        git.remote_snapshot(
            state_store(root) if store is None else store,
            fetch=_prefetch_prefixes(
                prefetch_runners,
                versions,
                active_run,
                extra_bases=batch_extra_bases,
                extra_part_namespaces=tuple(sorted(extra_item_providers)),
            ),
        )
        if needs_snapshot
        else nullcontext()
    )

    pr_affected_paths = (
        _pr_affected_package_paths(root, packages, active_run) if opt_runners else None
    )

    planned: dict[str, int] = {}
    planned_scopes: dict[str, dict[str, Any]] = {}
    leg_counts: dict[tuple[str, str], int] = {}
    active_runners: list[str] = list(runners)
    with snapshot_ctx:
        escaped: frozenset[str] = frozenset()
        if collect_items and items_by_step:
            escaped, _escaped_why = active_escaped_packages(root, store=store)
        installed_dists = (
            _installed_distributions() if collect_items and items_by_step else None
        )
        for opt_runner in opt_runners:
            leg_pkgs = tuple(
                pkg for pkg in packages if opt_runner in package_all_runners(pkg, ci)
            )
            test_only_paths = frozenset(
                pkg.path
                for pkg in leg_pkgs
                if opt_runner not in effective_package_runners(pkg, ci)
                and opt_runner in package_test_route_runners(pkg)
            )
            needed_any = False
            for version in versions:
                needed, reason = _optional_runner_needed(
                    root,
                    runner=opt_runner,
                    version=version,
                    all_packages=packages,
                    leg_packages=leg_pkgs,
                    test_only_paths=test_only_paths,
                    items_by_step=items_by_step,
                    ci=ci,
                    escaped=escaped,
                    installed_dists=installed_dists,
                    pr_affected_paths=pr_affected_paths,
                    run=active_run,
                    point=point,
                    store=store,
                    extra_bases=batch_extra_bases,
                )
                if needed:
                    needed_any = True
                else:
                    print(f"  legs: check-{opt_runner}-{version}: {reason}; omitted")
            if needed_any:
                active_runners.append(opt_runner)

        measured = (
            _balance_readings(root, store=store) if has_split and items_by_step else {}
        )
        before = checkout_time(root) if has_split and items_by_step else None

        split_specs: list[tuple[str, str, int, str]] = []
        is_fork = active_run is not None and active_run.is_fork_pr
        for runner in active_runners:
            max_shards = configured.get(runner, 1)
            for version in versions:
                leg = f"check-{runner}-{version}"
                if max_shards <= 1 or not items_by_step or is_fork:
                    planned[leg] = max_shards
                    leg_counts[(runner, version)] = max_shards
                else:
                    split_specs.append((runner, version, max_shards, leg))

        def _evaluate(
            spec: tuple[str, str, int, str],
        ) -> tuple[str, str, int, str, int, str, int, int, int, str, tuple[str, ...]]:
            runner, version, max_shards, leg = spec
            leg_suites, leg_items_by_step, leg_all_items = _leg_items_for_runner(
                runner, suites, items_by_step, ci
            )
            selected, note, scope_name, scope_pkgs, skipped_fps = (
                _selected_items_for_leg(
                    root,
                    leg=leg,
                    os_label=runner,
                    version=version,
                    suites=leg_suites,
                    items_by_step=leg_items_by_step,
                    all_items=leg_all_items,
                    escaped=escaped,
                    run=active_run,
                    point=point,
                    store=store,
                    installed_dists=installed_dists,
                    extra_bases=batch_extra_bases,
                )
            )
            selected_set = frozenset(selected)
            extra_items: set[str] = set()
            for provider_name, provider in sorted(extra_item_providers.items()):
                try:
                    found_extra = provider(
                        root,
                        leg=leg,
                        suites=leg_suites,
                        selected=selected_set,
                        skipped_fingerprints=skipped_fps,
                        scope=scope_name,
                        scope_packages=scope_pkgs,
                        run=active_run,
                        extra_bases=batch_extra_bases,
                    )
                except Exception as error:
                    print(
                        f"  legs: {leg}: extra-items provider {provider_name}"
                        f" failed ({error})"
                    )
                    continue
                extra_items.update(
                    item for item in found_extra if item not in selected_set
                )
            sizing_items = (
                tuple(sorted(selected_set | extra_items)) if extra_items else selected
            )
            durations: dict[str, float] = {}
            if before is not None:
                durations, _head, _rows, _why = read_durations(root, leg, before=before)
            reading = measured.get((runner, version))
            count = shards_for_selection(
                sizing_items,
                leg_all_items,
                durations,
                max_shards=max_shards,
                fixed=reading.fixed if reading is not None and reading.enough else 0.0,
                other=reading.other if reading is not None and reading.enough else 0.0,
                speed=reading.speed if reading is not None and reading.enough else 0.0,
            )
            return (
                runner,
                version,
                max_shards,
                leg,
                count,
                note,
                len(selected),
                len(leg_all_items),
                len(extra_items),
                scope_name,
                scope_pkgs,
            )

        if len(split_specs) > 1:
            with ThreadPoolExecutor(max_workers=len(split_specs)) as pool:
                futures = [
                    pool.submit(copy_context().run, _evaluate, spec)
                    for spec in split_specs
                ]
                results = [future.result() for future in futures]
        else:
            results = [_evaluate(spec) for spec in split_specs]

        for (
            runner,
            version,
            max_shards,
            leg,
            count,
            note,
            sel_count,
            total_leg_items,
            extra_count,
            scope_name,
            scope_pkgs,
        ) in results:
            planned[leg] = count
            leg_counts[(runner, version)] = count
            if count > 1:
                planned_scopes[leg] = {
                    "scope": scope_name,
                    "packages": list(scope_pkgs),
                }
            extra_note = f" (+{extra_count} extra)" if extra_count else ""
            suffix = f" ({note})" if note else ""
            print(
                f"  legs: {leg}: {sel_count} of {total_leg_items} item(s)"
                f" selected{extra_note} -> {count} of {max_shards} shard(s){suffix}"
            )

    matrix = matrix_for_leg_counts(
        active_runners,
        versions,
        leg_counts,
        sharded=has_split,
        runner_labels=runner_labels,
        include_runs_on=include_runs_on,
    )
    if active_run is not None and active_run.is_fork_pr:
        print("  fork PR: read-only mode, skipping state-store writes")
    elif record and active_run is not None and active_run.run_id:
        skipped_names = tuple(entry.runner for entry in degraded_skipped)
        why = write_shard_plan(
            root,
            active_run.run_id,
            planned,
            store=store,
            scopes=planned_scopes or None,
            narrowed_tier=narrowed_tier,
            narrowed_tree=narrowed_tree,
            degraded_runners=skipped_names or None,
            degraded_tree=head_tree_id(root) if skipped_names else "",
        )
        if why:
            print(f"  legs: plan/{active_run.run_id} not written ({why})")
            if narrowed_tier == "platform-neutral" and len(all_runners) > len(runners):
                # Without plan/<run_id>, coverage.union cannot know the
                # non-first runners were intentionally skipped; fail open.
                fallback_runners = [
                    *all_runners,
                    *[r for r in active_runners if r not in all_runners],
                ]
                fallback_counts: dict[tuple[str, str], int] = {}
                fallback_planned: dict[str, int] = {}
                for runner in fallback_runners:
                    max_shards = configured.get(runner, 1)
                    for version in versions:
                        leg = f"check-{runner}-{version}"
                        count = leg_counts.get((runner, version), max_shards)
                        fallback_counts[(runner, version)] = count
                        fallback_planned[leg] = count
                matrix = matrix_for_leg_counts(
                    fallback_runners,
                    versions,
                    fallback_counts,
                    sharded=has_split,
                    runner_labels=runner_labels,
                    include_runs_on=include_runs_on,
                )
                planned = fallback_planned
    _write_legs_output(output, matrix, skip_check=False, skip_docs=False)
    return matrix, planned
