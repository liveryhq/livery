"""Single-home event-agnostic CI and desk run planner (``plan_run``).

Every trigger — desk (``fm check``), pull requests, merge-queue batch
branches, ``main`` pushes, and periodic ``audit`` / ``workflow_dispatch`` —
passes through `plan_run` differing only in `RunPolicy`:

- ``platform_neutral_mode``: ``"primary"`` for desk, PR, queue batch, and
  ``main`` pushes (so ``platform-neutral = true`` packages run only on the
  workspace's fixed primary runner), ``"all"`` for ``audit`` and
  ``workflow_dispatch``.
- ``use_proved``: ``True`` when proved unit/item records may skip already-green
  work, ``False`` on fresh ``audit`` / ``workflow_dispatch`` / ``--full`` runs.
- ``use_diff_narrowing``: ``True`` when ``[ci] affected-legs`` diff narrowing
  is enabled (per-package ``[ci] runners`` and ``platform-neutral = true``
  runner scoping apply unconditionally regardless of ``affected-legs``).

`plan_run` produces one authoritative `RunPlan` (serialized to
``.workshop/plan-meta/run-plan.json`` alongside ``plan.json``) consumed
directly by every leg without re-fetching proved, escapes, or durations refs
or recomputing selection. Each leg the run starts is one entry of the plan's
``matrix``, so the workflow holds one job and the plan alone decides what
runs where.

This module registers NO footman group or task at import time; the
``fm ci.plan`` CLI verb lives in ``livery.workshop._ci_tasks``.
"""

from __future__ import annotations

import dataclasses
import functools
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, ParamSpec, TypeAlias, cast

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
from livery.workshop._lookups import (
    ESCAPED,
    FULL_RUN,
    SELECTION_OFF,
    LegLookups,
    Match,
    leg_lookups,
)
from livery.workshop._metrics import SERIES
from livery.workshop._packages import (
    Package,
    discover_packages,
    is_platform_neutral,
    workspace_suite,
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
    BatchProvenance,
    Platform,
    ProvedTree,
    _installed_distributions,
    _known_runners_for_root,
    active_escaped_packages,
    active_required_part_namespaces,
    affected_recorded_items,
    current_platform,
    decide_units,
    head_tree_id,
    is_queue_branch,
    is_superseded_on_main,
    leg_base,
    leg_platform,
    lookup_proved_rows_for_decision,
    non_degraded_legs,
    promote_proved_tree_to_main,
    read_batch_provenance,
    read_proved_tree,
    result_bases,
    shadow_select_items,
    unit_id,
)
from livery.workshop._pythons import gate_pythons
from livery.workshop._runners import (
    allowed_runners,
    effective_package_runners,
    has_remapped_runners,
    optional_runners,
    package_all_runners,
    package_test_route_runners,
    platform_runners,
    resolve_runner_labels,
    root_runners,
    runner_of_leg,
    test_file_runners,
    validate_package_test_routes,
)
from livery.workshop._shard import (
    DOCS_ITEM,
    LEG_STEP,
    MIN_SHARD_SECONDS,
    ONE,
    Shard,
    checkout_time,
    partition,
    read_durations,
    shards_for_selection,
    write_plan_meta,
)
from livery.workshop._triggers import emitted_triggers, main_check_policy, shard_counts
from livery.workshop._variants import BASE_LEG

if TYPE_CHECKING:
    from livery.git import StateStore
    from livery.workshop._graph import RepositoryGraph
    from livery.workshop._influence import Inputs
    from livery.workshop._phases import PhaseContext
    from livery.workshop._steps import StepRecord

#: Authoritative serialized `RunPlan` path inside the ``plan-meta`` artifact.
RUN_PLAN_FILE = ".workshop/plan-meta/run-plan.json"

#: Fallback path checked when reading a standalone serialized `RunPlan`.
LEGACY_RUN_PLAN_FILE = ".workshop/run-plan.json"

#: Maximum number of jobs GitHub Actions permits in a single ``strategy.matrix``.
MAX_GITHUB_MATRIX_JOBS = 256

#: Initial newest-row tail read from ``refs/workshop/metrics`` for balance sizing.
_BALANCE_TAIL_BATCH = 50

#: Upper bound on newest rows read when recent runs are narrowed or red.
_BALANCE_TAIL_MAX = 200

#: How many of a base leg's steps run side by side on one runner: the leg's
#: predicted wall is its steps' summed seconds divided by this.
_BASE_OVERLAP = 2

#: The most legs the steps that vary over nothing are split across.
_MAX_BASE_SHARDS = 4

#: Narrowing tier name produced by `_classify_changes`.
PlanTier: TypeAlias = Literal[
    "no-check", "verified", "platform-neutral", "affected", "full"
]

#: Mode controlling which runners ``platform-neutral = true`` packages require.
PlatformNeutralMode: TypeAlias = Literal["primary", "all"]

#: The workspace's files by unit, each with its category, or None when they
#: are not listed (`livery.workshop._steps.catalogue`).
HeldFiles: TypeAlias = Mapping[str, tuple[tuple[str, str], ...]] | None


@dataclass(frozen=True)
class RunPolicy:
    """Policy parameters differentiating desk, PR, batch, ``main``, and audit runs."""

    platform_neutral_mode: PlatformNeutralMode = "primary"
    use_proved: bool = True
    use_diff_narrowing: bool = True
    allow_degrade: bool = False
    main_check: str = "if-unproved"
    changed_paths: tuple[str, ...] | None = None
    before_ref: str = ""
    extra_bases: tuple[str, ...] = ()
    fetch_reads: bool = False


@dataclass(frozen=True)
class LegPlan:
    """Authoritative execution plan for one ``test-<runner>-<python>`` leg."""

    leg: str
    runner: str
    version: str
    shards: int
    scope: Literal["full", "affected", "nothing"]
    packages: tuple[str, ...] = ()
    skip_units: tuple[str, ...] = ()
    proving_branch: str = ""
    selected_items: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    skipped_fingerprints: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    durations: Mapping[str, float] = field(default_factory=dict)
    duration_head: float = 0.0
    duration_rows: tuple[str, ...] = ()
    durations_loaded: bool = False
    sync_tools: tuple[str, ...] = ()
    skip_native_sync: bool = False
    lookups: LegLookups = field(default_factory=LegLookups)

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "leg": self.leg,
            "runner": self.runner,
            "version": self.version,
            "shards": self.shards,
            "scope": self.scope,
            "packages": list(self.packages),
            "skip_units": list(self.skip_units),
            "proving_branch": self.proving_branch,
            "selected_items": {
                step: list(items) for step, items in sorted(self.selected_items.items())
            },
            "skipped_fingerprints": {
                step: dict(sorted(fps.items()))
                for step, fps in sorted(self.skipped_fingerprints.items())
            },
            "durations": dict(sorted(self.durations.items())),
            "duration_head": self.duration_head,
            "duration_rows": list(self.duration_rows),
            "durations_loaded": self.durations_loaded,
            "sync_tools": list(self.sync_tools),
            "skip_native_sync": self.skip_native_sync,
            "lookups": self.lookups.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LegPlan:
        """Deserialize a `LegPlan` from JSON mapping data."""
        raw_scope = str(data.get("scope", "full") or "full")
        scope: Literal["full", "affected", "nothing"]
        if raw_scope == "affected":
            scope = "affected"
        elif raw_scope == "nothing":
            scope = "nothing"
        else:
            scope = "full"
        raw_sel = data.get("selected_items") or {}
        selected_items: dict[str, tuple[str, ...]] = (
            {
                str(step): tuple(str(i) for i in items)
                for step, items in raw_sel.items()
                if isinstance(items, list)
            }
            if isinstance(raw_sel, Mapping)
            else {}
        )
        raw_fps = data.get("skipped_fingerprints") or {}
        skipped_fingerprints: dict[str, dict[str, str]] = (
            {
                str(step): {str(k): str(v) for k, v in fps.items()}
                for step, fps in raw_fps.items()
                if isinstance(fps, Mapping)
            }
            if isinstance(raw_fps, Mapping)
            else {}
        )
        raw_dur = data.get("durations") or {}
        durations: dict[str, float] = (
            {str(k): float(v) for k, v in raw_dur.items()}
            if isinstance(raw_dur, Mapping)
            else {}
        )
        return cls(
            leg=str(data.get("leg", "") or ""),
            runner=str(data.get("runner", "") or ""),
            version=str(data.get("version", "") or ""),
            shards=int(data.get("shards", 1) or 1),
            scope=scope,
            packages=tuple(str(p) for p in data.get("packages") or ()),
            skip_units=tuple(str(u) for u in data.get("skip_units") or ()),
            proving_branch=str(data.get("proving_branch", "") or ""),
            selected_items=selected_items,
            skipped_fingerprints=skipped_fingerprints,
            durations=durations,
            duration_head=float(data.get("duration_head", 0.0) or 0.0),
            duration_rows=tuple(str(r) for r in data.get("duration_rows") or ()),
            durations_loaded=bool(data.get("durations_loaded", False)),
            sync_tools=tuple(str(t) for t in data.get("sync_tools") or ()),
            skip_native_sync=bool(data.get("skip_native_sync", False)),
            lookups=LegLookups.from_dict(data.get("lookups") or {}),
        )


@dataclass(frozen=True)
class BaseShard:
    """One leg of the steps whose verdict is the same everywhere.

    Attributes:
        steps: The steps the leg runs, by name; empty for a leg that only
            builds the docs.
        docs: Whether the leg also builds the documentation site.
        sync_tools: The tools the leg installs.
    """

    steps: tuple[str, ...] = ()
    docs: bool = False
    sync_tools: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "steps": list(self.steps),
            "builds_docs": self.docs,
            "sync_tools": list(self.sync_tools),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BaseShard:
        """Deserialize a `BaseShard` from JSON mapping data."""
        return cls(
            steps=tuple(str(s) for s in data.get("steps") or ()),
            docs=bool(data.get("builds_docs", False)),
            sync_tools=tuple(str(t) for t in data.get("sync_tools") or ()),
        )


@dataclass(frozen=True)
class RunPlan:
    """Authoritative plan emitted once by `plan_run` and consumed by all jobs."""

    tree: str
    run_id: str
    scope: Literal["full", "affected", "nothing"]
    tier: str
    skip_check: bool
    skip_docs: bool
    reason: str = ""
    base: tuple[BaseShard, ...] = ()
    base_skip_units: tuple[str, ...] = ()
    base_proving_branch: str = ""
    legs: Mapping[str, LegPlan] = field(default_factory=dict)
    matrix: dict[str, Any] = field(default_factory=dict)
    shards: dict[str, int] = field(default_factory=dict)
    escaped_packages: tuple[str, ...] = ()
    degraded_runners: tuple[str, ...] = ()
    verified_tree: str = ""
    verified_branch: str = ""
    verified_run: str = ""
    verified_kind: str = ""
    verified_superseded: bool = False

    @property
    def checks(self) -> bool:
        """Whether a leg runs steps whose verdict is the same everywhere."""
        return any(shard.steps for shard in self.base)

    @property
    def docs(self) -> bool:
        """Whether a leg builds the documentation site."""
        return any(shard.docs for shard in self.base)

    @property
    def tests(self) -> bool:
        """Whether a leg runs steps that vary over a dimension."""
        return bool(self.legs)

    @property
    def jobs(self) -> tuple[str, ...]:
        """The names of the legs the run starts, as the forge lists them."""
        return tuple(
            label
            for entry in self.matrix.get("include", ())
            if (label := str(entry.get("label", "") or ""))
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "version": 1,
            "tree": self.tree,
            "run_id": self.run_id,
            "scope": self.scope,
            "tier": self.tier,
            "reason": self.reason,
            "skip_check": self.skip_check,
            "skip_docs": self.skip_docs,
            "base": [shard.to_dict() for shard in self.base],
            "base_skip_units": list(self.base_skip_units),
            "base_proving_branch": self.base_proving_branch,
            "legs": {
                name: leg_plan.to_dict() for name, leg_plan in sorted(self.legs.items())
            },
            "matrix": self.matrix,
            "shards": dict(self.shards),
            "escaped_packages": list(self.escaped_packages),
            "degraded_runners": list(self.degraded_runners),
            "verified_tree": self.verified_tree,
            "verified_branch": self.verified_branch,
            "verified_run": self.verified_run,
            "verified_kind": self.verified_kind,
            "verified_superseded": self.verified_superseded,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RunPlan:
        """Deserialize a `RunPlan` from JSON mapping data."""
        raw_scope = str(data.get("scope", "full") or "full")
        scope: Literal["full", "affected", "nothing"]
        if raw_scope == "affected":
            scope = "affected"
        elif raw_scope == "nothing":
            scope = "nothing"
        else:
            scope = "full"
        raw_legs = data.get("legs") or {}
        legs = (
            {
                str(name): LegPlan.from_dict(val)
                for name, val in raw_legs.items()
                if isinstance(val, Mapping)
            }
            if isinstance(raw_legs, Mapping)
            else {}
        )
        raw_matrix = data.get("matrix")
        matrix = dict(raw_matrix) if isinstance(raw_matrix, Mapping) else {}
        raw_shards = data.get("shards") or {}
        shards = (
            {str(k): int(v) for k, v in raw_shards.items()}
            if isinstance(raw_shards, Mapping)
            else {}
        )
        return cls(
            tree=str(data.get("tree", "") or ""),
            run_id=str(data.get("run_id", "") or ""),
            scope=scope,
            tier=str(data.get("tier", "full") or "full"),
            reason=str(data.get("reason", "") or ""),
            skip_check=bool(data.get("skip_check", False)),
            skip_docs=bool(data.get("skip_docs", False)),
            base=tuple(
                BaseShard.from_dict(shard)
                for shard in data.get("base") or ()
                if isinstance(shard, Mapping)
            ),
            base_skip_units=tuple(str(u) for u in data.get("base_skip_units") or ()),
            base_proving_branch=str(data.get("base_proving_branch", "") or ""),
            legs=legs,
            matrix=matrix,
            shards=shards,
            escaped_packages=tuple(str(p) for p in data.get("escaped_packages") or ()),
            degraded_runners=tuple(str(r) for r in data.get("degraded_runners") or ()),
            verified_tree=str(data.get("verified_tree", "") or ""),
            verified_branch=str(data.get("verified_branch", "") or ""),
            verified_run=str(data.get("verified_run", "") or ""),
            verified_kind=str(data.get("verified_kind", "") or ""),
            verified_superseded=bool(data.get("verified_superseded", False)),
        )


def write_run_plan(root: Path, plan: RunPlan) -> Path:
    """Write *plan* to ``.workshop/plan-meta/run-plan.json`` under *root*."""
    dest = root / RUN_PLAN_FILE
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(plan.to_dict(), sort_keys=True) + "\n", "utf-8")
    return dest


def read_run_plan(
    root: Path,
    run_id: str = "",
    *,
    expected_tree: str = "",
) -> tuple[RunPlan | None, str]:
    """Read and validate the serialized `RunPlan` under *root*."""
    path: Path | None = None
    for rel in (RUN_PLAN_FILE, LEGACY_RUN_PLAN_FILE):
        candidate = root / rel
        if candidate.is_file():
            path = candidate
            break
    if path is None:
        return None, "run-plan.json absent"
    try:
        raw = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError) as error:
        return None, f"unreadable run-plan.json: {error}"
    if not isinstance(raw, Mapping):
        return None, "malformed run-plan.json"
    plan = RunPlan.from_dict(raw)
    if run_id and plan.run_id and plan.run_id != run_id:
        return None, f"run-plan run_id mismatch ({plan.run_id} != {run_id})"
    if expected_tree and plan.tree and plan.tree != expected_tree:
        return (
            None,
            f"run-plan tree mismatch ({plan.tree[:12]} != {expected_tree[:12]})",
        )
    return plan, ""


@dataclass(frozen=True)
class _ChangeClassification:
    """Internal classification of changed paths for base, docs and test planning."""

    tier: Literal["no-check", "platform-neutral", "full"]
    skip_check: bool
    skip_docs: bool
    single_runner: bool
    reason: str = ""
    skip_test: bool = False


def _active_gated_steps(root: Path) -> tuple[StepRecord, ...]:
    """Every gated step CI runs for *root*, from mounted steps and declarations."""
    from livery.workshop._extensions import (
        enabled_steps,
        extension_names,
        installed_declaration,
        ships_declaration,
    )
    from livery.workshop._phases import declared_phases
    from livery.workshop._steps import (
        BASE_EXTENSION,
        off_in_ci,
        option_addresses,
        root_step_options,
        steps_by_name,
    )

    has_contract = (root / "workshop.toml").is_file()
    listed = extension_names(root) if has_contract else ()
    scope = frozenset(listed)
    phases = declared_phases(scope if listed else None)
    enabled_in_root = enabled_steps(root) if has_contract else frozenset()
    root_tables = dict(root_step_options(root)) if has_contract else {}

    def _root_disabled(record: StepRecord) -> bool:
        disabled = False
        for address in option_addresses(record):
            for key, value in root_tables.get(address, ()):
                if key == "enabled" and isinstance(value, bool):
                    disabled = not value
        return disabled or off_in_ci(record, root)

    by_name: dict[str, StepRecord] = {}
    for record in steps_by_name().values():
        spec = phases.get(record.phase)
        if spec is None or not spec.gated or record.isolated is True:
            continue
        if (
            record.extension != BASE_EXTENSION
            and record.extension not in scope
            and ships_declaration(record.extension)
        ):
            continue
        if _root_disabled(record):
            continue
        by_name[record.name] = record

    for ext in listed:
        decl = installed_declaration(ext, within=scope)
        if decl is None:
            continue
        records: list[StepRecord] = [
            rec for held in decl.phases.values() for rec in held
        ]
        for target, additions in decl.targets.items():
            if target in scope:
                records.extend(additions.steps)
        for record in records:
            if record.name in by_name or record.isolated is True:
                continue
            spec = phases.get(record.phase)
            if spec is None or not spec.gated:
                continue
            if not record.enabled and record.name not in enabled_in_root:
                continue
            if _root_disabled(record):
                continue
            by_name[record.name] = record
    return tuple(by_name.values())


def _docs_job_spec(root: Path) -> tuple[bool, Inputs | None, str]:
    """Return ``(exists, inputs, contributor_extension)`` for ``pull-request/docs``."""
    from livery.workshop._extensions import extension_names, installed_declaration
    from livery.workshop._triggers import contributed_jobs

    has_contract = (root / "workshop.toml").is_file()
    listed = extension_names(root) if has_contract else ()
    scope = frozenset(listed)
    for item in contributed_jobs("pull-request"):
        if item.job.name == "docs" and (not has_contract or item.extension in scope):
            return True, item.job.inputs, item.extension
    for ext in listed:
        decl = installed_declaration(ext, within=scope)
        if decl is None:
            continue
        for item in decl.additions.jobs:
            if item.trigger == "pull-request" and item.job.name == "docs":
                return True, item.job.inputs, ext
        for target, additions in decl.targets.items():
            if target not in scope:
                continue
            for item in additions.jobs:
                if item.trigger == "pull-request" and item.job.name == "docs":
                    return True, item.job.inputs, ext
    return False, None, ""


def _has_contributed_docs(root: Path) -> bool:
    """Whether ``pull-request`` has a contributed ``docs`` job."""
    return _docs_job_spec(root)[0]


def _provider_closure_touched(
    packages: tuple[Package, ...],
    provider_path: str,
    changed: tuple[str, ...],
) -> bool:
    """Whether any changed path lies under *provider_path* or its workspace deps."""
    from livery.workshop._graph import dependencies_closure

    if not provider_path:
        return False
    closure_pkgs = dependencies_closure(packages, {provider_path})
    prefixes = tuple(f"{pkg.path}/src/" for pkg in closure_pkgs)
    return any(path.startswith(prefixes) for path in changed)


def _docs_should_skip(
    root: Path,
    packages: tuple[Package, ...],
    changed: tuple[str, ...],
    *,
    resolve_before: Callable[[], str],
) -> bool:
    """Whether ``docs`` can be skipped from ``[ci.jobs.pull-request.docs.inputs]``."""
    from livery.workshop._extensions import (
        extension_names,
        extension_provider,
        installed_declaration,
    )
    from livery.workshop._influence import Changes, select

    exists, docs_inputs, contributor = _docs_job_spec(root)
    if not exists:
        return False
    if docs_inputs is None or docs_inputs.always:
        return False
    provider = extension_provider(contributor, packages) if contributor else ""
    before_val = resolve_before() if docs_inputs.widen is not None else ""
    changes = Changes(root, changed, before_val)
    try:
        if select(docs_inputs, changes, provider=provider, packages=packages).runs:
            return False
    except Exception:
        return False
    if _provider_closure_touched(packages, provider, changed):
        return False
    listed = extension_names(root) if (root / "workshop.toml").is_file() else ()
    scope = frozenset(listed)
    for ext in listed:
        decl = installed_declaration(ext, within=scope)
        if decl is None:
            continue
        contributes_docs = (
            "docs" in decl.phases
            or any(q.startswith("docs.") for q in decl.queries)
            or any(
                any(rec.phase == "docs" for rec in t_add.steps)
                or any(q.startswith("docs.") for q in decl.target_queries.get(t, ()))
                for t, t_add in decl.targets.items()
                if t in scope
            )
        )
        if contributes_docs:
            ext_provider = extension_provider(ext, packages)
            if _provider_closure_touched(packages, ext_provider, changed):
                return False
    return True


def _item_owner_package(
    root: Path, packages: tuple[Package, ...], item: str
) -> Package | None:
    """Owning package (or workspace test suite) for recorded test *item*."""
    from livery.workshop._packages import WORKSPACE_TESTS, workspace_suite

    best: Package | None = None
    for pkg in packages:
        if item.startswith(pkg.path + "/") and (
            best is None or len(pkg.path) > len(best.path)
        ):
            best = pkg
    if best is not None:
        return best
    if item.startswith(WORKSPACE_TESTS + "/"):
        return workspace_suite(root)
    return None


_P = ParamSpec("_P")


def _one_scan(
    classify: Callable[_P, _ChangeClassification],
) -> Callable[_P, _ChangeClassification]:
    """Run *classify*, whose first argument is the root, over one workspace scan.

    Every step's inputs are matched on their own, and a channel needs the
    paths the emitters write, which renders every workflow. Inside one
    scan that render happens once.
    """

    @functools.wraps(classify)
    def scanned(*args: _P.args, **kwargs: _P.kwargs) -> _ChangeClassification:
        from livery.workshop._provenance import (
            _workspace_scan_cache,  # pyright: ignore[reportPrivateUsage]
        )

        root = cast("Path", args[0])
        if not (root / "workshop.toml").is_file():
            return classify(*args, **kwargs)
        with _workspace_scan_cache(root):
            return classify(*args, **kwargs)

    return scanned


def _has_origin(root: Path) -> bool:
    """Whether *root* is a repository with an ``origin`` remote."""
    try:
        return git.has_remote(root)
    except git.GitError:
        return False


@_one_scan
def _classify_changes(
    root: Path,
    packages: tuple[Package, ...],
    paths: Iterable[str],
    *,
    before: str | Callable[[], str] = "",
    store: StateStore | None = None,
    fetch_reads: bool = False,
) -> _ChangeClassification:
    """Narrow the base, docs and test legs to changed paths, by graph and footprints.

    An empty diff returns ``no-check`` (``skip_check=True``) instead of
    falling open to ``full``.
    """
    from livery.workshop._composition import extension_set
    from livery.workshop._extensions import extension_provider
    from livery.workshop._graph import (
        affected_from_paths,
        step_widened_by_scope,
    )
    from livery.workshop._influence import Changes, select
    from livery.workshop._packages import workspace_suite
    from livery.workshop._steps import BASE_EXTENSION, WORKSPACE
    from livery.workshop._triggers import all_check_legs

    changed = tuple(paths)
    if isinstance(before, str):
        before_str = before

        def resolve_before() -> str:
            return before_str
    else:
        resolve_before = functools.cache(before)

    if not changed:
        skip_docs = _docs_should_skip(
            root, packages, changed, resolve_before=resolve_before
        )
        return _ChangeClassification(
            "no-check",
            skip_check=True,
            skip_docs=skip_docs,
            single_runner=False,
            reason="0 changed paths",
            skip_test=True,
        )

    skip_docs = _docs_should_skip(
        root, packages, changed, resolve_before=resolve_before
    )

    scope = affected_from_paths(root, packages, changed, before=resolve_before)
    if scope is None:
        return _ChangeClassification(
            "full",
            skip_check=False,
            skip_docs=skip_docs,
            single_runner=False,
            reason="root or unexplained change",
        )

    has_contract = (root / "workshop.toml").is_file()
    legs = tuple(all_check_legs(root)) if has_contract else ()
    can_query_store = (
        store is not None
        or fetch_reads
        or ((root / ".git").exists() and _has_origin(root))
    )
    affected_units: list[tuple[str, bool, bool]] = []
    for package in scope.packages:
        if (
            package.path in scope.test_dependents
            and package.test_selection == "on"
            and (scope.tests.get(package.path) == () or can_query_store)
        ):
            continue
        affected_units.append((package.path, is_platform_neutral(package), True))
    for ex_path in scope.examples:
        ex_pkg = next((p for p in packages if p.path == ex_path), None)
        affected_units.append(
            (
                f"examples@{ex_path}",
                ex_pkg is not None and is_platform_neutral(ex_pkg),
                True,
            )
        )
    for raw_path in changed:
        norm_path = raw_path.strip().replace("\\", "/").lstrip("/")
        if norm_path in (
            "setup.sh",
            ".gitlab-ci.yml",
            ".github/workflows/ci.yml",
            ".gitea/workflows/ci.yml",
        ):
            affected_units.append((norm_path, False, True))
        elif norm_path == "workshop.toml" or norm_path.startswith(
            (".github/workflows/", ".gitea/workflows/")
        ):
            affected_units.append((norm_path, True, True))

    gated_steps = _active_gated_steps(root)
    steps_by_name = {record.name: record for record in gated_steps}
    plain_changes = Changes(root, changed, "")
    widen_changes: Changes | None = None

    if scope.widen_extensions or scope.widen_tools:
        ws_unit = workspace_suite(root)
        all_units = (*packages, ws_unit) if ws_unit is not None else packages
        for record in gated_steps:
            if not step_widened_by_scope(root, record, scope):
                continue
            if not record.variants:
                affected_units.append((record.name, True, False))
                continue
            if record.extensions:
                req_exts = set(record.extensions)
                matched_pkgs = [
                    u for u in all_units if req_exts & set(extension_set(u))
                ]
                if not matched_pkgs:
                    continue
                all_neutral = all(is_platform_neutral(u) for u in matched_pkgs)
                affected_units.append((record.name, all_neutral, True))
            else:
                affected_units.append((record.name, False, True))

    for record in gated_steps:
        if record.scope != WORKSPACE or record.extensions:
            continue
        if step_widened_by_scope(root, record, scope):
            continue
        if record.inputs is None or record.inputs.always:
            affected_units.append(
                (
                    record.name,
                    not record.variants,
                    bool(record.variants),
                )
            )
            continue
        provider = (
            extension_provider(record.extension, packages)
            if record.extension != BASE_EXTENSION
            else ""
        )
        if _provider_closure_touched(packages, provider, changed):
            affected_units.append(
                (
                    record.name,
                    not record.variants,
                    bool(record.variants),
                )
            )
            continue
        if record.inputs.widen is not None:
            if widen_changes is None:
                widen_changes = Changes(root, changed, resolve_before())
            step_changes = widen_changes
        else:
            step_changes = plain_changes
        try:
            sel = select(
                record.inputs, step_changes, provider=provider, packages=packages
            )
        except Exception:
            return _ChangeClassification(
                "full",
                skip_check=False,
                skip_docs=skip_docs,
                single_runner=False,
                reason=f"{record.name} input selection failed",
            )
        if sel.runs:
            affected_units.append(
                (
                    record.name,
                    not record.variants,
                    bool(record.variants),
                )
            )

    if (
        not affected_units or all(neutral for _, neutral, _ in affected_units)
    ) and can_query_store:
        try:
            before_ref = resolve_before()
        except git.GitError:
            before_ref = ""
        item_hits, item_why = affected_recorded_items(
            root,
            changed,
            before=before_ref,
            store=store,
            legs=legs,
            fetch_on_miss=fetch_reads,
        )
        if item_why:
            return _ChangeClassification(
                "full",
                skip_check=False,
                skip_docs=skip_docs,
                single_runner=False,
                reason=f"recorded item read-sets unavailable ({item_why})",
            )
        for step_name, items in item_hits.items():
            step_record = steps_by_name.get(step_name)
            step_neutral = (
                not step_record.variants if step_record is not None else False
            )
            for item in items:
                owner = _item_owner_package(root, packages, item)
                neutral = step_neutral or (
                    owner is not None and is_platform_neutral(owner)
                )
                affected_units.append(
                    (f"{step_name}@{item}", neutral, not step_neutral)
                )

    if not affected_units:
        return _ChangeClassification(
            "no-check",
            skip_check=True,
            skip_docs=skip_docs,
            single_runner=False,
            reason=f"0 affected gated units ({len(changed)} path(s) changed)",
            skip_test=True,
        )
    skip_test = not any(needs_test for _, _, needs_test in affected_units)
    if all(neutral for _, neutral, _ in affected_units):
        labels = ", ".join(dict.fromkeys(label for label, _, _ in affected_units))
        return _ChangeClassification(
            "platform-neutral",
            skip_check=False,
            skip_docs=skip_docs,
            single_runner=True,
            reason=f"platform-neutral unit(s) only: {labels}",
            skip_test=skip_test,
        )
    return _ChangeClassification(
        "full",
        skip_check=False,
        skip_docs=skip_docs,
        single_runner=False,
        skip_test=skip_test,
    )


def _configured_runner_plan(
    root: Path, run: RunContext | None = None
) -> tuple[
    list[str],
    list[str],
    dict[str, int],
    dict[str, tuple[str, ...]],
    bool,
    dict[str, Any],
]:
    """Configured default runners, optional runners, shard counts, and label mapping."""
    del run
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
    return all_runners, opt_runners, all_shards, labels, include_runs_on, ci


def _linked_steps(names: Sequence[str]) -> list[tuple[str, ...]]:
    """*names* grouped so steps that share an earlier step stay on one leg."""
    from livery.workshop._steps import with_earlier

    groups: list[tuple[set[str], list[str]]] = []
    for name in names:
        reach = {record.name for record in with_earlier((name,))}
        joined = [name]
        apart: list[tuple[set[str], list[str]]] = []
        for other_reach, members in groups:
            if other_reach & reach:
                reach |= other_reach
                joined = [*members, *joined]
            else:
                apart.append((other_reach, members))
        groups = [*apart, (reach, joined)]
    order = {name: at for at, name in enumerate(names)}
    return sorted(
        (tuple(sorted(members, key=order.__getitem__)) for _reach, members in groups),
        key=lambda members: order[members[0]],
    )


def _base_shards(
    root: Path,
    steps: Sequence[str],
    running: frozenset[str],
    *,
    docs: bool,
    store: StateStore | None = None,
) -> tuple[BaseShard, ...]:
    """Split *steps* and the docs build across legs on the primary runner.

    The seconds come from the newest rows of the ``base`` series
    ([livery.workshop._shard.read_durations][]). Steps that share an
    earlier step stay together, so that one runs once. A leg is added only
    while it shortens the longest one by at least `MIN_SHARD_SECONDS`,
    which is about what a leg spends before its first step; without a
    measurement everything stays on one leg. A step outside *running* has
    nothing left to prove: it is kept, so the leg still records it, and it
    weighs nothing and brings no tool.
    """
    from livery.workshop._ci_generate import base_tool_subset

    kept = tuple(steps) if running else ()
    if not kept and not docs:
        return ()
    try:
        before = checkout_time(root)
        seconds, _head, _rows, _why = read_durations(
            root, BASE_LEG, before=before, scope="full", store=store
        )
    except git.GitError:
        seconds = {}
    measured = sorted(seconds[name] for name in (*kept, DOCS_ITEM) if name in seconds)
    fill = measured[len(measured) // 2] if measured else 0.0
    groups = {group[0]: group for group in _linked_steps(kept)}
    weights = {
        first: sum(seconds.get(name, fill) for name in group if name in running)
        / _BASE_OVERLAP
        for first, group in groups.items()
    }
    if docs:
        weights[DOCS_ITEM] = seconds.get(DOCS_ITEM, fill)

    def longest(shares: tuple[tuple[str, ...], ...]) -> float:
        return max(sum(weights[name] for name in share) for share in shares)

    shares = partition(weights, weights, 1)
    if measured:
        for count in range(2, min(_MAX_BASE_SHARDS, len(weights)) + 1):
            wider = partition(weights, weights, count)
            if longest(shares) - longest(wider) < MIN_SHARD_SECONDS:
                break
            shares = wider
    order = {name: at for at, name in enumerate(kept)}
    found: list[BaseShard] = []
    for share in shares:
        mine = sorted(
            (name for first in share for name in groups.get(first, ())),
            key=order.__getitem__,
        )
        builds_docs = DOCS_ITEM in share
        _mode, tools, _digest = base_tool_subset(
            root, steps=tuple(n for n in mine if n in running), docs=builds_docs
        )
        found.append(BaseShard(tuple(mine), builds_docs, tools))
    return tuple(found)


def _package_runners_for_policy(
    pkg: Package,
    ci: Mapping[str, Any],
    *,
    primary_runner: str,
    platform_neutral_mode: PlatformNeutralMode,
) -> tuple[str, ...]:
    """Runners required by *pkg* under *platform_neutral_mode*."""
    if is_platform_neutral(pkg):
        if platform_neutral_mode == "primary" and primary_runner:
            return (primary_runner,)
        return package_all_runners(pkg, ci)
    return package_all_runners(pkg, ci)


def _prefetch_prefixes(
    runners: list[str],
    versions: list[str],
    run: RunContext | None,
    *,
    extra_bases: Sequence[str] = (),
    extra_part_namespaces: Sequence[str] = (),
) -> tuple[str, ...]:
    """Store ref prefixes `plan_run` reads, fetched once in a single snapshot."""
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


def _balance_readings(
    root: Path,
    *,
    store: StateStore | None = None,
    platforms: Sequence[tuple[str, str]] | None = None,
) -> dict[tuple[str, str], Reading]:
    """Latest per-(os, version) balance readings; empty when store cannot be read."""
    target_store = state_store(root) if store is None else store
    listing = SERIES.rows(target_store, only=lambda _name: False)
    if listing.failed or not listing.unread:
        return {}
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
    """Scale per-leg shards proportionally so total matrix jobs stay within *limit*."""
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
    target_platform = leg_platform(root, os_label, version)
    local_os_family = current_platform().os_family
    same_os = target_platform.os_family == local_os_family
    suite_by_path = {suite.path: suite for suite in suites}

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
                run=leg_run,
                store=store,
                extra_bases=extra_bases,
                leg=leg,
                items_by_step=items_by_step,
                installed_dists=installed_dists,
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
                sel_items = list(sel.selected)
                if changed_paths and sel_items:
                    cold_by_suite: dict[str, list[str]] = {}
                    for item in sel_items:
                        if sel.reasons.get(item) == "no row":
                            owner = ""
                            for s in suites:
                                if item.startswith(s.path + "/") and len(s.path) > len(
                                    owner
                                ):
                                    owner = s.path
                            if owner and owner != "tests":
                                cold_by_suite.setdefault(owner, []).append(item)
                    if cold_by_suite:
                        from livery.workshop._graph import cold_narrow_package_tests

                        member_pkgs = tuple(s for s in suites if s.path != "tests")
                        direct_changed: set[str] = set()
                        for cp in changed_paths:
                            for s in member_pkgs:
                                if cp.startswith(s.path + "/"):
                                    direct_changed.add(s.path)
                                    break
                        source_deps: dict[str, set[str]] = {
                            s.path: set() for s in member_pkgs
                        }
                        for s in member_pkgs:
                            for e in s.depends:
                                if e.kind != "test" and not e.kind.startswith("extra:"):
                                    source_deps.setdefault(e.path, set()).add(s.path)
                        source_tainted = set(direct_changed)
                        frontier = list(direct_changed)
                        while frontier:
                            for consumer in source_deps.get(frontier.pop(), ()):
                                if consumer not in source_tainted:
                                    source_tainted.add(consumer)
                                    frontier.append(consumer)
                        if source_tainted:
                            drop_cold: set[str] = set()
                            for owner, cold_items in cold_by_suite.items():
                                if owner in direct_changed or owner in source_tainted:
                                    continue
                                owner_pkg = suite_by_path.get(owner)
                                if owner_pkg is None:
                                    continue
                                direct_tainted = {
                                    e.path
                                    for e in owner_pkg.depends
                                    if (e.kind == "test" or e.kind.startswith("extra:"))
                                    and e.path in source_tainted
                                }
                                if not direct_tainted:
                                    continue
                                narrowed = cold_narrow_package_tests(
                                    root, owner_pkg, member_pkgs, direct_tainted
                                )
                                if narrowed is not None:
                                    kept_set = set(narrowed)
                                    for item in cold_items:
                                        if item not in kept_set:
                                            drop_cold.add(item)
                            if drop_cold:
                                sel_items = [i for i in sel_items if i not in drop_cold]
                selected.update(sel_items)
                for item in sel.skipped:
                    if item in sel.fingerprints:
                        skipped_fps[item] = sel.fingerprints[item]
    return tuple(sorted(selected)), "", pinned_scope, pinned_pkgs, skipped_fps


def _encode_pinned_scope(scope_name: str, packages: Sequence[str]) -> str:
    """Encode a pinned leg scope into a compact matrix string."""
    if scope_name == "affected" and packages:
        return "affected:" + ",".join(sorted(dict.fromkeys(packages)))
    return scope_name or "full"


def _write_plan_output(output: Path | None, plan: RunPlan) -> None:
    """Append the ``matrix``, and whether it holds any ``legs``, to *output*."""
    if output is None:
        return
    encoded = json.dumps(plan.matrix, separators=(",", ":"))
    with output.open("a", encoding="utf-8") as handle:
        handle.write(f"matrix={encoded}\n")
        handle.write(f"legs={'true' if plan.jobs else 'false'}\n")


def _matrix_entry(
    runner: str,
    version: str,
    *,
    runner_labels: Mapping[str, tuple[str, ...]],
    label: str = "",
    call: str = "",
    shard: str = "",
    docs: bool = False,
    scope: str = "",
    degraded: str = "",
    sync_tools: Sequence[str] = (),
    skip_native_sync: bool = True,
) -> dict[str, Any]:
    """One leg of the matrix: where it runs, what it installs, what it calls.

    *label* is the job's name on the forge, and ``id`` is the same name as
    a slug, which ends the name of the artifact the leg uploads. *call*
    holds the words ``fm ci.run`` takes for the leg. An entry without a
    label is the placeholder a run without legs carries, since a forge
    refuses an empty matrix even on a job it skips.
    """
    from livery.workshop._ci_generate import _PYTHON_AXIS

    labels = resolve_runner_labels(runner, runner_labels)
    return {
        "label": label,
        "id": git.slug(label) if label else "",
        "os": runner,
        "runs_on": labels[0] if len(labels) == 1 else list(labels),
        _PYTHON_AXIS: version,
        "shard": shard,
        "call": call,
        "builds_docs": "1" if docs else "",
        "scope": scope,
        "degraded": degraded,
        "sync_tools": ",".join(sync_tools),
        "skip_native_sync": "1" if skip_native_sync else "",
    }


def _emit_gitlab_child_pipeline(
    root: Path,
    dest: Path,
    *,
    matrix: Mapping[str, Any],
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
        docs_steps,
    )

    prog = footman.prog()
    everything = emitted_triggers(root)
    facts = _facts(root, everything)
    timeout = facts.get("timeout_minutes")
    jobs: list[JobSpec] = []
    upstream: list[str] = []

    for entry in matrix.get("include", ()):
        label = str(entry.get("label", "") or "")
        if not label:
            continue
        runner = str(entry["os"])
        version = str(entry[_PYTHON_AXIS])
        sync_tools = str(entry["sync_tools"])
        builds_docs = bool(entry["builds_docs"])
        steps: list[Any] = [
            _checkout_step(facts, fetch="full+tags" if builds_docs else "full"),
            *_workshop_config_steps(facts, "gitlab-ci"),
            *_standard_cache_steps(
                "gitlab-ci", tool_mode="subset" if sync_tools else "none"
            ),
            *_extension_caches(root, "gitlab-ci", tools=sync_tools.split(",")),
            _setup_step(
                facts,
                python_expr=version,
                dynamic_sync_tools=sync_tools,
                skip_native_sync=bool(entry["skip_native_sync"]),
            ),
            StepSpec(
                name=LEG_STEP,
                run=f"{prog} ci.run --trigger=pull-request {entry['call']}",
                env=(
                    ("WORKSHOP_PINNED_SCOPE", str(entry["scope"])),
                    ("WORKSHOP_PINNED_DEGRADED", str(entry["degraded"])),
                ),
                shell="bash",
            ),
        ]
        if builds_docs:
            steps.extend(docs_steps(facts, prog, everything, host_kind="gitlab-ci"))
        steps.append(
            ArtifactUploadSpec(
                name=f"run-legs-{entry['id']}",
                paths=(".workshop/run-legs",),
                retention_days=1,
                always=True,
                if_no_files_found="ignore",
            )
        )
        jobs.append(
            JobSpec(
                name=label,
                image=f"{_PYTHON_AXIS}:{version}",
                tags=_gitlab_tags_for(runner, runner_labels),
                access="minimal",
                timeout_minutes=timeout,
                steps=tuple(steps),
                stage="check",
            )
        )
        upstream.append(label)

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
) -> tuple[_ChangeClassification | None, tuple[str, ...]]:
    """Classify a pull request's changed files into its narrowing tier, or ``None``."""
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
            if affected_legs(root):
                print(f"  plan: no diff against origin/{base} ({error}); full matrix")
            return None, ()
    if not affected_legs(root):
        return None, paths
    narrowing = _classify_changes(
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
) -> tuple[_ChangeClassification | None, tuple[str, ...]]:
    """Classify a queue batch branch's diff against ``prov.base_sha``."""
    from livery.workshop._quality import affected_legs

    if run is None or prov is None or not prov.base_sha:
        return None, ()
    raw_paths = _queue_changed_paths(root, prov.base_sha)
    if raw_paths is None:
        return None, ()
    paths = tuple(p for p in raw_paths if not p.startswith(".workshop/"))
    if not affected_legs(root):
        return None, paths
    narrowing = _classify_changes(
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


def _verified_plan(
    root: Path,
    run: RunContext,
    *,
    reason: str,
    skip_docs: bool,
    found: ProvedTree | None = None,
    superseded: bool = False,
    store: StateStore | None = None,
) -> RunPlan:
    """The plan of a run whose tree *found* already proved: the docs leg, or none."""
    runners, _optional, _shards, labels, _remapped, _ci = _configured_runner_plan(
        root, run
    )
    docs = _has_contributed_docs(root) and not skip_docs
    base = _base_shards(root, (), frozenset(), docs=docs, store=store)
    return RunPlan(
        tree=head_tree_id(root),
        run_id=run.run_id,
        scope="nothing",
        tier="verified",
        reason=reason,
        skip_check=True,
        skip_docs=skip_docs,
        base=base,
        matrix=_build_matrix(
            base, {}, runners=runners, versions=gate_pythons(root), labels=labels
        ),
        verified_tree=found.tree if found is not None else "",
        verified_branch=found.branch if found is not None else "",
        verified_run=found.run if found is not None else "",
        verified_kind=found.kind if found is not None else "",
        verified_superseded=superseded,
    )


def _record_plan(root: Path, plan: RunPlan) -> None:
    """Leave *plan* and its summary under ``.workshop/plan-meta``."""
    narrowed = not plan.verified_tree and (
        plan.tier in ("no-check", "platform-neutral")
        or plan.skip_check
        or plan.skip_docs
        or not plan.tests
    )
    write_plan_meta(
        root,
        plan.run_id,
        dict(plan.shards),
        verified_tree=plan.verified_tree,
        verified_branch=plan.verified_branch,
        verified_run=plan.verified_run,
        verified_kind=plan.verified_kind,
        verified_superseded=plan.verified_superseded,
        scopes={
            leg: {"scope": lp.scope, "packages": list(lp.packages)}
            for leg, lp in plan.legs.items()
            if lp.shards > 1
        }
        or None,
        narrowed_tier=plan.tier if narrowed else "",
        narrowed_tree=plan.tree if narrowed else "",
        skip_check=plan.skip_check,
        skip_docs=plan.skip_docs,
        jobs=plan.jobs,
        degraded_runners=plan.degraded_runners or None,
        degraded_tree=plan.tree if plan.degraded_runners else "",
    )
    write_run_plan(root, plan)


def _try_verified_queue_early_out(
    root: Path,
    *,
    active_run: RunContext | None,
    expected_legs: tuple[str, ...],
    store: StateStore | None,
    record: bool,
) -> RunPlan | None:
    """The plan of a queue batch push whose HEAD tree is already proved, or None."""
    if active_run is None or active_run.event != "push" or active_run.is_fork_pr:
        return None
    run_branch = active_run.head_ref or active_run.ref.removeprefix("refs/heads/")
    if not is_queue_branch(run_branch) or not expected_legs:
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
    print(
        f"  plan: queue tree {tree_id[:12]} already proved green on run"
        f" {found_tree.run} ({found_tree.branch}) across all"
        f" {len(expected_legs)} leg(s); skipping every leg"
    )
    return _verified_plan(
        root,
        active_run,
        reason=f"queue tree {tree_id[:12]} already proved green",
        skip_docs=True,
        found=found_tree,
        store=store,
    )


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
    if proved_tree.branch == PROVED_MAIN:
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
    read_only: bool = False,
) -> tuple[bool, ProvedTree | None, bool]:
    """Promote HEAD's proved + coverage records under ``main-check = "never"``.

    Returns:
        Whether the records were promoted, the record that proves HEAD's tree
        when one does, and whether a later merge already superseded that tree.
    """
    expected_legs = main_expected_legs(root)
    tree_id = head_tree_id(root)
    if not tree_id or not expected_legs:
        print("  fold: main-check=never; no tree or legs to promote")
        return False, None, False
    target_store = state_store(root) if store is None else store
    with git.remote_snapshot(target_store, fetch=("proved/trees",)):
        proved_tree, why = read_proved_tree(root, tree_id, store=store)
        if why or proved_tree is None:
            detail = why or "no proved/trees record"
            print(
                f"  fold: main-check=never; tree {tree_id[:12]} not promoted ({detail})"
            )
            return False, None, False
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
            return False, None, False
        if proved_tree.kind == PROVED_TREE_BATCH_MEMBER:
            superseded = is_superseded_on_main(root, run.head_sha)
            suffix = "; superseded on origin/main" if superseded else ""
            print(
                f"  fold: main-check=never; tree {tree_id[:12]} is a"
                f" batch-member of {proved_tree.batch_tree[:12]}; skipping"
                f" premature promotion to main{suffix}"
            )
            return False, proved_tree, superseded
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
            return False, None, False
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
    return True, proved_tree, False


def promote_main_from_proved_tree(
    root: Path,
    *,
    run: RunContext,
    store: StateStore | None = None,
    record: bool = True,
) -> bool:
    """Directly promote HEAD's proved + coverage records to ``main`` in ``gate``."""
    promoted, found, superseded = _promote_main_never(root, run=run, store=store)
    if record and run.run_id and found is not None:
        write_plan_meta(
            root,
            run.run_id,
            {},
            verified_tree=found.tree,
            verified_branch=found.branch,
            verified_run=found.run,
            verified_kind=found.kind,
            verified_superseded=superseded,
            skip_docs=superseded,
        )
    return promoted


def _try_verified_main_early_out(
    root: Path,
    *,
    active_run: RunContext | None,
    expected_legs: tuple[str, ...],
    store: StateStore | None,
    read_only: bool = False,
) -> RunPlan | None:
    """The plan of a ``main`` push the ``[ci] main-check`` policy or a proof decides.

    None when the run is no such push, or when its tree still has to be
    checked.
    """
    if (
        active_run is None
        or not is_main_push(active_run)
        or not active_run.run_id
        or not expected_legs
    ):
        return None
    policy = main_check_policy(root)

    if policy == "never":
        _promoted, found, superseded = _promote_main_never(
            root, run=active_run, store=store, read_only=read_only
        )
        return _verified_plan(
            root,
            active_run,
            reason="main-check = never",
            skip_docs=superseded,
            found=found,
            superseded=superseded,
            store=store,
        )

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
            extra = " and docs (superseded on origin/main)" if superseded else ""
            print(
                f"  plan: tree {tree_id[:12]} is a batch-member of"
                f" {proved_tree.batch_tree[:12]} (run {proved_tree.run});"
                f" skipping the checks{extra} without premature promotion"
            )
            return _verified_plan(
                root,
                active_run,
                reason=f"batch-member of {proved_tree.batch_tree[:12]}",
                skip_docs=superseded,
                found=proved_tree,
                superseded=superseded,
                store=store,
            )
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
    print(
        f"  plan: tree {tree_id[:12]} already proved green on run {proved_tree.run}"
        f" ({proved_tree.branch}) across all {len(expected_legs)} leg(s);"
        " skipping the checks"
    )
    return _verified_plan(
        root,
        active_run,
        reason=f"tree {tree_id[:12]} already proved green",
        skip_docs=False,
        found=proved_tree,
        store=store,
    )


def _pr_affected_package_paths(
    root: Path,
    packages: tuple[Package, ...],
    run: RunContext | None,
    *,
    changed: tuple[str, ...] | None = None,
) -> frozenset[str] | None:
    """Package paths affected by a PR diff against ``base_ref``, or ``None`` if full.

    *changed* is that diff when the caller already has it; it is made here
    when absent.
    """
    from livery.workshop._graph import affected_from_paths

    if run is None or run.event != "pull_request" or not run.base_ref:
        return None
    base = run.base_ref
    if changed is not None:
        paths = changed
    else:
        try:
            paths = tuple(
                p
                for p in git.changed_paths(root, base)
                if not p.startswith(".workshop/")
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
    held_files: Callable[[], HeldFiles] = lambda: None,
) -> tuple[bool, str]:
    """Decide whether optional runner leg ``test-<runner>-<version>`` needs to run.

    *held_files* answers the workspace's files by unit
    (`livery.workshop._steps.catalogue`); the decision lists the files
    itself when it answers None.
    """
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
    target_platform = leg_platform(root, runner, version)
    ctx = PhaseContext(
        root=root,
        packages=all_packages,
        subset=leg_packages,
        test_only_packages=test_only_paths,
        trigger=trigger,
        shard=ONE,
        catalogue=held_files(),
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
                run=leg_run,
                store=store,
                extra_bases=extra_bases,
                leg=leg,
                items_by_step=items_by_step,
                installed_dists=installed_dists,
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


def _step_diff_moved_globally(
    fp_cache: Any,
    record: Any,
    target: str,
    diff_scope: Any,
    changed_set: frozenset[str],
    before_ref: str,
) -> bool:
    """Whether *record* itself moved in the diff outside package graph reach."""
    from livery.workshop._graph import step_widened_by_scope
    from livery.workshop_sdk import parse_toml_text, read_toml_file

    if diff_scope is not None and step_widened_by_scope(
        fp_cache.root, record, diff_scope
    ):
        return True
    if not changed_set:
        return False
    package = fp_cache.package_for(target)
    gov_exts: list[str] = []
    if record.extension:
        gov_exts.append(record.extension)
    if record.extensions:
        active_set = fp_cache.target_extension_set(package, target)
        for ext in sorted(record.extensions):
            if active_set and ext not in active_set:
                continue
            if ext not in gov_exts:
                gov_exts.append(ext)
    _dig, reached_files = fp_cache.step_provider_reach(record, gov_exts)
    if reached_files & changed_set:
        return True
    if "workshop.toml" in changed_set and before_ref:
        try:
            old_raw = git.file_at(fp_cache.root, before_ref, "workshop.toml")
            old_doc = parse_toml_text(old_raw) if old_raw.strip() else {}
            old_tc = old_doc.get("toolchain") or {}
            wt_path = fp_cache.root / "workshop.toml"
            new_tc = (
                (read_toml_file(wt_path, "toolchain") or {})
                if wt_path.is_file()
                else {}
            )
            new_ph = (
                read_toml_file(wt_path, f"phases.{record.phase}")
                if wt_path.is_file()
                else None
            )
        except Exception:
            return True
        tc_exts: set[str] = set()
        for ext in gov_exts:
            tc_exts.update(fp_cache.extension_closure(ext))
        if any(old_tc.get(ext) != new_tc.get(ext) for ext in tc_exts):
            return True
        old_ph = (old_doc.get("phases") or {}).get(record.phase)
        if old_ph != new_ph:
            return True
    return False


def _evaluate_leg_plan(
    root: Path,
    *,
    leg: str,
    runner: str,
    version: str,
    max_shards: int,
    packages: tuple[Package, ...],
    ws_suite: Package | None,
    suites: tuple[Package, ...],
    items_by_step: Mapping[str, Mapping[str, tuple[str, ...]]],
    ci: Mapping[str, Any],
    primary_runner: str,
    policy: RunPolicy,
    escaped: frozenset[str],
    installed_dists: Mapping[str, str] | None,
    active_run: RunContext | None,
    trigger: str,
    store: StateStore | None,
    measured: Mapping[tuple[str, str], Reading],
    before_time: Any,
    pr_affected_paths: frozenset[str] | None,
    changed_paths: tuple[str, ...] = (),
    load_durations: bool = False,
    tool_affected_paths: frozenset[str] | None = None,
    diff_scope: Any = None,
    has_target_lock_dists: bool = False,
    catalogue: Mapping[str, tuple[tuple[str, str], ...]] | None = None,
    file_cache: dict[str, str] | None = None,
    dir_cache: dict[str, str] | None = None,
) -> tuple[LegPlan | None, str, int, int, int, tuple[str, ...]]:
    """Compute an authoritative `LegPlan` uniting static, proved, and read-sets.

    *catalogue* is the workspace's files by unit
    (`livery.workshop._steps.catalogue`), for a caller that plans several
    legs of one tree; the leg lists the files itself when it is None.
    *file_cache* and *dir_cache* hold the digests of that tree's files and
    directories for the same caller.
    """
    from livery.workshop._ci_generate import leg_tool_subset
    from livery.workshop._phases import PhaseContext
    from livery.workshop._quality import _candidate_units

    leg_packages = tuple(
        pkg
        for pkg in packages
        if runner
        in _package_runners_for_policy(
            pkg,
            ci,
            primary_runner=primary_runner,
            platform_neutral_mode=policy.platform_neutral_mode,
        )
    )
    leg_ws = (
        ws_suite
        if ws_suite is not None and runner in package_all_runners(ws_suite, ci)
        else None
    )
    leg_pkg_paths = {pkg.path for pkg in leg_packages}
    if leg_ws is not None:
        leg_pkg_paths.add(leg_ws.path)
    if not leg_pkg_paths:
        return None, f"no package targets {runner}", 0, 0, 0, ()

    leg_run = (
        dataclasses.replace(active_run, leg=leg) if active_run is not None else None
    )
    target_platform = leg_platform(root, runner, version)
    has_proved_rows = False
    skipped_units: set[str] = set()
    proving_branch = ""
    candidates: list[tuple[Any, str]] = []
    woke_by_readset: set[str] = set()
    missing_part_pkgs: set[str] = set()
    readset_store_error = False

    if policy.use_proved:
        leg_all_suites = (*leg_packages, leg_ws) if leg_ws is not None else leg_packages
        ctx = PhaseContext(
            root=root,
            packages=packages,
            subset=leg_all_suites,
            trigger=trigger,
            shard=ONE,
            catalogue=catalogue,
        )
        candidates = [
            (rec, tgt)
            for rec, tgt in _candidate_units(ctx, leg=leg)
            if tgt in leg_pkg_paths
        ]
        if candidates:
            primary, branch_rows, _why = lookup_proved_rows_for_decision(
                root,
                run=leg_run,
                platform=target_platform,
                store=store,
                extra_bases=policy.extra_bases,
            )
            if primary or branch_rows:
                has_proved_rows = True
                decision = decide_units(
                    ctx,
                    candidate_units=candidates,
                    primary_rows=primary,
                    branch_rows=branch_rows,
                    platform=target_platform,
                    exact_image=False,
                    run=leg_run,
                    store=store,
                    extra_bases=policy.extra_bases,
                    leg=leg,
                    items_by_step=items_by_step,
                    installed_dists=installed_dists,
                )
                skipped_units.update(decision.proved)
                missing_part_pkgs.update(
                    tgt
                    for _rec, tgt, why_r in decision.running
                    if why_r.startswith("missing required part:")
                )
                if decision.copied:
                    proving_branch = next(
                        (
                            obs.branch
                            for obs in decision.copied
                            if obs.branch and obs.branch != PROVED_MAIN
                        ),
                        "",
                    )
        if changed_paths:
            bases = tuple(
                dict.fromkeys(
                    (
                        PROVED_MAIN,
                        leg_base(leg_run) if leg_run is not None else PROVED_MAIN,
                        *policy.extra_bases,
                    )
                )
            )
            before_ref = policy.before_ref
            if not before_ref and active_run is not None and active_run.base_ref:
                try:
                    before_ref = git.merge_base(root, active_run.base_ref)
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
                readset_store_error = True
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
                            uid = unit_id(step_name, owner)
                            skipped_units.discard(uid)
                            woke_by_readset.add(owner)

    # Monotonic union of:
    #   (a) unproved units from decide_units + read-set wakes
    #   (b) static diff reach (when use_diff_narrowing and diff available)
    leg_suites, leg_items_by_step, leg_all_items = _leg_items_for_runner(
        runner, suites, items_by_step, ci
    )
    leg_suites = tuple(s for s in leg_suites if s.path in leg_pkg_paths)
    leg_items_by_step = {
        step: {sp: items for sp, items in by_s.items() if sp in leg_pkg_paths}
        for step, by_s in leg_items_by_step.items()
    }
    leg_items_by_step = {k: v for k, v in leg_items_by_step.items() if v}
    leg_all_items = tuple(
        sorted(
            {
                item
                for by_s in leg_items_by_step.values()
                for items in by_s.values()
                for item in items
            }
        )
    )

    all_test_pkgs = {tgt for rec, tgt in candidates if rec.phase == "test"}
    if not all_test_pkgs:
        all_test_pkgs = set(leg_pkg_paths)

    # Intersect candidate units on diff-scoped PR and livery-queue/* batch runs
    # with static graph reach + read-set wakes + widened/provider-moved steps so
    # unrelated packages lacking a prior proved row never schedule on the leg.
    if pr_affected_paths is not None and not readset_store_error and candidates:
        from livery.workshop._proved import FingerprintContext

        fp_cache = FingerprintContext.for_root(root, packages)
        changed_set = frozenset(changed_paths)
        eff_before = policy.before_ref
        if not eff_before and active_run is not None and active_run.base_ref:
            try:
                eff_before = git.merge_base(root, active_run.base_ref)
            except git.GitError:
                eff_before = ""
        iface_paths = (
            frozenset(
                {p.path for p in diff_scope.interface_packages}
                | set(diff_scope.examples)
            )
            if diff_scope is not None and diff_scope.interface_packages is not None
            else pr_affected_paths
        )
        for rec, tgt in candidates:
            uid = unit_id(rec.name, tgt)
            if uid in skipped_units:
                continue
            target_reach = (
                iface_paths
                if getattr(rec, "dependency_surface", "") == "interface"
                else pr_affected_paths
            )
            if (
                tgt in target_reach
                or tgt in woke_by_readset
                or tgt in missing_part_pkgs
                or _step_diff_moved_globally(
                    fp_cache, rec, tgt, diff_scope, changed_set, eff_before
                )
            ):
                continue
            skipped_units.add(uid)

    if has_proved_rows and not readset_store_error:
        selectable_paths = {pkg.path for pkg in packages if pkg.test_selection == "on"}
        running_test_pkgs = {
            tgt
            for rec, tgt in candidates
            if rec.phase == "test" and unit_id(rec.name, tgt) not in skipped_units
        }
        if pr_affected_paths is None:
            running_test_pkgs.update(woke_by_readset & leg_pkg_paths)
        unproved_whole = running_test_pkgs - selectable_paths
        if unproved_whole:
            skipped_units.difference_update(
                unit_id(rec.name, tgt)
                for rec, tgt in candidates
                if rec.phase == "test" and tgt in unproved_whole
            )
        if not running_test_pkgs and not any(
            unit_id(rec.name, tgt) not in skipped_units for rec, tgt in candidates
        ):
            return (
                None,
                f"all {len(leg_pkg_paths)} targeting package(s) proved green",
                0,
                len(leg_all_items),
                0,
                (),
            )
    elif pr_affected_paths is not None:
        running_test_pkgs = {
            tgt
            for rec, tgt in candidates
            if rec.phase == "test" and unit_id(rec.name, tgt) not in skipped_units
        }
        if not candidates:
            running_test_pkgs = (leg_pkg_paths & pr_affected_paths) | (
                woke_by_readset & leg_pkg_paths
            )
        if not running_test_pkgs and not any(
            unit_id(rec.name, tgt) not in skipped_units for rec, tgt in candidates
        ):
            return (
                None,
                f"no package targeting {runner} affected",
                0,
                len(leg_all_items),
                0,
                (),
            )
    else:
        running_test_pkgs = set(leg_pkg_paths)

    # Also ensure static-diff-affected packages on this leg aren't skipped when
    # proved rows didn't cover them or when read-set woke them.
    if pr_affected_paths is not None and not has_proved_rows:
        for rec, tgt in candidates:
            if tgt not in running_test_pkgs:
                skipped_units.add(unit_id(rec.name, tgt))

    if not running_test_pkgs and not leg_all_items:
        return None, f"no units remain on {runner}", 0, 0, 0, ()

    if all_test_pkgs and running_test_pkgs >= all_test_pkgs and not has_proved_rows:
        scope_name: Literal["full", "affected", "nothing"] = "full"
        scope_pkgs: tuple[str, ...] = ()
    elif not running_test_pkgs:
        scope_name = "nothing"
        scope_pkgs = ()
    else:
        scope_name = "affected"
        scope_pkgs = tuple(sorted(running_test_pkgs))

    # Item-level selection (populates RunPlan so pytest shards never re-fetch).
    selected_by_step: dict[str, tuple[str, ...]] = {}
    skipped_fps_by_step: dict[str, dict[str, str]] = {}
    flat_skipped_fps: dict[str, str] = {}
    selected_all: set[str] = set()
    miss_reasons: dict[str, str] = {}
    matched_proofs: dict[str, Match] = {}
    note = ""
    if leg_items_by_step:
        if not policy.use_proved:
            for step_name, by_suite in leg_items_by_step.items():
                step_sel = sorted(
                    {
                        item
                        for sp, suite_items in by_suite.items()
                        if sp in running_test_pkgs
                        for item in suite_items
                    }
                )
                if step_sel:
                    selected_by_step[step_name] = tuple(step_sel)
                    selected_all.update(step_sel)
                    miss_reasons.update(dict.fromkeys(step_sel, FULL_RUN))
            note = (
                "workflow_dispatch runs full gate"
                if active_run is not None and active_run.event == "workflow_dispatch"
                else ""
            )
        else:
            suite_by_path = {suite.path: suite for suite in leg_suites}
            local_os_family = current_platform().os_family
            same_os = target_platform.os_family == local_os_family
            file_digests = {} if file_cache is None else file_cache
            dir_digests = {} if dir_cache is None else dir_cache
            for step_name, by_suite in leg_items_by_step.items():
                step_selected: set[str] = set()
                step_fps: dict[str, str] = {}
                selectable: list[str] = []
                # A suite skipped whole runs none of its items, and the leg
                # still records each one as skipped. Coverage accepts that
                # record only with the key of the item's proved row, so the
                # plan carries those keys too.
                unit_skipped: set[str] = set()
                for suite_path, suite_items in by_suite.items():
                    if not suite_items:
                        continue
                    suite = suite_by_path.get(suite_path)
                    narrows = (
                        suite is not None
                        and suite.test_selection == "on"
                        and suite_path not in escaped
                    )
                    if (
                        unit_id(step_name, suite_path) in skipped_units
                        and suite_path not in woke_by_readset
                    ):
                        if narrows:
                            unit_skipped.update(suite_items)
                        continue
                    if narrows:
                        selectable.extend(suite_items)
                    else:
                        step_selected.update(suite_items)
                        miss_reasons.update(
                            dict.fromkeys(
                                suite_items,
                                ESCAPED if suite_path in escaped else SELECTION_OFF,
                            )
                        )
                if selectable or unit_skipped:
                    sel, why = shadow_select_items(
                        root,
                        [*selectable, *sorted(unit_skipped)],
                        step=step_name,
                        run=leg_run,
                        store=store,
                        exact_image=False,
                        platform=target_platform,
                        check_missing_dists=same_os or has_target_lock_dists,
                        extra_bases=policy.extra_bases,
                        file_cache=file_digests,
                        dir_cache=dir_digests,
                        installed_dists=installed_dists,
                    )
                    miss_reasons.update(sel.reasons)
                    matched_proofs.update(sel.matched)
                    if why:
                        step_selected.update(selectable)
                    else:
                        step_selected.update(
                            item for item in sel.selected if item not in unit_skipped
                        )
                        for item in sel.skipped:
                            if item in sel.fingerprints:
                                step_fps[item] = sel.fingerprints[item]
                                flat_skipped_fps[item] = sel.fingerprints[item]
                if step_selected:
                    ordered_step = tuple(sorted(step_selected))
                    selected_by_step[step_name] = ordered_step
                    selected_all.update(ordered_step)
                if step_fps:
                    skipped_fps_by_step[step_name] = step_fps

    selected_tuple = tuple(sorted(selected_all))
    sizing_items = selected_tuple
    sizing_suites = {
        s.path
        for s in leg_suites
        if any(item == s.path or item.startswith(f"{s.path}/") for item in sizing_items)
    }
    tool_pkgs = tuple(sorted(set(scope_pkgs) | sizing_suites))

    durations: dict[str, float] = {}
    dur_head = 0.0
    dur_rows: tuple[str, ...] = ()
    dur_loaded = False
    if load_durations and before_time is not None and leg_items_by_step:
        loaded, dur_head, dur_rows, dur_why = read_durations(
            root, leg, before=before_time
        )
        durations = dict(loaded)
        dur_loaded = not dur_why

    if max_shards > 1 and leg_items_by_step:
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
    else:
        count = max(1, max_shards)

    del tool_affected_paths
    full_leg_paths = tuple(sorted(leg_pkg_paths))
    unskipped_pkgs = {
        tgt
        for rec, tgt in candidates
        if rec.variants and unit_id(rec.name, tgt) not in skipped_units
    }
    if scope_name == "nothing":
        active_pkg_paths: tuple[str, ...] = tuple(sorted(set(tool_pkgs)))
    elif scope_name == "affected":
        active_pkg_paths = tuple(sorted(set(tool_pkgs) | unskipped_pkgs))
    elif pr_affected_paths is not None or has_proved_rows:
        active_pkg_paths = tuple(
            sorted(set(running_test_pkgs) | set(tool_pkgs) | unskipped_pkgs)
        )
    else:
        active_pkg_paths = full_leg_paths
    leg_tools, skip_native = leg_tool_subset(root, active_pkg_paths)

    plan = LegPlan(
        leg=leg,
        runner=runner,
        version=version,
        shards=count,
        scope=scope_name,
        packages=scope_pkgs,
        skip_units=tuple(sorted(skipped_units)),
        proving_branch=proving_branch,
        selected_items=selected_by_step,
        skipped_fingerprints=skipped_fps_by_step,
        durations=durations,
        duration_head=dur_head,
        duration_rows=dur_rows,
        durations_loaded=dur_loaded,
        sync_tools=tuple(leg_tools),
        skip_native_sync=skip_native,
        lookups=leg_lookups(
            at=datetime.now(UTC),
            bases=result_bases(
                root, active_run, extra_bases=policy.extra_bases, store=store
            ),
            selected=selected_all,
            skipped=flat_skipped_fps,
            reasons=miss_reasons,
            matched=matched_proofs,
        ),
    )
    return (
        plan,
        note,
        len(selected_tuple),
        len(leg_all_items),
        0,
        tool_pkgs,
    )


def _build_matrix(
    base: Sequence[BaseShard],
    legs: Mapping[str, LegPlan],
    *,
    runners: Sequence[str],
    versions: Sequence[str],
    labels: Mapping[str, tuple[str, ...]],
    degraded: str = "",
    pinned: bool = False,
) -> dict[str, Any]:
    """Every leg the run starts, as the one matrix its workflow expands.

    The legs of *base* run on the first of *runners* under the newest of
    *versions*, and carry neither in their name, since their verdict is the
    same anywhere. Each of *legs* follows, one entry per shard. With
    *pinned*, an unsharded leg carries the scope the plan chose too.
    """
    include: list[dict[str, Any]] = []
    count = len(base)
    for at, one in enumerate(base, start=1):
        shard = str(Shard(at, count)) if count > 1 else ""
        include.append(
            _matrix_entry(
                runners[0],
                versions[-1],
                runner_labels=labels,
                label=f"{BASE_LEG} ({shard})" if shard else BASE_LEG,
                call=f"--job={BASE_LEG}" + (f" --shard={shard}" if shard else ""),
                shard=shard,
                docs=one.docs,
                degraded=degraded,
                sync_tools=one.sync_tools,
            )
        )
    for runner in runners:
        for version in versions:
            plan = legs.get(f"test-{runner}-{version}")
            if plan is None:
                continue
            if any(ch.isspace() for ch in runner):
                fail(
                    f"[ci] runner {runner!r} has a space in its name; name it"
                    " without one and map it to its label in [ci.platform-runners]"
                )
            count = max(1, plan.shards)
            scope = (
                ""
                if plan.scope == "full" and not pinned and count <= 1
                else _encode_pinned_scope(plan.scope, plan.packages)
            )
            for at in range(1, count + 1):
                shard = str(Shard(at, count)) if count > 1 else ""
                include.append(
                    _matrix_entry(
                        runner,
                        version,
                        runner_labels=labels,
                        label=(
                            f"test ({runner}, {version}, {shard})"
                            if shard
                            else f"test ({runner}, {version})"
                        ),
                        call=f"--job=test --os={runner} --python={version}"
                        + (f" --shard={shard}" if shard else ""),
                        shard=shard,
                        scope=scope,
                        degraded=degraded,
                        sync_tools=plan.sync_tools,
                        skip_native_sync=plan.skip_native_sync,
                    )
                )
    if not include:
        include.append(
            _matrix_entry(
                runners[0], versions[-1], runner_labels=labels, scope="nothing"
            )
        )
    return {"include": include}


def _base_units_left(
    root: Path,
    packages: tuple[Package, ...],
    *,
    trigger: str,
    held_files: HeldFiles = None,
) -> tuple[PhaseContext, list[tuple[StepRecord, str]]]:
    """The context the base legs judge in, and every unit they could judge.

    *held_files* is the workspace's files by unit
    (`livery.workshop._steps.catalogue`); the context lists the files itself
    when it is None.
    """
    from livery.workshop._phases import PhaseContext
    from livery.workshop._quality import _candidate_units

    context = PhaseContext(
        root=root,
        packages=packages,
        trigger=trigger,
        shard=ONE,
        catalogue=held_files,
    )
    return context, _candidate_units(context, role=BASE_LEG)


def _base_plan(
    root: Path,
    candidates: Sequence[tuple[StepRecord, str]],
    proved: frozenset[str],
    *,
    docs: bool,
    store: StateStore | None,
) -> tuple[BaseShard, ...]:
    """The base legs over *candidates*, less the units *proved* already has."""
    return _base_shards(
        root,
        tuple(dict.fromkeys(record.name for record, _target in candidates)),
        frozenset(
            record.name
            for record, target in candidates
            if unit_id(record.name, target) not in proved
        ),
        docs=docs,
        store=store,
    )


def _base_words(base: Sequence[BaseShard]) -> str:
    """What the base legs run, for the plan's printed line."""
    steps = sum(len(shard.steps) for shard in base)
    docs = " and the docs build" if any(shard.docs for shard in base) else ""
    return f"{steps} step(s){docs} -> {len(base)} leg(s)"


def plan_run(
    graph: RepositoryGraph,
    tree: str,
    proved: StateStore | None,
    policy: RunPolicy,
    *,
    root: Path | None = None,
    run: RunContext | None = None,
    trigger: str = "pull-request",
) -> RunPlan:
    """Compute one authoritative `RunPlan` for any event (pre-main or post-main).

    Differentiates desk, PR, merge-queue batch, ``main`` push, and ``audit``
    exclusively through *policy*.
    """
    from livery.workshop._graph import affected_from_paths

    ws_root = root if root is not None else graph.root
    if ws_root is None:
        fail("plan_run requires a workspace root on graph.root or root=")
    runners, opt_runners, configured, runner_labels, _remapped, ci = (
        _configured_runner_plan(ws_root, run)
    )
    versions = gate_pythons(ws_root)
    primary_runner = runners[0]
    has_docs = _has_contributed_docs(ws_root)
    packages = graph.packages
    for pkg in packages:
        if pkg.runners:
            effective_package_runners(pkg, ci)
        if pkg.test_routes:
            validate_package_test_routes(pkg, ci)

    degraded_skipped: tuple[DegradedRunner, ...] = ()
    if policy.allow_degrade:
        degraded = active_degraded_runners(ws_root)
        if degraded:
            runners, default_skipped = apply_degraded_runners(runners, degraded)
            degraded_names = {entry.runner for entry in degraded}
            opt_skipped = tuple(
                entry for entry in degraded if entry.runner in set(opt_runners)
            )
            opt_runners = [r for r in opt_runners if r not in degraded_names]
            degraded_skipped = (*default_skipped, *opt_skipped)
            primary_runner = runners[0]
            for deg in degraded_skipped:
                print(
                    f"WARNING: degraded mode — skipping {deg.runner}"
                    f" until {deg.format_expiry()} ({SKIP_RUNNERS_VAR})"
                )
    elif run is not None and run.event in ("schedule", "workflow_dispatch"):
        degraded = active_degraded_runners(ws_root)
        if degraded:
            names = ", ".join(entry.runner for entry in degraded)
            print(
                f"  plan: ignoring degraded mode on {run.event} run"
                f" ({SKIP_RUNNERS_VAR}: {names})"
            )

    run_id = run.run_id if run is not None else ""
    skipped_names = tuple(entry.runner for entry in degraded_skipped)

    workspace: Path = ws_root

    @functools.cache
    def _held_files() -> HeldFiles:
        """The workspace's files by unit: a plan reads one tree, so lists it once."""
        from livery.workshop._phases import PhaseContext
        from livery.workshop._steps import catalogue

        return catalogue(PhaseContext(root=workspace, packages=packages))

    def _without_tests(
        scope: Literal["affected", "nothing"],
        tier: str,
        reason: str,
        *,
        skip_docs: bool,
        candidates: Sequence[tuple[StepRecord, str]] = (),
        skip_units: frozenset[str] = frozenset(),
        proving_branch: str = "",
    ) -> RunPlan:
        """The plan of a run that starts no leg of the steps that vary."""
        base = _base_plan(
            workspace,
            candidates,
            skip_units,
            docs=has_docs and not skip_docs,
            store=proved,
        )
        return RunPlan(
            tree=tree,
            run_id=run_id,
            scope=scope,
            tier=tier,
            reason=reason,
            skip_check=not any(shard.steps for shard in base),
            skip_docs=skip_docs,
            base=base,
            base_skip_units=tuple(sorted(skip_units)),
            base_proving_branch=proving_branch,
            matrix=_build_matrix(
                base,
                {},
                runners=runners,
                versions=versions,
                labels=runner_labels,
                degraded=",".join(skipped_names),
            ),
            shards={BASE_LEG: len(base)} if len(base) > 1 else {},
            degraded_runners=skipped_names,
        )

    # Proved main push early-out: unified plan_run returns 0 check legs when
    # the HEAD tree is already proved green and non-degraded across expected legs.
    if policy.use_proved and run is not None and is_main_push(run):
        from livery.workshop._proved import is_tree_proved

        expected_main_legs = main_expected_legs(ws_root)
        if expected_main_legs and is_tree_proved(
            ws_root,
            tree,
            expected_legs=expected_main_legs,
            store=proved,
            fetch=policy.fetch_reads,
        ):
            return _without_tests(
                "nothing",
                "verified",
                f"tree {tree[:12]} already proved on all expected legs",
                skip_docs=not has_docs,
            )

    # Classification for diff-based narrowing (only when enabled AND diff exists).
    narrowing: _ChangeClassification | None = None
    pr_changed_paths: tuple[str, ...] = (
        policy.changed_paths if policy.changed_paths is not None else ()
    )
    pr_affected_paths: frozenset[str] | None = None
    diff_scope: Any = None
    if policy.use_diff_narrowing and policy.changed_paths is not None:
        narrowing = _classify_changes(
            ws_root,
            packages,
            policy.changed_paths,
            before=policy.before_ref,
            store=proved,
            fetch_reads=policy.fetch_reads,
        )
        if narrowing.skip_check:
            return _without_tests(
                "nothing",
                "no-check",
                narrowing.reason,
                skip_docs=narrowing.skip_docs,
            )
        aff = affected_from_paths(
            ws_root,
            packages,
            policy.changed_paths,
            before=policy.before_ref,
        )
        if aff is not None:
            diff_scope = aff
            pr_affected_paths = frozenset(
                {pkg.path for pkg in aff.packages} | set(aff.examples)
            )
        if narrowing.skip_test:
            base_branch_early = ""
            skipped_early: set[str] = set()
            from livery.workshop._proved import FingerprintContext

            base_ctx_early, base_cands_early = _base_units_left(
                ws_root, packages, trigger=trigger, held_files=_held_files()
            )
            if base_cands_early:
                if policy.use_proved and run is not None:
                    plat_early = current_platform(
                        f"test-{primary_runner}-{versions[-1]}", root=ws_root
                    )
                    snap_early = (
                        git.remote_snapshot(
                            state_store(ws_root) if proved is None else proved,
                            fetch=_prefetch_prefixes(
                                [primary_runner],
                                [versions[-1]],
                                run,
                                extra_bases=policy.extra_bases,
                            ),
                        )
                        if proved is not None or policy.fetch_reads
                        else nullcontext()
                    )
                    with snap_early:
                        p_rows, b_rows, _ = lookup_proved_rows_for_decision(
                            ws_root,
                            run=run,
                            platform=plat_early,
                            step_variants={
                                rec.name: rec.variants for rec, _ in base_cands_early
                            },
                            store=proved,
                            extra_bases=policy.extra_bases,
                        )
                        if p_rows or b_rows:
                            s_dec_early = decide_units(
                                base_ctx_early,
                                candidate_units=base_cands_early,
                                primary_rows=p_rows,
                                branch_rows=b_rows,
                                platform=plat_early,
                                exact_image=False,
                            )
                            skipped_early.update(s_dec_early.proved)
                            if s_dec_early.copied:
                                base_branch_early = next(
                                    (
                                        obs.branch
                                        for obs in s_dec_early.copied
                                        if obs.branch and obs.branch != PROVED_MAIN
                                    ),
                                    "",
                                )
                if pr_affected_paths is not None and diff_scope is not None:
                    from livery.workshop._graph import root_fragment_owners
                    from livery.workshop._influence import Changes, select

                    fp_cache_early = FingerprintContext.for_root(ws_root, packages)
                    changed_set_early = frozenset(pr_changed_paths)
                    root_owners_early = root_fragment_owners(ws_root)
                    only_narrowed_roots = (
                        bool(changed_set_early)
                        and not pr_affected_paths
                        and all(
                            p == "toolroom.lock" or p in root_owners_early
                            for p in changed_set_early
                        )
                    )
                    plain_ch_early = Changes(ws_root, pr_changed_paths, "")
                    widen_ch_early = Changes(
                        ws_root, pr_changed_paths, policy.before_ref
                    )
                    for rec, tgt in base_cands_early:
                        uid = unit_id(rec.name, tgt)
                        if uid in skipped_early:
                            continue
                        if tgt != ".":
                            if tgt in pr_affected_paths or _step_diff_moved_globally(
                                fp_cache_early,
                                rec,
                                tgt,
                                diff_scope,
                                changed_set_early,
                                policy.before_ref,
                            ):
                                continue
                            skipped_early.add(uid)
                        else:
                            if _step_diff_moved_globally(
                                fp_cache_early,
                                rec,
                                tgt,
                                diff_scope,
                                changed_set_early,
                                policy.before_ref,
                            ):
                                continue
                            if rec.inputs is None or rec.inputs.always:
                                if only_narrowed_roots:
                                    skipped_early.add(uid)
                                continue
                            ch_obj = (
                                widen_ch_early
                                if rec.inputs.widen is not None
                                else plain_ch_early
                            )
                            try:
                                if select(rec.inputs, ch_obj, packages=packages).runs:
                                    continue
                            except Exception:
                                continue
                            skipped_early.add(uid)
            left = any(
                unit_id(rec.name, tgt) not in skipped_early
                for rec, tgt in base_cands_early
            )
            return _without_tests(
                "affected" if left else "nothing",
                narrowing.tier if left else "no-check",
                narrowing.reason,
                skip_docs=narrowing.skip_docs,
                candidates=base_cands_early,
                skip_units=frozenset(skipped_early),
                proving_branch=base_branch_early,
            )
    if (
        policy.use_diff_narrowing
        and pr_affected_paths is None
        and run is not None
        and run.event == "pull_request"
    ):
        pr_affected_paths = _pr_affected_package_paths(
            ws_root, packages, run, changed=policy.changed_paths
        )

    skip_docs = narrowing.skip_docs if narrowing is not None else False
    tier = narrowing.tier if narrowing is not None else "full"

    # Per-package runner scoping (Faults 1 & 2): independent of affected-legs!
    ws_suite = workspace_suite(ws_root)
    suites = (*packages, ws_suite) if ws_suite is not None else packages

    targeted_defaults: set[str] = set()
    if packages or ws_suite is not None:
        for pkg in packages:
            for r in _package_runners_for_policy(
                pkg,
                ci,
                primary_runner=primary_runner,
                platform_neutral_mode=policy.platform_neutral_mode,
            ):
                if r in runners:
                    targeted_defaults.add(r)
        if ws_suite is not None:
            ws_needed = pr_affected_paths is None or ws_suite.path in pr_affected_paths
            if ws_needed:
                for r in package_all_runners(ws_suite, ci):
                    if r in runners:
                        targeted_defaults.add(r)
    else:
        targeted_defaults.update(runners)

    candidate_runners = [r for r in runners if r in targeted_defaults]
    if not candidate_runners and runners:
        candidate_runners = [primary_runner]
    if (
        narrowing is not None
        and narrowing.single_runner
        and (len(candidate_runners) > 1 or configured.get(primary_runner, 1) > 1)
    ):
        candidate_runners = [primary_runner]
        tier = "platform-neutral"

    has_split = any(
        configured.get(runner, 1) > 1 for runner in (*candidate_runners, *opt_runners)
    )
    items_by_step: dict[str, dict[str, tuple[str, ...]]] = {}
    has_test_routes = any(pkg.test_routes for pkg in packages)
    collect_items = (
        has_split or (bool(opt_runners) and has_test_routes) or policy.use_proved
    )
    if collect_items:
        from livery.workshop._sdk_host import discover_step_units_map

        discovered_map = discover_step_units_map(ws_root, suites, phase="test")
        for step_name, by_suite in sorted(discovered_map.items()):
            sub_items = {
                sp: tuple(sorted(it for it in items if it != sp))
                for sp, items in by_suite.items()
            }
            sub_items = {sp: items for sp, items in sub_items.items() if items}
            if sub_items:
                items_by_step[step_name] = sub_items

    active_part_ns = (
        tuple(sorted(active_required_part_namespaces(ws_root)))
        if policy.use_proved
        else ()
    )
    needs_snapshot = (
        bool(opt_runners) or policy.use_proved or (has_split and bool(items_by_step))
    )
    snapshot_ctx = (
        git.remote_snapshot(
            state_store(ws_root) if proved is None else proved,
            fetch=_prefetch_prefixes(
                [*candidate_runners, *opt_runners],
                versions,
                run,
                extra_bases=policy.extra_bases,
                extra_part_namespaces=active_part_ns,
            ),
        )
        if needs_snapshot
        else nullcontext()
    )

    escaped: frozenset[str] = frozenset()
    active_runners: list[str] = list(candidate_runners)
    leg_plans: dict[str, LegPlan] = {}
    planned_shards: dict[str, int] = {}
    base_skip_units: frozenset[str] = frozenset()
    base_proving_branch = ""

    diff_affected_paths = (
        pr_affected_paths
        if pr_affected_paths is not None
        else (
            _pr_affected_package_paths(
                ws_root, packages, run, changed=policy.changed_paths
            )
            if run is not None and run.event == "pull_request"
            else None
        )
    )
    with snapshot_ctx:
        from livery.workshop._proved import uv_lock_distributions_for_platform

        if collect_items and items_by_step and policy.use_proved:
            escaped, _escaped_why = active_escaped_packages(ws_root, store=proved)
        host_installed_dists = (
            _installed_distributions() if collect_items and items_by_step else None
        )
        resolved_root: Path = ws_root
        leg_dists_cache: dict[
            tuple[str, str], tuple[Mapping[str, str] | None, bool]
        ] = {}

        def _dists_for_leg(
            leg_runner: str, leg_py: str
        ) -> tuple[Mapping[str, str] | None, bool]:
            if not (collect_items and items_by_step):
                return None, False
            key = (leg_runner, leg_py)
            if key not in leg_dists_cache:
                locked = uv_lock_distributions_for_platform(
                    resolved_root, Platform(os=leg_runner, image="", python=leg_py)
                )
                leg_dists_cache[key] = (
                    (locked, True)
                    if locked is not None
                    else (host_installed_dists, False)
                )
            return leg_dists_cache[key]

        # Evaluate optional runners (must pass explicit runner/route/proof checks).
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
                opt_dists, _ = _dists_for_leg(opt_runner, version)
                needed, reason = _optional_runner_needed(
                    ws_root,
                    runner=opt_runner,
                    version=version,
                    all_packages=packages,
                    leg_packages=leg_pkgs,
                    test_only_paths=test_only_paths,
                    items_by_step=items_by_step,
                    ci=ci,
                    escaped=escaped,
                    installed_dists=opt_dists,
                    pr_affected_paths=diff_affected_paths,
                    run=run,
                    trigger=trigger,
                    store=proved,
                    extra_bases=policy.extra_bases,
                    held_files=_held_files,
                )
                if needed:
                    needed_any = True
                else:
                    print(f"  plan: test-{opt_runner}-{version}: {reason}; omitted")
            if needed_any and opt_runner not in active_runners:
                active_runners.append(opt_runner)

        active_platforms = [
            (runner, version) for runner in active_runners for version in versions
        ]
        measured = (
            _balance_readings(ws_root, store=proved, platforms=active_platforms)
            if has_split and items_by_step
            else {}
        )
        before_time = checkout_time(ws_root) if has_split and items_by_step else None

        specs: list[tuple[str, str, int, str]] = []
        for runner in active_runners:
            max_shards = 1 if tier == "platform-neutral" else configured.get(runner, 1)
            for version in versions:
                specs.append((runner, version, max_shards, f"test-{runner}-{version}"))

        held_files = _held_files() if policy.use_proved else None

        # The legs plan one tree, so a file is read and digested once for all.
        file_cache: dict[str, str] = {}
        dir_cache: dict[str, str] = {}

        def _eval_one(
            spec: tuple[str, str, int, str],
        ) -> tuple[str, LegPlan | None, str, int, int, int, int]:
            runner, version, max_shards, leg = spec
            leg_dists, has_lock_dists = _dists_for_leg(runner, version)
            lp, note, sel_count, total_items, extra_count, _tools = _evaluate_leg_plan(
                resolved_root,
                leg=leg,
                runner=runner,
                version=version,
                max_shards=max_shards,
                packages=packages,
                ws_suite=ws_suite,
                suites=suites,
                items_by_step=items_by_step,
                ci=ci,
                primary_runner=primary_runner,
                policy=policy,
                escaped=escaped,
                installed_dists=leg_dists,
                active_run=run,
                trigger=trigger,
                store=proved,
                measured=measured,
                before_time=before_time,
                pr_affected_paths=pr_affected_paths,
                changed_paths=pr_changed_paths,
                load_durations=has_split and bool(items_by_step),
                tool_affected_paths=diff_affected_paths,
                diff_scope=diff_scope,
                has_target_lock_dists=has_lock_dists,
                catalogue=held_files,
                file_cache=file_cache,
                dir_cache=dir_cache,
            )
            return leg, lp, note, sel_count, total_items, extra_count, max_shards

        # One leg after another: the work is Python between many short file
        # calls, and threads doing that wait for each other longer than they
        # work, so three at once take nearly twice as long as three in turn.
        results = [_eval_one(spec) for spec in specs]

        for leg, lp, note, sel_count, total_items, extra_count, max_shards in results:
            if lp is None:
                print(f"  plan: {leg}: {note}; omitted")
                continue
            leg_plans[leg] = lp
            planned_shards[leg] = lp.shards
            extra_note = f" (+{extra_count} extra)" if extra_count else ""
            suffix = f" ({note})" if note else ""
            print(
                f"  plan: {leg}: {sel_count} of {total_items} item(s)"
                f" selected{extra_note} -> {lp.shards} of {max_shards} shard(s){suffix}"
            )

        # The units of the base legs the record already proves.
        base_ctx, base_cands = _base_units_left(
            ws_root, packages, trigger=trigger, held_files=_held_files()
        )
        if policy.use_proved and run is not None and base_cands:
            plat = current_platform(
                f"test-{primary_runner}-{versions[-1]}", root=ws_root
            )
            primary_rows, branch_rows, _s_why = lookup_proved_rows_for_decision(
                ws_root,
                run=run,
                platform=plat,
                step_variants={rec.name: rec.variants for rec, _ in base_cands},
                store=proved,
                extra_bases=policy.extra_bases,
            )
            if primary_rows or branch_rows:
                s_dec = decide_units(
                    base_ctx,
                    candidate_units=base_cands,
                    primary_rows=primary_rows,
                    branch_rows=branch_rows,
                    platform=plat,
                    exact_image=False,
                )
                base_skip_units = frozenset(s_dec.proved)
                if s_dec.copied:
                    base_proving_branch = next(
                        (
                            obs.branch
                            for obs in s_dec.copied
                            if obs.branch and obs.branch != PROVED_MAIN
                        ),
                        "",
                    )
        base = _base_plan(
            ws_root,
            base_cands,
            base_skip_units,
            docs=has_docs and not skip_docs,
            store=proved,
        )
        if len(base) > 1:
            planned_shards[BASE_LEG] = len(base)
        if base:
            print(f"  plan: {BASE_LEG}: {_base_words(base)}")

    # Clamp total matrix jobs to GitHub Actions' 256-job cap.
    kept_runners = [
        r for r in active_runners if any(lp.runner == r for lp in leg_plans.values())
    ]
    if leg_plans:
        leg_counts = {(lp.runner, lp.version): lp.shards for lp in leg_plans.values()}
        before_total = sum(
            max(1, leg_counts.get((runner, version), 1))
            for runner in kept_runners
            for version in versions
        )
        leg_counts, clamped_changes = _clamp_matrix_shards(
            kept_runners,
            versions,
            leg_counts,
            limit=MAX_GITHUB_MATRIX_JOBS - len(base),
        )
        if clamped_changes:
            for (runner, version), count in leg_counts.items():
                leg = f"test-{runner}-{version}"
                if leg in leg_plans:
                    leg_plans[leg] = dataclasses.replace(leg_plans[leg], shards=count)
                    planned_shards[leg] = count
            after_total = sum(leg_counts.values())
            print(
                f"  plan: clamped test matrix from {before_total} to {after_total}"
                f" job(s) (limit {MAX_GITHUB_MATRIX_JOBS - len(base)}):"
                f" {', '.join(clamped_changes)}"
            )

    checks = any(shard.steps for shard in base)
    plan_scope: Literal["full", "affected", "nothing"] = "nothing"
    if leg_plans:
        plan_scope = (
            "affected"
            if any(lp.scope == "affected" for lp in leg_plans.values())
            else "full"
        )
    elif checks:
        plan_scope = "affected"

    return RunPlan(
        tree=tree,
        run_id=run_id,
        scope=plan_scope,
        tier=tier if (leg_plans or checks) else "no-check",
        reason=narrowing.reason if narrowing is not None else "",
        skip_check=not (checks or leg_plans),
        skip_docs=skip_docs,
        base=base,
        base_skip_units=tuple(sorted(base_skip_units)),
        base_proving_branch=base_proving_branch,
        legs=leg_plans,
        matrix=_build_matrix(
            base,
            leg_plans,
            runners=[
                primary_runner,
                *(runner for runner in kept_runners if runner != primary_runner),
            ],
            versions=versions,
            labels=runner_labels,
            degraded=",".join(skipped_names),
            pinned=pr_affected_paths is not None,
        ),
        shards=planned_shards,
        escaped_packages=tuple(sorted(escaped)),
        degraded_runners=skipped_names,
    )


def _policy_for_run(
    root: Path,
    packages: tuple[Package, ...],
    active_run: RunContext | None,
    *,
    store: StateStore | None,
    batch_prov: BatchProvenance | None,
) -> tuple[RunPolicy, _ChangeClassification | None, tuple[str, ...]]:
    """Derive `RunPolicy` for an active CI run (PR, queue, main, or audit)."""
    from livery.workshop._quality import affected_legs

    is_audit_or_dispatch = active_run is not None and active_run.event in (
        "schedule",
        "workflow_dispatch",
    )
    pn_mode: PlatformNeutralMode = "all" if is_audit_or_dispatch else "primary"
    allow_degrade = active_run is not None and is_degradable_run(
        active_run.event, active_run.ref
    )
    mc_policy = main_check_policy(root)
    use_proved = active_run is None or _reads_proofs(root, active_run)
    use_diff = affected_legs(root)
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
    extra_bases = batch_prov.lookup_bases() if batch_prov is not None else ()
    changed_paths: tuple[str, ...] | None = None
    before_ref = ""
    narrowing: _ChangeClassification | None = None
    raw_changed: tuple[str, ...] = ()

    if is_queue_push and batch_prov is not None and batch_prov.base_sha:
        raw_q = _queue_changed_paths(root, batch_prov.base_sha)
        if raw_q is not None:
            raw_changed = tuple(p for p in raw_q if not p.startswith(".workshop/"))
            changed_paths = raw_changed
            before_ref = batch_prov.base_sha
    elif (
        active_run is not None
        and active_run.event == "pull_request"
        and active_run.base_ref
    ):
        base = active_run.base_ref
        paths_ok = False
        paths: tuple[str, ...] = ()
        try:
            paths = tuple(
                p
                for p in git.changed_paths(root, base)
                if not p.startswith(".workshop/")
            )
            paths_ok = True
        except git.GitError:
            try:
                git.fetch(root)
                paths = tuple(
                    p
                    for p in git.changed_paths(root, base)
                    if not p.startswith(".workshop/")
                )
                paths_ok = True
            except git.GitError as error:
                if use_diff:
                    print(
                        f"  plan: no diff against origin/{base} ({error}); full matrix"
                    )
        if paths_ok:
            raw_changed = paths
            changed_paths = paths
            try:
                before_ref = git.merge_base(root, base)
            except git.GitError:
                before_ref = ""

    policy = RunPolicy(
        platform_neutral_mode=pn_mode,
        use_proved=use_proved,
        use_diff_narrowing=use_diff,
        allow_degrade=allow_degrade,
        main_check=mc_policy,
        changed_paths=changed_paths,
        before_ref=before_ref,
        extra_bases=extra_bases,
        fetch_reads=store is None,
    )
    return policy, narrowing, raw_changed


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
    """Plan every leg of the run, its tool subset and shards, and ``plan-meta``.

    A run that reads the state store lists its remote once: the proof of
    the tree, the batch's provenance, the recorded items and the proved
    rows are all read at the commits that one listing named.
    """
    active_run = run_context() if run is None else run
    listing = (
        git.remote_snapshot(state_store(root) if store is None else store)
        if active_run is not None and _reads_proofs(root, active_run)
        else nullcontext()
    )
    with listing:
        return _plan_ci(
            root,
            active_run,
            trigger=trigger,
            output=output,
            emit_gitlab_child=emit_gitlab_child,
            store=store,
            record=record,
            read_only=read_only,
        )


def _reads_proofs(root: Path, run: RunContext) -> bool:
    """Whether the plan of *run* narrows by what the state store has proved.

    A scheduled or dispatched run checks everything, and so does a push
    to main under ``main-check = always``.
    """
    if run.event in ("schedule", "workflow_dispatch"):
        return False
    return not (is_main_push(run) and main_check_policy(root) == "always")


def _plan_ci(
    root: Path,
    active_run: RunContext | None,
    *,
    trigger: str,
    output: Path | None,
    emit_gitlab_child: Path | None,
    store: StateStore | None,
    record: bool,
    read_only: bool,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Make the plan `plan_ci` describes, inside its listing."""
    from livery.workshop._graph import build_repository_graph

    runners, _opt_runners, _configured, runner_labels, _remapped, _ci = (
        _configured_runner_plan(root, active_run)
    )
    expected_legs = main_expected_legs(root)

    def _finish(
        plan: RunPlan, *, recorded: bool
    ) -> tuple[dict[str, Any], dict[str, int]]:
        if recorded:
            _record_plan(root, plan)
        _write_plan_output(output, plan)
        if emit_gitlab_child is not None:
            _emit_gitlab_child_pipeline(
                root,
                emit_gitlab_child,
                matrix=plan.matrix,
                runner_labels=runner_labels,
                primary_runner=runners[0],
                primary_py=gate_pythons(root)[-1],
            )
        return plan.matrix, dict(plan.shards)

    verified = _try_verified_main_early_out(
        root,
        active_run=active_run,
        expected_legs=expected_legs,
        store=store,
        read_only=read_only,
    ) or _try_verified_queue_early_out(
        root,
        active_run=active_run,
        expected_legs=expected_legs,
        store=store,
        record=record,
    )
    if verified is not None:
        # A push main-check = never leaves unproved records nothing, so the
        # gate job looks for the proof again and promotes it when it landed.
        return _finish(verified, recorded=record and bool(verified.verified_tree))

    packages = discover_packages(root)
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

    policy, _narrowing, _raw_changed = _policy_for_run(
        root, packages, active_run, store=store, batch_prov=batch_prov
    )
    graph = build_repository_graph(root, packages)
    tree_id = head_tree_id(root)
    plan = plan_run(
        graph,
        tree_id,
        store,
        policy,
        root=root,
        run=active_run,
        trigger=trigger,
    )

    if plan.tier in ("no-check", "platform-neutral") or plan.skip_docs:
        subject = "queue batch" if is_queue_push else "PR"
        if plan.skip_check:
            skipped = "every leg" if not plan.docs else "every check"
            print(f"  plan: {plan.tier} {subject} ({plan.reason}); skipping {skipped}")
        elif not plan.tests:
            skipped = "test legs" if plan.docs else "test legs and the docs"
            print(f"  plan: base-only {subject} ({plan.reason}); skipping {skipped}")
        elif plan.tier == "platform-neutral":
            print(
                f"  plan: {plan.tier} {subject} ({plan.reason});"
                f" running {runners[0]} alone (1 shard)"
            )

    return _finish(plan, recorded=record)


__all__ = [
    "LEGACY_RUN_PLAN_FILE",
    "MAX_GITHUB_MATRIX_JOBS",
    "RUN_PLAN_FILE",
    "BaseShard",
    "LegPlan",
    "RunPlan",
    "RunPolicy",
    "main_expected_legs",
    "plan_ci",
    "plan_run",
    "promote_main_from_proved_tree",
    "read_run_plan",
    "write_run_plan",
]
