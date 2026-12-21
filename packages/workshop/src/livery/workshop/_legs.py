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
from livery.workshop._balance import ROWS_READ, Reading, readings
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
    is_degradable_run,
)
from livery.workshop._metrics import SERIES
from livery.workshop._packages import Package, discover_packages, workspace_suite
from livery.workshop._proved import (
    FAMILY as PROVED_FAMILY,
)
from livery.workshop._proved import (
    MAIN,
    PROVED_PARTS,
    PROVED_TREE_BATCH_MEMBER,
    PROVED_TREE_DIRECT,
    QUEUE_BATCHES,
    BatchProvenance,
    Platform,
    ProvedTree,
    _installed_distributions,
    _known_runners_for_root,
    active_escaped_packages,
    affected_recorded_items,
    current_platform,
    decide_units,
    head_tree_id,
    is_queue_branch,
    is_superseded_on_main,
    leg_base,
    lookup_proved_rows_for_decision,
    non_degraded_legs,
    promote_proved_tree_to_main,
    read_batch_provenance,
    read_proved_tree,
    shadow_select_items,
    unit_id,
)
from livery.workshop._proved import (
    MAIN as PROVED_MAIN,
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
    runner_of_leg,
    test_file_runners,
    validate_package_test_routes,
)
from livery.workshop._shard import (
    ONE,
    checkout_time,
    read_durations,
    shards_for_selection,
    write_plan_meta,
)
from livery.workshop._triggers import (
    EVERY_RUNNER_LABEL,
    main_check_policy,
    pull_request_listed,
    pull_request_runners,
    shard_counts,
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
            leg_slug = git.slug(f"test-{runner}-{version}")
            prefixes.append(f"durations/{leg_slug}")
            for base in bases:
                prefixes.append(f"{PROVED_FAMILY.name}/{base}/{leg_slug}")
                for ns in namespaces:
                    prefixes.append(f"{PROVED_PARTS.name}/{ns}/{base}/{leg_slug}")
    return tuple(dict.fromkeys(prefixes))


#: Maximum number of jobs GitHub Actions permits in a single ``strategy.matrix``.
MAX_GITHUB_MATRIX_JOBS = 256

#: Initial newest-row tail read from ``refs/workshop/metrics`` for balance sizing.
_BALANCE_TAIL_BATCH = 50

#: Upper bound on newest rows read when recent runs are narrowed or red.
_BALANCE_TAIL_MAX = 200


def _balance_readings(
    root: Path,
    *,
    store: StateStore | None = None,
    platforms: Sequence[tuple[str, str]] | None = None,
) -> dict[tuple[str, str], Reading]:
    """Latest per-(os, version) balance readings; empty when store cannot be read.

    Lists row filenames without decompressing blobs first, then reads only the
    newest tail window needed to collect `ROWS_READ` full green rows per
    platform (widening at most to `_BALANCE_TAIL_MAX` when recent rows are red
    or narrowed).
    """
    target_store = state_store(root) if store is None else store
    listing = SERIES.rows(target_store, only=lambda _name: False)
    if listing.failed or not listing.unread:
        return {}
    # Run filenames are zero-padded chronologically, so reverse order is newest first.
    newest_names = sorted(listing.unread, reverse=True)
    target_platforms = (
        tuple(dict.fromkeys(platforms)) if platforms is not None else None
    )
    batch_end = min(len(newest_names), _BALANCE_TAIL_BATCH)
    selected_names = set(newest_names[:batch_end])
    found = SERIES.rows(target_store, only=selected_names.__contains__)
    if found.failed or not found.rows:
        return {}
    by_platform = {
        (r.os, r.python): r for r in readings([row.data for row in found.rows])
    }
    if batch_end < len(newest_names) and batch_end < _BALANCE_TAIL_MAX:
        needs_more = (
            any(
                (entry := by_platform.get(plat)) is None or entry.seen < ROWS_READ
                for plat in target_platforms
            )
            if target_platforms is not None
            else any(entry.seen < ROWS_READ for entry in by_platform.values())
        )
        if needs_more:
            wider_end = min(len(newest_names), _BALANCE_TAIL_MAX)
            wider_names = set(newest_names[:wider_end])
            found = SERIES.rows(target_store, only=wider_names.__contains__)
            if not found.failed and found.rows:
                by_platform = {
                    (r.os, r.python): r
                    for r in readings([row.data for row in found.rows])
                }
    return by_platform


def _clamp_matrix_shards(
    runners: Sequence[str],
    versions: Sequence[str],
    leg_counts: Mapping[tuple[str, str], int],
    *,
    limit: int = MAX_GITHUB_MATRIX_JOBS,
) -> tuple[dict[tuple[str, str], int], list[str]]:
    """Scale per-leg shards proportionally so total matrix jobs stay within *limit*.

    Every active ``(runner, python)`` leg retains at least 1 shard. Refuses when
    the base ``(runner x python)`` count itself exceeds *limit*. Returns the
    resulting counts map and a list of human-readable ``<leg>: <old> -> <new>``
    entries for any leg whose shard count was reduced.
    """
    keys = [(runner, version) for runner in runners for version in versions]
    base_legs = len(keys)
    if base_legs > limit:
        fail(
            f"planned check matrix has {base_legs} (runner, python) leg(s)"
            f" ({len(runners)} runner(s) x {len(versions)} python(s)), exceeding"
            f" GitHub Actions' {limit}-job matrix limit: reduce [ci] runners or"
            " [ci] python-versions"
        )
    normalized = {key: max(1, leg_counts.get(key, 1)) for key in keys}
    total = sum(normalized.values())
    if total <= limit:
        return normalized, []
    budget = limit - base_legs
    extras = {key: normalized[key] - 1 for key in keys}
    total_extra = sum(extras.values())
    floors: dict[tuple[str, str], int] = {}
    remainders: list[tuple[float, int, tuple[str, str]]] = []
    for key in keys:
        exact = (extras[key] * budget / total_extra) if total_extra else 0.0
        whole = min(extras[key], int(exact))
        floors[key] = whole
        remainders.append((exact - whole, extras[key], key))
    leftover = budget - sum(floors.values())
    remainders.sort(key=lambda item: (-item[0], -item[1], item[2]))
    for _rem, _orig_extra, key in remainders:
        if leftover <= 0:
            break
        if floors[key] < extras[key]:
            floors[key] += 1
            leftover -= 1
    clamped = {key: 1 + floors[key] for key in keys}
    changes = [
        f"test-{runner}-{version}: {normalized[(runner, version)]}"
        f" -> {clamped[(runner, version)]}"
        for runner, version in keys
        if clamped[(runner, version)] != normalized[(runner, version)]
    ]
    return clamped, changes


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
    trigger: str,
    store: StateStore | None = None,
    installed_dists: Mapping[str, str] | None = None,
    extra_bases: Sequence[str] = (),
    changed_paths: tuple[str, ...] = (),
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
                trigger=trigger,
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
            if changed_paths and skipped_units:
                bases = tuple(
                    dict.fromkeys(
                        (
                            PROVED_MAIN,
                            leg_base(leg_run) if leg_run is not None else PROVED_MAIN,
                            *extra_bases,
                        )
                    )
                )
                before_ref = ""
                if run is not None and run.base_ref:
                    try:
                        before_ref = git.merge_base(root, run.base_ref)
                    except git.GitError:
                        before_ref = ""
                item_hits, item_why = affected_recorded_items(
                    root,
                    changed_paths,
                    before=before_ref,
                    store=store,
                    bases=bases,
                    legs=(leg,),
                )
                if item_why:
                    skipped_units.clear()
                elif item_hits:
                    for step_name, hit_items in item_hits.items():
                        for item in hit_items:
                            owner = ""
                            for s in suites:
                                if item.startswith(s.path + "/") and len(s.path) > len(
                                    owner
                                ):
                                    owner = s.path
                            if owner:
                                skipped_units.discard(unit_id(step_name, owner))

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


def _encode_pinned_scope(scope_name: str, packages: Sequence[str]) -> str:
    """Encode a pinned leg scope into a compact matrix string."""
    if scope_name == "affected" and packages:
        return "affected:" + ",".join(sorted(dict.fromkeys(packages)))
    return scope_name or "full"


def _write_plan_output(
    output: Path | None,
    matrix: Mapping[str, Any],
    *,
    run_static: bool,
    run_docs: bool,
    run_test: bool,
) -> None:
    """Append ``matrix``, ``run_static``, ``run_docs``, and ``run_test`` to *output*."""
    if output is None:
        return
    encoded = json.dumps(matrix, separators=(",", ":"))
    with output.open("a", encoding="utf-8") as handle:
        handle.write(f"matrix={encoded}\n")
        handle.write(f"run_static={'true' if run_static else 'false'}\n")
        handle.write(f"run_docs={'true' if run_docs else 'false'}\n")
        handle.write(f"run_test={'true' if run_test else 'false'}\n")


def _placeholder_entry(
    runner: str,
    version: str,
    *,
    runner_labels: Mapping[str, tuple[str, ...]],
    include_runs_on: bool = True,
) -> dict[str, Any]:
    """Non-empty placeholder matrix include entry for skipped ``test`` jobs."""
    from livery.workshop._ci_generate import _PYTHON_AXIS
    from livery.workshop._runners import resolve_runner_labels

    del include_runs_on
    labels = resolve_runner_labels(runner, runner_labels)
    entry: dict[str, Any] = {
        "label": f"test ({runner}, {version})",
        "os": runner,
        "runs_on": labels[0] if len(labels) == 1 else list(labels),
    }
    entry[_PYTHON_AXIS] = version
    entry["shard"] = ""
    entry["scope"] = "nothing"
    entry["degraded"] = ""
    entry["sync_tools"] = ""
    entry["skip_native_sync"] = "1"
    return {"include": [entry]}


def _has_contributed_docs(root: Path) -> bool:
    """Whether ``pull-request`` has a contributed ``docs`` job."""
    from livery.workshop._graph import _docs_job_spec

    return _docs_job_spec(root)[0]


def _emit_gitlab_child_pipeline(
    root: Path,
    dest: Path,
    *,
    matrix: Mapping[str, Any],
    run_static: bool,
    run_docs: bool,
    run_test: bool,
    runner_labels: Mapping[str, tuple[str, ...]],
    primary_runner: str,
    primary_py: str,
) -> Path:
    """Render GitLab >= 18.2 dynamic ``child.yml`` via ``livery.ci.GitlabCI``."""
    import livery.footman as footman
    from livery.ci import (
        ArtifactUploadSpec,
        DefaultToken,
        GitlabCI,
        JobSpec,
        StepSpec,
        WorkflowSpec,
    )
    from livery.workshop._ci_generate import (
        _PYTHON_AXIS,
        _checkout_step,
        _extension_caches,
        _facts,
        _gitlab_committer_env,
        _gitlab_push_steps,
        _gitlab_tags_for,
        _setup_step,
        _standard_cache_steps,
        _workshop_config_steps,
        static_tool_subset,
    )

    prog = footman.prog()
    facts = _facts(root)
    ext_caches = _extension_caches(root, "gitlab-ci")
    timeout = facts.get("timeout_minutes")
    jobs: list[JobSpec] = []
    upstream: list[str] = []

    if run_static or run_docs:
        static_mode, static_tools, static_hash = static_tool_subset(root)
        s_steps: list[Any] = [
            _checkout_step(facts, fetch="full"),
            *_workshop_config_steps(facts, "gitlab-ci"),
            *_standard_cache_steps(
                "gitlab-ci", tool_mode=static_mode, tool_subset_hash=static_hash
            ),
            _setup_step(
                facts,
                python_expr=primary_py,
                tool_mode=static_mode,
                tool_subset=static_tools,
                skip_native_sync=True,
            ),
        ]
        if run_static:
            s_steps.append(
                StepSpec(
                    name="Static checks",
                    run=f"{prog} ci.run --trigger=pull-request --job=static",
                    shell="bash",
                )
            )
        if run_docs:
            s_steps.append(
                StepSpec(
                    name="Docs check",
                    run=f"{prog} ci.run --trigger=pull-request --job=docs",
                    shell="bash",
                )
            )
        s_steps.append(
            ArtifactUploadSpec(
                name="run-legs-static",
                paths=(".workshop/run-legs",),
                retention_days=1,
                always=True,
                if_no_files_found="ignore",
            )
        )
        jobs.append(
            JobSpec(
                name="static",
                image=f"{_PYTHON_AXIS}:{primary_py}",
                tags=_gitlab_tags_for(primary_runner, runner_labels),
                access="minimal",
                timeout_minutes=timeout,
                steps=tuple(s_steps),
                stage="check",
                note="Platform-independent static checks (and folded docs).",
            )
        )
        upstream.append("static")

    if run_test:
        for entry in matrix.get("include", ()):
            os_label = str(entry.get("os", primary_runner))
            py_ver = str(entry.get(_PYTHON_AXIS, primary_py))
            shard_str = str(entry.get("shard", "") or "")
            scope_str = str(entry.get("scope", "full") or "full")
            degraded_str = str(entry.get("degraded", "") or "")
            sync_tools_str = str(entry.get("sync_tools", "") or "")
            skip_native_str = str(entry.get("skip_native_sync", "") or "")
            job_label = str(
                entry.get("label")
                or (
                    f"test ({os_label}, {py_ver}, {shard_str})"
                    if shard_str
                    else f"test ({os_label}, {py_ver})"
                )
            )
            job_slug = git.slug(
                f"test-{os_label}-{py_ver}" + (f"-{shard_str}" if shard_str else "")
            )
            shard_flag = f" --shard={shard_str}" if shard_str else ""
            t_steps: list[Any] = [
                _checkout_step(facts, fetch="full"),
                *_workshop_config_steps(facts, "gitlab-ci"),
                *_standard_cache_steps(
                    "gitlab-ci",
                    tool_mode="subset" if sync_tools_str else "none",
                ),
                *ext_caches,
                _setup_step(
                    facts,
                    python_expr=py_ver,
                    dynamic_sync_tools=sync_tools_str,
                    skip_native_sync=(skip_native_str == "1"),
                ),
                StepSpec(
                    name="Test leg",
                    run=(
                        f"{prog} ci.run --trigger=pull-request --job=test"
                        f" --os={os_label} --python={py_ver}{shard_flag}"
                    ),
                    env=(
                        ("WORKSHOP_PINNED_SCOPE", scope_str),
                        ("WORKSHOP_PINNED_DEGRADED", degraded_str),
                    ),
                    shell="bash",
                ),
                ArtifactUploadSpec(
                    name=f"run-legs-{job_slug}",
                    paths=(".workshop/run-legs",),
                    retention_days=1,
                    always=True,
                    if_no_files_found="ignore",
                ),
            ]
            jobs.append(
                JobSpec(
                    name=job_label,
                    image=f"{_PYTHON_AXIS}:{py_ver}",
                    tags=_gitlab_tags_for(os_label, runner_labels),
                    access="minimal",
                    timeout_minutes=timeout,
                    steps=tuple(t_steps),
                    stage="check",
                )
            )
            upstream.append(job_label)

    gate_steps: list[Any] = [
        _checkout_step(facts, fetch="full"),
        *_workshop_config_steps(facts, "gitlab-ci"),
        *_gitlab_push_steps("gitlab-ci", writes=True),
        *_standard_cache_steps("gitlab-ci", tool_mode="none"),
        _setup_step(
            facts,
            python_expr=primary_py,
            tool_mode="none",
            skip_native_sync=True,
        ),
        StepSpec(
            name="Verdict",
            run=f"{prog} ci.run --trigger=pull-request --job=gate",
            shell="bash",
        ),
    ]
    jobs.append(
        JobSpec(
            name=str(facts.get("required_context", "gate") or "gate"),
            image=f"{_PYTHON_AXIS}:{primary_py}",
            tags=_gitlab_tags_for(primary_runner, runner_labels),
            needs=tuple(upstream),
            parent_needs=(("WORKSHOP_PARENT_PIPELINE_ID", "plan"),),
            always=True,
            access="minimal",
            env=(
                ("FORGE_TOKEN", DefaultToken()),
                *_gitlab_committer_env("gitlab-ci", prog, writes=True),
            ),
            timeout_minutes=timeout,
            steps=tuple(gate_steps),
            stage="gate",
        )
    )
    child_wf = WorkflowSpec(
        name="ci-child",
        jobs=tuple(jobs),
        default_branch=str(facts.get("default_branch", "main") or "main"),
    )
    rendered = GitlabCI().render_child(child_wf)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(rendered, encoding="utf-8")
    return dest


def _pr_narrowing(
    root: Path,
    packages: tuple[Package, ...],
    run: RunContext | None,
    *,
    store: StateStore | None = None,
) -> tuple[PRNarrowing | None, tuple[str, ...]]:
    """Classify a pull request's changed files into its narrowing tier, or ``None``.

    Applies identically to same-repo and fork ``pull_request`` runs without
    ``EVERY_RUNNER_LABEL`` in a workspace declaring ``[ci] affected-legs``.
    Fails open to ``None`` (full matrix) if the base ref is absent or git
    cannot diff against it. Returns ``(narrowing, changed_paths)``.
    """
    from livery.workshop._graph import classify_pr_changes
    from livery.workshop._quality import affected_legs

    if run is None or run.event != "pull_request" or not run.base_ref:
        return None, ()
    base = run.base_ref
    try:
        paths = tuple(
            p for p in git.changed_paths(root, base) if not p.startswith(".workshop/")
        )
    except git.GitError:
        try:
            git.fetch(root)
            paths = tuple(
                p
                for p in git.changed_paths(root, base)
                if not p.startswith(".workshop/")
            )
        except git.GitError as error:
            if EVERY_RUNNER_LABEL not in run.labels and affected_legs(root):
                print(f"  legs: no diff against origin/{base} ({error}); full matrix")
            return None, ()
    if EVERY_RUNNER_LABEL in run.labels or not affected_legs(root):
        return None, paths
    narrowing = classify_pr_changes(
        root,
        packages,
        paths,
        before=lambda: git.merge_base(root, base),
        store=store,
        fetch_reads=store is None,
    )
    if (
        narrowing.tier == "full"
        and not narrowing.skip_check
        and not narrowing.skip_test
        and not narrowing.skip_docs
        and not narrowing.single_runner
    ):
        return None, paths
    return narrowing, paths


def _queue_changed_paths(root: Path, base_sha: str) -> tuple[str, ...] | None:
    """Repo-relative paths changed between *base_sha* and ``HEAD``, or ``None``."""
    if not base_sha:
        return None
    res = git.call(root, "diff", "--name-only", "--no-renames", "-z", base_sha, "HEAD")
    if res.code != 0:
        fetched = git.call(root, "fetch", "--no-tags", "origin", base_sha)
        if fetched.code != 0:
            git.call(root, "fetch", "--no-tags", "origin")
        res = git.call(
            root, "diff", "--name-only", "--no-renames", "-z", base_sha, "HEAD"
        )
        if res.code != 0:
            return None
    return tuple(sorted({p for p in res.stdout.split("\0") if p}))


def _queue_narrowing(
    root: Path,
    packages: tuple[Package, ...],
    run: RunContext | None,
    *,
    prov: BatchProvenance | None,
    store: StateStore | None = None,
) -> tuple[PRNarrowing | None, tuple[str, ...]]:
    """Classify a ``livery-queue/*`` batch's changes against ``prov.base_sha``.

    Honors ``prov.every_runner`` (never narrows when set) and requires
    ``[ci] affected-legs`` in the workspace contract. Fails open to ``None``
    when provenance or its ``base_sha`` diff is unavailable.
    """
    from livery.workshop._graph import classify_pr_changes
    from livery.workshop._quality import affected_legs

    if run is None or run.event != "push" or run.is_fork_pr or prov is None:
        return None, ()
    if not prov.base_sha:
        return None, ()
    paths = _queue_changed_paths(root, prov.base_sha)
    if paths is None:
        if not prov.every_runner and affected_legs(root):
            print(
                f"  legs: no diff against batch base {prov.base_sha[:12]}; full matrix"
            )
        return None, ()
    if prov.every_runner or not affected_legs(root):
        return None, paths
    narrowing = classify_pr_changes(
        root,
        packages,
        paths,
        before=prov.base_sha,
        store=store,
        fetch_reads=store is None,
    )
    if (
        narrowing.tier == "full"
        and not narrowing.skip_check
        and not narrowing.skip_test
        and not narrowing.skip_docs
        and not narrowing.single_runner
    ):
        return None, paths
    return narrowing, paths


def _try_verified_queue_early_out(
    root: Path,
    *,
    active_run: RunContext | None,
    expected_legs: tuple[str, ...],
    placeholder_matrix: dict[str, Any],
    output: Path | None,
    store: StateStore | None,
    record: bool,
) -> tuple[dict[str, Any], dict[str, int]] | None:
    """Skip check and docs when a ``livery-queue/*`` push is already proved.

    Requires a green, non-degraded ``proved/trees`` stamp covering every leg in
    *expected_legs* and zero active package escapes. Writes ``VerifiedPlan``
    with ``skip_docs=True`` onto ``plan/<run_id>`` so ``gate`` accepts skipped
    check and docs jobs cleanly. Fails open (returns ``None``) on any miss,
    degraded stamp, active escape, or plan write failure.
    """
    if (
        active_run is None
        or active_run.event != "push"
        or active_run.is_fork_pr
        or not expected_legs
    ):
        return None
    run_branch = active_run.head_ref or active_run.ref.removeprefix("refs/heads/")
    if not is_queue_branch(run_branch):
        return None
    if record and not active_run.run_id:
        return None
    tree_id = head_tree_id(root)
    if not tree_id:
        return None
    target_store = state_store(root) if store is None else store
    with git.remote_snapshot(target_store, fetch=("proved/trees", "escapes")):
        escaped, escaped_why = active_escaped_packages(root, store=store)
        if escaped_why or escaped:
            return None
        found_tree, why = read_proved_tree(root, tree_id, store=store)
        if why or found_tree is None or found_tree.degraded:
            return None
        if found_tree.kind == PROVED_TREE_BATCH_MEMBER:
            batch_tip, member_why = _verify_batch_member_tree(
                root,
                found_tree,
                expected_legs=expected_legs,
                store=store,
                allow_degraded=False,
            )
            if member_why or batch_tip is None or batch_tip.degraded:
                return None
        else:
            invalid_why = _validate_proved_main_tree(
                root,
                found_tree,
                expected_legs=expected_legs,
                store=store,
                allow_degraded=False,
            )
            if invalid_why:
                return None
        if record:
            write_plan_meta(
                root,
                active_run.run_id,
                {},
                verified_tree=tree_id,
                verified_branch=found_tree.branch,
                verified_run=found_tree.run,
                verified_kind=found_tree.kind,
                skip_docs=True,
                run_static=False,
                run_docs=False,
                run_test=False,
            )
    print(
        f"  plan: queue tree {tree_id[:12]} already proved green on run"
        f" {found_tree.run} ({found_tree.branch}) across all"
        f" {len(expected_legs)} leg(s); skipping static, test, and docs"
    )
    _write_plan_output(
        output, placeholder_matrix, run_static=False, run_docs=False, run_test=False
    )
    return placeholder_matrix, {}


def main_expected_legs(root: Path) -> tuple[str, ...]:
    """Every ``test-<runner>-<python>`` leg configured for ``main`` runs."""
    contract = load_contract(root / "workshop.toml")
    ci = contract.get("ci") or {}
    runners = [str(runner) for runner in ci.get("runners") or ["ubuntu-latest"]]
    versions = gate_pythons(root)
    return tuple(
        f"test-{runner}-{version}" for runner in runners for version in versions
    )


def _verify_batch_member_tree(
    root: Path,
    proved_tree: ProvedTree,
    *,
    expected_legs: tuple[str, ...],
    store: StateStore | None = None,
    allow_degraded: bool = False,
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
    known = _known_runners_for_root(root)
    valid_legs = non_degraded_legs(batch_tip, known_runners=known)
    if allow_degraded and batch_tip.degraded:
        degraded_set = set(batch_tip.degraded)
        required = {
            leg
            for leg in expected_legs
            if runner_of_leg(leg, known) not in degraded_set
        }
        if not required:
            return (
                None,
                f"referenced batch_tree {proved_tree.batch_tree[:12]} has no"
                " non-degraded proved leg",
            )
    else:
        required = set(expected_legs)
    missing = sorted(required - valid_legs)
    if missing:
        return (
            None,
            f"referenced batch_tree {proved_tree.batch_tree[:12]} missing proved"
            f" leg(s): {', '.join(missing)}",
        )
    return batch_tip, ""


def _validate_proved_main_tree(
    root: Path,
    proved_tree: ProvedTree,
    *,
    expected_legs: tuple[str, ...],
    store: StateStore | None = None,
    allow_degraded: bool = False,
) -> str:
    """Return ``""`` when *proved_tree* covers *expected_legs*, else a reason."""
    if proved_tree.kind == PROVED_TREE_BATCH_MEMBER:
        _batch_tip, member_why = _verify_batch_member_tree(
            root,
            proved_tree,
            expected_legs=expected_legs,
            store=store,
            allow_degraded=allow_degraded,
        )
        return member_why
    known = _known_runners_for_root(root)
    valid_legs = non_degraded_legs(proved_tree, known_runners=known)
    if allow_degraded and proved_tree.degraded:
        degraded_set = set(proved_tree.degraded)
        required = {
            leg
            for leg in expected_legs
            if runner_of_leg(leg, known) not in degraded_set
        }
        if not required:
            return "no non-degraded leg proved"
    else:
        required = set(expected_legs)
    missing = sorted(required - valid_legs)
    if missing:
        return f"missing proved leg(s): {', '.join(missing)}"
    return ""


def _can_promote_proved_tree_read_only(
    root: Path,
    proved_tree: ProvedTree,
    *,
    expected_legs: Sequence[str],
    store: StateStore | None = None,
) -> tuple[bool, str]:
    """Read-only check that source ``proved/<branch>/<leg>`` refs exist on *store*."""
    from livery.workshop._shard import platform_leg

    if proved_tree.kind == PROVED_TREE_BATCH_MEMBER:
        return False, "batch-member tree"
    if proved_tree.branch == MAIN:
        return True, ""
    target_store = state_store(root) if store is None else store
    branch_slug = git.slug(proved_tree.branch.strip().removeprefix("refs/heads/"))
    if proved_tree.degraded:
        degraded_set = set(proved_tree.degraded)
        known = _known_runners_for_root(root)
        eff_legs = [
            leg
            for leg in expected_legs
            if runner_of_leg(leg, known) not in degraded_set
        ]
    else:
        eff_legs = list(expected_legs)
    leg_slugs = sorted({git.slug(platform_leg(leg)) for leg in eff_legs if leg})
    if not leg_slugs:
        return True, ""
    listed = PROVED_FAMILY.listed(target_store)
    if listed is None:
        return False, "proved refs could not be listed"
    available = {leg_s for base_s, leg_s in listed if base_s == branch_slug}
    if not is_queue_branch(proved_tree.branch):
        missing = [leg_s for leg_s in leg_slugs if leg_s not in available]
        if missing:
            return False, f"missing source proved ref(s): {', '.join(missing)}"
    return True, ""


def _promote_main_never(
    root: Path,
    *,
    run: RunContext,
    store: StateStore | None = None,
    record: bool = True,
    extra_skip_docs: bool = False,
    read_only: bool = False,
) -> tuple[bool, bool, bool]:
    """Promote HEAD's proved + coverage records under ``main-check = "never"``.

    Returns ``(promoted, skip_docs, plan_written)``. Missing, partial, or
    unproved state-store records never fail the run: the state store can always
    be wiped cleanly with no negative effect beyond losing cached proofs until
    the next run repopulates them. Never prematurely promotes a ``batch-member``
    tree.
    """
    expected_legs = main_expected_legs(root)
    tree_id = head_tree_id(root)
    if not tree_id or not expected_legs:
        print("  fold: main-check=never; no tree or legs to promote")
        return False, extra_skip_docs, False
    target_store = state_store(root) if store is None else store
    with git.remote_snapshot(target_store, fetch=("proved/trees",)):
        proved_tree, why = read_proved_tree(root, tree_id, store=store)
        if why or proved_tree is None:
            detail = why or "no proved/trees record"
            print(
                f"  fold: main-check=never; tree {tree_id[:12]} not promoted ({detail})"
            )
            return False, extra_skip_docs, False
        invalid_why = _validate_proved_main_tree(
            root,
            proved_tree,
            expected_legs=expected_legs,
            store=store,
            allow_degraded=True,
        )
        if invalid_why:
            print(
                f"  fold: main-check=never; tree {tree_id[:12]}"
                f" not promoted ({invalid_why})"
            )
            return False, extra_skip_docs, False
        if proved_tree.kind == PROVED_TREE_BATCH_MEMBER:
            superseded = is_superseded_on_main(root, run.head_sha)
            eff_skip = superseded or extra_skip_docs
            plan_written = False
            if record and run.run_id:
                write_plan_meta(
                    root,
                    run.run_id,
                    {},
                    verified_tree=tree_id,
                    verified_branch=proved_tree.branch,
                    verified_run=proved_tree.run,
                    verified_kind=PROVED_TREE_BATCH_MEMBER,
                    verified_superseded=superseded,
                    skip_docs=eff_skip,
                    run_static=False,
                    run_docs=(_has_contributed_docs(root) and not eff_skip),
                    run_test=False,
                )
                plan_written = True
            suffix = "; superseded on origin/main" if superseded else ""
            print(
                f"  fold: main-check=never; tree {tree_id[:12]} is a"
                f" batch-member of {proved_tree.batch_tree[:12]}; skipping"
                f" premature promotion to main{suffix}"
            )
            return False, eff_skip, plan_written
        if proved_tree.degraded:
            print(
                f"  note: tree proved in degraded mode"
                f" (skipped: {', '.join(proved_tree.degraded)})"
            )
        if read_only:
            promoted, promo_why = _can_promote_proved_tree_read_only(
                root,
                proved_tree,
                expected_legs=expected_legs,
                store=store,
            )
        else:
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
            return False, extra_skip_docs, False
        plan_written = False
        if record and run.run_id:
            write_plan_meta(
                root,
                run.run_id,
                {},
                verified_tree=tree_id,
                verified_branch=proved_tree.branch,
                verified_run=proved_tree.run,
                skip_docs=extra_skip_docs,
                run_static=False,
                run_docs=(_has_contributed_docs(root) and not extra_skip_docs),
                run_test=False,
            )
            plan_written = True
    known = _known_runners_for_root(root)
    degraded_set = set(proved_tree.degraded)
    promoted_count = (
        sum(1 for leg in expected_legs if runner_of_leg(leg, known) not in degraded_set)
        if degraded_set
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
    return True, extra_skip_docs, plan_written


def promote_main_from_proved_tree(
    root: Path,
    *,
    run: RunContext,
    store: StateStore | None = None,
    record: bool = True,
) -> bool:
    """Directly promote HEAD's proved + coverage records to ``main`` in ``gate``.

    Used on ``push`` to ``main`` when effective ``[ci] main-check == "never"``
    (so ``legs`` and ``check`` were skipped by the workflow). Never prematurely
    promotes a ``batch-member`` tree and never fails when the state store is
    empty or missing a record. Returns True when a ``direct`` tree promoted
    cleanly, False otherwise.
    """
    promoted, _skip_docs, _written = _promote_main_never(
        root, run=run, store=store, record=record
    )
    return promoted


def _try_verified_main_early_out(
    root: Path,
    *,
    active_run: RunContext | None,
    expected_legs: tuple[str, ...],
    placeholder_matrix: dict[str, Any],
    output: Path | None,
    store: StateStore | None,
    record: bool,
    read_only: bool = False,
) -> tuple[dict[str, Any], dict[str, int]] | None:
    """Apply ``[ci] main-check`` policy and proved-tree early-out on ``main`` pushes."""
    if (
        active_run is None
        or not is_main_push(active_run)
        or not active_run.run_id
        or not expected_legs
    ):
        return None
    policy = main_check_policy(root)
    has_docs = _has_contributed_docs(root)

    if policy == "never":
        _promoted, skip_docs, _plan_written = _promote_main_never(
            root,
            run=active_run,
            store=store,
            record=record,
            read_only=read_only,
        )
        run_docs = has_docs and not skip_docs
        _write_plan_output(
            output,
            placeholder_matrix,
            run_static=False,
            run_docs=run_docs,
            run_test=False,
        )
        return placeholder_matrix, {}

    if policy == "always":
        return None

    tree_id = head_tree_id(root)
    if not tree_id:
        return None
    target_store = state_store(root) if store is None else store

    with git.remote_snapshot(target_store, fetch=("proved/trees", "escapes")):
        escaped, escaped_why = active_escaped_packages(root, store=store)
        if escaped_why or escaped:
            return None
        found_tree, why = read_proved_tree(root, tree_id, store=store)
        if why or found_tree is None:
            return None
        proved_tree = found_tree
        invalid_why = _validate_proved_main_tree(
            root,
            proved_tree,
            expected_legs=expected_legs,
            store=store,
        )
        if invalid_why:
            return None
        if proved_tree.kind == PROVED_TREE_BATCH_MEMBER:
            superseded = is_superseded_on_main(root, active_run.head_sha)
            run_docs = has_docs and not superseded
            if record:
                write_plan_meta(
                    root,
                    active_run.run_id,
                    {},
                    verified_tree=tree_id,
                    verified_branch=proved_tree.branch,
                    verified_run=proved_tree.run,
                    verified_kind=PROVED_TREE_BATCH_MEMBER,
                    verified_superseded=superseded,
                    skip_docs=not run_docs,
                    run_static=False,
                    run_docs=run_docs,
                    run_test=False,
                )
            extra = " and docs (superseded on origin/main)" if superseded else ""
            print(
                f"  plan: tree {tree_id[:12]} is a batch-member of"
                f" {proved_tree.batch_tree[:12]} (run {proved_tree.run});"
                f" skipping static and test{extra} without premature promotion"
            )
            _write_plan_output(
                output,
                placeholder_matrix,
                run_static=False,
                run_docs=run_docs,
                run_test=False,
            )
            return placeholder_matrix, {}
        if proved_tree.degraded:
            print(
                f"  note: tree proved in degraded mode"
                f" (skipped: {', '.join(proved_tree.degraded)})"
            )
        if read_only:
            promoted, promo_why = _can_promote_proved_tree_read_only(
                root,
                proved_tree,
                expected_legs=expected_legs,
                store=store,
            )
        else:
            promoted, promo_why = promote_proved_tree_to_main(
                root,
                proved_tree,
                expected_legs=expected_legs,
                store=store,
            )
        if not promoted:
            print(
                f"  plan: tree {tree_id[:12]} proved on run {proved_tree.run}"
                f" ({proved_tree.branch}), but promotion to main failed"
                f" ({promo_why}); running checks"
            )
            return None
        if record:
            write_plan_meta(
                root,
                active_run.run_id,
                {},
                verified_tree=tree_id,
                verified_branch=proved_tree.branch,
                verified_run=proved_tree.run,
                skip_docs=False,
                run_static=False,
                run_docs=has_docs,
                run_test=False,
            )
    print(
        f"  plan: tree {tree_id[:12]} already proved green on run {proved_tree.run}"
        f" ({proved_tree.branch}) across all {len(expected_legs)} leg(s);"
        " skipping static and test"
    )
    _write_plan_output(
        output,
        placeholder_matrix,
        run_static=False,
        run_docs=has_docs,
        run_test=False,
    )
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
        or EVERY_RUNNER_LABEL in run.labels
        or not run.base_ref
    ):
        return None
    base = run.base_ref
    try:
        paths = tuple(
            p for p in git.changed_paths(root, base) if not p.startswith(".workshop/")
        )
    except git.GitError:
        try:
            git.fetch(root)
            paths = tuple(
                p
                for p in git.changed_paths(root, base)
                if not p.startswith(".workshop/")
            )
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
    trigger: str,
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
    leg = f"test-{runner}-{version}"
    leg_run = dataclasses.replace(run, leg=leg) if run is not None else None
    target_platform = Platform(os=runner, image="", python=version)
    ctx = PhaseContext(
        root=root,
        packages=all_packages,
        subset=leg_packages,
        test_only_packages=test_only_paths,
        trigger=trigger,
        shard=ONE,
    )
    candidates = [
        (rec, tgt)
        for rec, tgt in _candidate_units(ctx, leg=leg)
        if tgt in leg_pkg_paths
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


def plan_ci(
    root: Path,
    *,
    trigger: str = "pull-request",
    run: RunContext | None = None,
    output: Path | None = None,
    emit_gitlab_child: Path | None = None,
    store: StateStore | None = None,
    record: bool = True,
    read_only: bool = False,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Plan ``static`` / ``docs`` / ``test`` jobs, tool subsets, and ``plan-meta``.

    Writes ephemeral ``.workshop/plan-meta/plan.json`` (zero git ref writes),
    spools ``plan``'s own Perfetto trace into ``.workshop/plan-meta/_traces/``
    when profiling is enabled, emits ``matrix``, ``run_static``, ``run_docs``,
    and ``run_test`` to *output*, and optionally renders GitLab ``child.yml``
    to *emit_gitlab_child*.
    """
    from livery.workshop._ci_generate import _PYTHON_AXIS, leg_tool_subset
    from livery.workshop._runners import resolve_runner_labels
    from livery.workshop._shard import Shard

    active_run = run_context() if run is None else run
    runners, opt_runners, configured, runner_labels, include_runs_on, ci = (
        _configured_runner_plan(root, active_run)
    )
    versions = gate_pythons(root)
    expected_legs = tuple(
        f"test-{runner}-{version}" for runner in runners for version in versions
    )
    has_split = any(
        configured.get(runner, 1) > 1 for runner in (*runners, *opt_runners)
    )
    placeholder_matrix = _placeholder_entry(
        runners[0],
        versions[0],
        runner_labels=runner_labels,
        include_runs_on=include_runs_on,
    )
    has_docs = _has_contributed_docs(root)

    def _finish(
        matrix_val: dict[str, Any],
        counts_val: dict[str, int],
        *,
        run_static: bool,
        run_docs: bool,
        run_test: bool,
    ) -> tuple[dict[str, Any], dict[str, int]]:
        if emit_gitlab_child is not None:
            _emit_gitlab_child_pipeline(
                root,
                emit_gitlab_child,
                matrix=matrix_val,
                run_static=run_static,
                run_docs=run_docs,
                run_test=run_test,
                runner_labels=runner_labels,
                primary_runner=runners[0],
                primary_py=versions[-1],
            )
        return matrix_val, counts_val

    early_out = _try_verified_main_early_out(
        root,
        active_run=active_run,
        expected_legs=expected_legs,
        placeholder_matrix=placeholder_matrix,
        output=output,
        store=store,
        record=record,
        read_only=read_only,
    )
    if early_out is not None:
        return _finish(
            early_out[0],
            early_out[1],
            run_static=False,
            run_docs=has_docs,
            run_test=False,
        )

    queue_early_out = _try_verified_queue_early_out(
        root,
        active_run=active_run,
        expected_legs=expected_legs,
        placeholder_matrix=placeholder_matrix,
        output=output,
        store=store,
        record=record,
    )
    if queue_early_out is not None:
        return _finish(
            queue_early_out[0],
            queue_early_out[1],
            run_static=False,
            run_docs=False,
            run_test=False,
        )

    degraded_skipped: tuple[DegradedRunner, ...] = ()
    if active_run is not None and is_degradable_run(active_run.event, active_run.ref):
        degraded = active_degraded_runners(root)
        if degraded:
            runners, default_skipped = apply_degraded_runners(runners, degraded)
            degraded_names = {entry.runner for entry in degraded}
            opt_skipped = tuple(
                entry for entry in degraded if entry.runner in set(opt_runners)
            )
            opt_runners = [r for r in opt_runners if r not in degraded_names]
            degraded_skipped = (*default_skipped, *opt_skipped)
            for deg in degraded_skipped:
                print(
                    f"WARNING: degraded mode — skipping {deg.runner}"
                    f" until {deg.format_expiry()} ({SKIP_RUNNERS_VAR})"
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
                f"  plan: ignoring degraded mode on {active_run.event} run"
                f" ({SKIP_RUNNERS_VAR}: {names})"
            )

    packages = discover_packages(root)
    for pkg in packages:
        if pkg.runners:
            effective_package_runners(pkg, ci)
        if pkg.test_routes:
            validate_package_test_routes(pkg, ci)
    run_branch = (
        active_run.head_ref or active_run.ref.removeprefix("refs/heads/")
        if active_run is not None
        else ""
    )
    is_queue_push = (
        active_run is not None
        and active_run.event == "push"
        and not active_run.is_fork_pr
        and is_queue_branch(run_branch)
    )
    batch_prov: BatchProvenance | None = None
    if is_queue_push:
        target_store = state_store(root) if store is None else store
        with git.remote_snapshot(target_store, fetch=(QUEUE_BATCHES.name,)):
            prov, prov_why = read_batch_provenance(root, run_branch, store=target_store)
        if not prov_why and prov is not None:
            batch_prov = prov

    if is_queue_push:
        narrowing, pr_changed_paths = _queue_narrowing(
            root, packages, active_run, prov=batch_prov, store=store
        )
    else:
        narrowing, pr_changed_paths = _pr_narrowing(
            root, packages, active_run, store=store
        )
    subject = "queue batch" if is_queue_push else "PR"
    narrowed_tier = ""
    narrowed_tree = ""
    skip_docs = narrowing.skip_docs if narrowing is not None else False
    run_docs = has_docs and not skip_docs

    if narrowing is not None and narrowing.skip_check:
        tree_id = head_tree_id(root)
        if tree_id:
            if record:
                write_plan_meta(
                    root,
                    active_run.run_id if active_run is not None else "",
                    {},
                    narrowed_tier=narrowing.tier,
                    narrowed_tree=tree_id,
                    skip_check=True,
                    skip_docs=narrowing.skip_docs,
                    run_static=False,
                    run_docs=run_docs,
                    run_test=False,
                )
            skipped = (
                "static, test, and docs" if narrowing.skip_docs else "static and test"
            )
            print(
                f"  plan: {narrowing.tier} {subject} ({narrowing.reason});"
                f" skipping {skipped}"
            )
            _write_plan_output(
                output,
                placeholder_matrix,
                run_static=False,
                run_docs=run_docs,
                run_test=False,
            )
            return _finish(
                placeholder_matrix,
                {},
                run_static=False,
                run_docs=run_docs,
                run_test=False,
            )

    if narrowing is not None and narrowing.skip_test:
        tree_id = head_tree_id(root)
        if tree_id:
            if record:
                write_plan_meta(
                    root,
                    active_run.run_id if active_run is not None else "",
                    {},
                    narrowed_tier=narrowing.tier,
                    narrowed_tree=tree_id,
                    skip_check=False,
                    skip_docs=narrowing.skip_docs,
                    run_static=True,
                    run_docs=run_docs,
                    run_test=False,
                )
            skipped = "test and docs" if narrowing.skip_docs else "test"
            print(
                f"  plan: static-only {subject} ({narrowing.reason});"
                f" skipping {skipped}"
            )
            _write_plan_output(
                output,
                placeholder_matrix,
                run_static=True,
                run_docs=run_docs,
                run_test=False,
            )
            return _finish(
                placeholder_matrix,
                {},
                run_static=True,
                run_docs=run_docs,
                run_test=False,
            )

    if (
        narrowing is not None
        and narrowing.single_runner
        and (len(runners) > 1 or configured.get(runners[0], 1) > 1)
    ):
        tree_id = head_tree_id(root)
        if tree_id:
            runners = runners[:1]
            narrowed_tier = narrowing.tier
            narrowed_tree = tree_id
            print(
                f"  plan: {narrowing.tier} {subject} ({narrowing.reason});"
                f" running {runners[0]} alone (1 shard)"
            )
    if skip_docs and not narrowed_tier:
        tree_id = head_tree_id(root)
        if tree_id:
            narrowed_tier = narrowing.tier if narrowing is not None else "full"
            narrowed_tree = tree_id
        else:
            skip_docs = False
            run_docs = has_docs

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
    batch_extra_bases: tuple[str, ...] = (
        batch_prov.lookup_bases() if batch_prov is not None else ()
    )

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

    pr_affected_paths: frozenset[str] | None = None
    if (
        is_queue_push
        and batch_prov is not None
        and not batch_prov.every_runner
        and batch_prov.base_sha
        and pr_changed_paths
    ):
        from livery.workshop._graph import affected_from_paths

        q_scope = affected_from_paths(
            root, packages, pr_changed_paths, before=batch_prov.base_sha
        )
        if q_scope is not None:
            pr_affected_paths = frozenset(
                {pkg.path for pkg in q_scope.packages} | set(q_scope.examples)
            )
    else:
        pr_affected_paths = _pr_affected_package_paths(root, packages, active_run)

    planned: dict[str, int] = {}
    planned_scopes: dict[str, dict[str, Any]] = {}
    evaluated_scopes: dict[str, dict[str, Any]] = {}
    tool_packages: dict[str, tuple[str, ...]] = {}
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
                    trigger=trigger,
                    store=store,
                    extra_bases=batch_extra_bases,
                )
                if needed:
                    needed_any = True
                else:
                    print(f"  plan: test-{opt_runner}-{version}: {reason}; omitted")
            if needed_any:
                active_runners.append(opt_runner)

        active_platforms = [
            (runner, version) for runner in active_runners for version in versions
        ]
        measured = (
            _balance_readings(root, store=store, platforms=active_platforms)
            if has_split and items_by_step
            else {}
        )
        before = checkout_time(root) if has_split and items_by_step else None

        split_specs: list[tuple[str, str, int, str]] = []
        for runner in active_runners:
            max_shards = (
                1 if narrowed_tier == "platform-neutral" else configured.get(runner, 1)
            )
            for version in versions:
                leg = f"test-{runner}-{version}"
                if not has_split or not items_by_step:
                    planned[leg] = max_shards
                    leg_counts[(runner, version)] = max_shards
                else:
                    split_specs.append((runner, version, max_shards, leg))

        def _evaluate(
            spec: tuple[str, str, int, str],
        ) -> tuple[
            str,
            str,
            int,
            str,
            int,
            str,
            int,
            int,
            int,
            str,
            tuple[str, ...],
            tuple[str, ...],
        ]:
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
                    trigger=trigger,
                    store=store,
                    installed_dists=installed_dists,
                    extra_bases=batch_extra_bases,
                    changed_paths=pr_changed_paths,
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
                        f"  plan: {leg}: extra-items provider {provider_name}"
                        f" failed ({error})"
                    )
                    continue
                extra_items.update(
                    item for item in found_extra if item not in selected_set
                )
            sizing_items = (
                tuple(sorted(selected_set | extra_items)) if extra_items else selected
            )
            sizing_suites = {
                s.path
                for s in leg_suites
                if any(item.startswith(f"{s.path}/") for item in sizing_items)
            }
            tool_pkgs = tuple(sorted(set(scope_pkgs) | sizing_suites))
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
                tool_pkgs,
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
            tool_pkgs,
        ) in results:
            planned[leg] = count
            leg_counts[(runner, version)] = count
            tool_packages[leg] = tool_pkgs
            scope_payload = {
                "scope": scope_name,
                "packages": list(scope_pkgs),
            }
            evaluated_scopes[leg] = scope_payload
            if count > 1:
                planned_scopes[leg] = scope_payload
            extra_note = f" (+{extra_count} extra)" if extra_count else ""
            suffix = f" ({note})" if note else ""
            print(
                f"  plan: {leg}: {sel_count} of {total_leg_items} item(s)"
                f" selected{extra_note} -> {count} of {max_shards} shard(s){suffix}"
            )

    before_total = sum(
        max(1, leg_counts.get((runner, version), 1))
        for runner in active_runners
        for version in versions
    )
    leg_counts, clamped_changes = _clamp_matrix_shards(
        active_runners, versions, leg_counts
    )
    if clamped_changes:
        for (runner, version), count in leg_counts.items():
            leg = f"test-{runner}-{version}"
            planned[leg] = count
        after_total = sum(leg_counts.values())
        print(
            f"  plan: clamped test matrix from {before_total} to {after_total}"
            f" job(s) (limit {MAX_GITHUB_MATRIX_JOBS}):"
            f" {', '.join(clamped_changes)}"
        )

    skipped_names = tuple(entry.runner for entry in degraded_skipped)
    degraded_str = ",".join(skipped_names)

    include_entries: list[dict[str, Any]] = []
    for runner in active_runners:
        runner_pkgs = [
            pkg.path for pkg in packages if runner in package_all_runners(pkg, ci)
        ]
        for version in versions:
            leg = f"test-{runner}-{version}"
            count = leg_counts.get((runner, version), 1)
            scope_entry = planned_scopes.get(leg) or evaluated_scopes.get(leg)
            if scope_entry is not None:
                scope_name = str(scope_entry.get("scope", "full"))
                scope_pkgs = tuple(str(p) for p in scope_entry.get("packages", ()))
                tool_pkgs = tool_packages.get(leg, scope_pkgs)
            elif pr_affected_paths is not None:
                cand_paths = (
                    (*runner_pkgs, ws_suite.path)
                    if ws_suite is not None
                    and runner in package_all_runners(ws_suite, ci)
                    else tuple(runner_pkgs)
                )
                active_for_leg = tuple(p for p in cand_paths if p in pr_affected_paths)
                scope_name = "affected" if active_for_leg else "full"
                scope_pkgs = active_for_leg if active_for_leg else tuple(runner_pkgs)
                tool_pkgs = scope_pkgs
            else:
                scope_name = "full"
                scope_pkgs = tuple(runner_pkgs)
                tool_pkgs = scope_pkgs

            full_leg_paths = (
                (*runner_pkgs, ws_suite.path)
                if ws_suite is not None
                else tuple(runner_pkgs)
            )
            active_pkg_paths = (
                tool_pkgs
                if scope_name == "affected"
                else (() if scope_name == "nothing" else full_leg_paths)
            )
            leg_tools, skip_native = leg_tool_subset(root, active_pkg_paths)
            sync_tools_val = ",".join(leg_tools)
            skip_native_val = "1" if skip_native else ""
            pinned_scope_val = (
                ""
                if scope_entry is None and pr_affected_paths is None and count <= 1
                else _encode_pinned_scope(scope_name, scope_pkgs)
            )

            shard_labels = (
                [""]
                if count <= 1
                else [str(Shard(idx, count)) for idx in range(1, count + 1)]
            )
            for shard_str in shard_labels:
                labels = resolve_runner_labels(runner, runner_labels)
                label_str = (
                    f"test ({runner}, {version}, {shard_str})"
                    if shard_str
                    else f"test ({runner}, {version})"
                )
                entry: dict[str, Any] = {
                    "label": label_str,
                    "os": runner,
                    "runs_on": labels[0] if len(labels) == 1 else list(labels),
                }
                entry[_PYTHON_AXIS] = version
                entry["shard"] = shard_str
                entry["scope"] = pinned_scope_val
                entry["degraded"] = degraded_str
                entry["sync_tools"] = sync_tools_val
                entry["skip_native_sync"] = skip_native_val
                include_entries.append(entry)

    matrix: dict[str, Any] = {"include": include_entries}
    if record:
        write_plan_meta(
            root,
            active_run.run_id if active_run is not None else "",
            planned,
            scopes=planned_scopes or None,
            narrowed_tier=narrowed_tier,
            narrowed_tree=narrowed_tree,
            skip_check=False,
            skip_docs=skip_docs,
            run_static=True,
            run_docs=run_docs,
            run_test=True,
            degraded_runners=skipped_names or None,
            degraded_tree=head_tree_id(root) if skipped_names else "",
        )
    _write_plan_output(
        output,
        matrix,
        run_static=True,
        run_docs=run_docs,
        run_test=True,
    )
    return _finish(
        matrix,
        planned,
        run_static=True,
        run_docs=run_docs,
        run_test=True,
    )
