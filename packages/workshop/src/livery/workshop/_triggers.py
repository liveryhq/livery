"""CI as triggers: what each trigger is, what it runs, and the verb that runs it.

A consumer never thinks about CI. They reason about a named trigger in
the process and attach a task to it. The four triggers are
``pull-request`` (a pull request, or a dispatch by hand), ``merge``
(main after a merge), ``scheduled`` (the clock), and ``release``
(dispatched by the merge trigger). A trigger is a declaration,
[livery.workshop._triggers.Trigger][]: its workflow file, its events, and
its jobs, each job stating what it needs in the workshop's words
([livery.workshop._triggers.Job][]); each forge's renderer says those in
its own. The emitted workflow is a static shell, one
``fm ci.run --trigger=<t> --job=<j>`` per job, with ``--shard=<i>of<n>``
on a check leg the contract splits, and what a job does is data: the
builtin schedule below, plus the ``[[ci.tasks]]`` entries a workspace
declares in ``workshop.toml``.

Reach for [livery.workshop._triggers.run_trigger][] to run a job's
entries, and `schedule` to see them. Every entry runs as a child of
the runner's own command, so a scheduled task is any task the
workspace mounts, and the child's exit is the entry's.

The merge trigger inherits the pull-request trigger's jobs: a push to
main runs the same checks, plus the jobs only a merge has (the docs
deploy, the governance reconcile). A shell spells
``--trigger=pull-request`` on the shared jobs and the verb promotes
the trigger on a push, so the YAML carries no decision.

A package contributes a trigger of its own through ``[[ci.trigger]]`` in
its ``workshop.toml``: a scheduled trigger with a dispatch entry, one
job on the runners and Pythons it names, running the task it names
with the default job token and nothing more. `triggers` is every trigger
a workspace has, the builtin four first; every reader takes that set.
"""

from __future__ import annotations

import contextlib
import os
import re
import zlib
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, cast

import livery.footman as footman
from livery.ci import (
    AccessLevel,
    ConcurrencySpec,
    CredentialSpec,
    OidcAudience,
    TrustLevel,
    WorkflowRunFilter,
)
from livery.footman import Tasks, fail
from livery.workshop._ci_context import (
    LEG_VARIABLE,
    TRIGGER_VARIABLE,
    is_main_push,
    run_context,
    state_store,
)
from livery.workshop._contract import load_contract
from livery.workshop._shard import ONE, Shard, platform_leg, shard_of

if TYPE_CHECKING:
    from livery.git import Row
    from livery.workshop._ci_context import RunContext
    from livery.workshop._influence import Inputs

#: Supported CI backend identifiers.
CIHostKind: TypeAlias = Literal["github-actions", "gitea-actions", "gitlab-ci"]


@dataclass(frozen=True)
class HostStepSpec:
    """One host-contributed step declared by an extension under ``[ci.hosts.*]``."""

    name: str = ""
    run: str = ""
    uses: str = ""
    with_inputs: tuple[tuple[str, str], ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    if_condition: str = ""
    step_id: str = ""


@dataclass(frozen=True)
class WorkshopCredentialSpec(CredentialSpec):
    """Workshop-extended `CredentialSpec` carrying setup URL and declaring extension."""

    create: str = ""
    extension: str = ""


@dataclass(frozen=True)
class WorkshopOidcAudience(OidcAudience):
    """Workshop-extended `OidcAudience` carrying declaring extension metadata."""

    extension: str = ""


#: The events a trigger may run on, in the forges' words.
EVENT_NAMES = (
    "pull_request",
    "pull_request_target",
    "push",
    "schedule",
    "workflow_run",
    "workflow_dispatch",
)

#: Valid access levels a CI task or job may declare.
ACCESS_LEVELS: tuple[AccessLevel, ...] = ("minimal", "write", "admin")

#: Valid ``[ci] main-check`` policy values.
MainCheckPolicy: TypeAlias = Literal["always", "if-unproved", "never"]
MAIN_CHECK_POLICIES: tuple[MainCheckPolicy, ...] = ("always", "if-unproved", "never")


def queue_enabled(root: Path) -> bool:
    """Whether the ``queue`` extension is listed in *root*'s workspace contract."""
    path = root / "workshop.toml"
    if not path.is_file():
        return False
    from livery.workshop._contract_keys import listed_extensions

    return "queue" in listed_extensions(load_contract(path))


#: Valid ``[ci] audit-every`` and ``[ci] maintenance-every`` cadence values.
PERIODIC_CADENCES: tuple[str, ...] = ("6h", "12h", "1d", "3d", "1w", "off")

#: Valid ``every`` values for ``[[ci.tasks]]`` and ``[[ci.trigger]]``.
TASK_CADENCES: tuple[str, ...] = ("1h", "6h", "12h", "1d", "3d", "1w", "2w")

#: Cadence durations in hours for periodic workflows and reconciliation.
CADENCE_HOURS: dict[str, int] = {
    "1h": 1,
    "6h": 6,
    "12h": 12,
    "1d": 24,
    "3d": 72,
    "1w": 168,
    "2w": 336,
}


def validate_cron(expr: str, *, where: str) -> str:
    """Validate a standard 5-field UTC cron expression and return it stripped."""
    cleaned = " ".join(expr.strip().split())
    parts = cleaned.split(" ")
    if not cleaned or len(parts) != 5:
        fail(
            f"{where}: cron {expr!r} is not a 5-field UTC cron expression"
            " (minute hour day-of-month month day-of-week)"
        )
    return cleaned


def cadence_to_cron(every: str, *, salt: str = "") -> str:
    """Compile a cadence (``1h``..``2w``) into a deterministic 5-field UTC cron."""
    if every not in CADENCE_HOURS:
        fail(f"cadence {every!r} is not valid; use one of {', '.join(TASK_CADENCES)}")
    minute = (zlib.crc32(salt.encode("utf-8")) % 53) + 3
    hour = (zlib.crc32(f"{salt}:hour".encode()) % 5) + 1
    if every == "1h":
        return f"{minute} * * * *"
    if every == "6h":
        h0 = hour % 6
        hours = ",".join(str(h0 + step) for step in (0, 6, 12, 18))
        return f"{minute} {hours} * * *"
    if every == "12h":
        h0 = hour % 12
        return f"{minute} {h0},{h0 + 12} * * *"
    if every == "1d":
        return f"{minute} {hour} * * *"
    if every == "3d":
        return f"{minute} {hour} */3 * *"
    # Both 1w and 2w fire on Monday UTC; 2w enforces even ISO week on schedule runs.
    return f"{minute} {hour} * * 1"


def period_key(every: str, when: datetime | None = None) -> str:
    """Return a deterministic period bucket identifier for *every* at *when* (UTC)."""
    now = when if when is not None else datetime.now(UTC)
    now = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
    if every == "1h":
        return now.strftime("%Y-%m-%d-H%H")
    if every == "6h":
        return f"{now:%Y-%m-%d}-Q{now.hour // 6}"
    if every == "12h":
        return f"{now:%Y-%m-%d}-H{now.hour // 12}"
    if every == "3d":
        return f"{now:%Y}-D{(now.timetuple().tm_yday - 1) // 3}"
    if every == "1w":
        iso = now.isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    if every == "2w":
        iso = now.isocalendar()
        return f"{iso.year}-2W{iso.week // 2:02d}"
    return now.strftime("%Y-%m-%d")


def audit_every(root: Path) -> str:
    """Resolve ``[ci] audit-every`` for *root* (default ``"1d"``)."""
    path = root / "workshop.toml"
    if not path.is_file():
        return "1d"
    contract = load_contract(path)
    ci = contract.get("ci") or {}
    raw = ci.get("audit-every")
    if raw is None:
        return "1d"
    value = str(raw).strip()
    if value not in PERIODIC_CADENCES:
        fail(f"[ci] audit-every is {raw!r}; use one of {', '.join(PERIODIC_CADENCES)}")
    return value


def maintenance_every(root: Path) -> str:
    """Resolve ``[ci] maintenance-every`` for *root* (default ``"1d"``)."""
    path = root / "workshop.toml"
    if not path.is_file():
        return "1d"
    contract = load_contract(path)
    ci = contract.get("ci") or {}
    raw = ci.get("maintenance-every")
    if raw is None:
        return "1d"
    value = str(raw).strip()
    if value not in PERIODIC_CADENCES:
        fail(
            f"[ci] maintenance-every is {raw!r}; use one of"
            f" {', '.join(PERIODIC_CADENCES)}"
        )
    return value


def main_check_policy(root: Path) -> MainCheckPolicy:
    """Resolve the effective ``[ci] main-check`` policy for *root*.

    An explicit ``[ci] main-check`` in ``workshop.toml`` wins, except that
    ``"never"`` is refused unless ``queue`` is listed in
    ``[workspace] extensions``. When omitted, defaults to ``"never"`` if
    ``queue`` is enabled, and ``"if-unproved"`` otherwise.
    """
    path = root / "workshop.toml"
    if not path.is_file():
        return "if-unproved"
    from livery.workshop._contract_keys import listed_extensions

    contract = load_contract(path)
    has_queue = "queue" in listed_extensions(contract)
    ci = contract.get("ci") or {}
    raw = ci.get("main-check")
    if raw is not None:
        value = str(raw).strip()
        if value == "always":
            return "always"
        if value == "if-unproved":
            return "if-unproved"
        if value == "never":
            if not has_queue:
                fail(
                    '[ci] main-check = "never" requires the "queue" extension in'
                    " [workspace] extensions; without a merge queue, use"
                    ' "if-unproved" or "always"'
                )
            return "never"
        fail(f"[ci] main-check is {raw!r}; use one of {', '.join(MAIN_CHECK_POLICIES)}")
    return "never" if has_queue else "if-unproved"


def ci_timeout_minutes(root: Path) -> int | None:
    """Resolve optional ``[ci] timeout-minutes`` for *root*, or ``None`` when absent.

    Raises:
        Failed: When ``[ci] timeout-minutes`` is set to a non-integer or a
            value less than 1.
    """
    path = root / "workshop.toml"
    if not path.is_file():
        return None
    contract = load_contract(path)
    ci = contract.get("ci") or {}
    raw = ci.get("timeout-minutes")
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        fail(f"[ci] timeout-minutes is {raw!r}; use a positive integer (minutes)")
    return raw


def ci_runner_env(root: Path) -> dict[str, dict[str, str]]:
    """Resolve optional ``[ci.runner-env.<runner>]`` env overrides for *root*."""
    path = root / "workshop.toml"
    if not path.is_file():
        return {}
    contract = load_contract(path)
    ci = contract.get("ci") or {}
    raw = ci.get("runner-env")
    if not raw:
        return {}
    out: dict[str, dict[str, str]] = {}
    for runner, table in raw.items():
        vars_map = {
            str(key).strip(): str(val) for key, val in table.items() if str(key).strip()
        }
        if vars_map:
            out[str(runner)] = vars_map
    return out


#: Maximum permitted access levels per builtin trigger.
ALLOWED_ACCESS_BY_TRIGGER: dict[str, tuple[AccessLevel, ...]] = {
    "pull-request": ("minimal",),
    "merge": ("minimal", "write", "admin"),
    "audit": ("minimal", "write"),
    "maintenance": ("minimal", "write"),
    "release": ("minimal", "write"),
}


#: The scheduled trigger's dispatch input naming the tasks a run takes,
#: comma-separated; empty runs the whole schedule. A rehearsal names the
#: loop alone, ``fm ci.dispatch --trigger=scheduled --only=ci.e2e``.
ONLY = "only"


@dataclass(frozen=True)
class Input:
    """One input a dispatched trigger takes, as the forge prompts for it.

    Attributes:
        name: The input's name, as the dispatch passes it.
        description: What the input is, for the person dispatching.
        required: Whether a dispatch without it is refused.
        default: The value an absent optional input takes.
    """

    name: str
    description: str
    required: bool = False
    default: str = ""


@dataclass(frozen=True)
class Job:
    """One job of a trigger's shell, in the workshop's words.

    Each forge's renderer says these in that forge's words: a grant, a
    step, an action, an image. Nothing here is forge-shaped.

    Attributes:
        name: The job's name, and the ``--job`` its one call passes.
        matrix: The legs the job fans out to: ``legs`` for one per
            runner and gate Python, ``pythons`` for one per Python of
            the whole matrix on the first runner, ``runners`` for one
            per runner label the job's ``labels`` function names, with
            no Python of its own, ``declared`` for one per runner and
            Python the job itself names, ``""`` for one job on one
            runner.
        runners: The runners a ``declared`` matrix fans out to.
        pythons: The Pythons a ``declared`` matrix fans out to.
        labels: The function naming the runner labels a ``runners``
            matrix fans out to, given the workspace's root; None for a
            job of any other matrix. A ``runners`` job whose function
            names no label renders no job, and a need on it drops.
        needs: The jobs of the trigger this one waits for.
        always: Whether the job runs when a job it needs was red, the
            verdict job's shape.
        fetch: How deep the checkout is: ``full`` for every commit,
            ``tags`` for the tags as well, ``2`` for the commit and its
            parent, ``""`` for the commit alone.
        token: The credential the verb sees as ``FORGE_TOKEN``: ``job``
            for the run's own token, ``repository`` for the repository's
            secret when present and the job's otherwise, ``secret`` for
            the repository's secret alone, ``admin`` for the admin
            secret as ``FORGE_ADMIN_TOKEN``, ``""`` for none.
        writes: Whether the job pushes to the repository (the state
            store, a receipt tag), which needs the write grant.
        pushes: Whether the job pushes through git itself, so the
            checkout carries the credential the push needs.
        publishes_index: Whether the job uploads to a package index,
            so the index token reaches it as ``UV_PUBLISH_TOKEN``.
        installs: The function naming the system packages the job
            installs before it enters, given the workspace's root;
            None for none. The extension that contributes the job
            names it, so the render installs them without knowing
            what they are for.
        conan_cache: Whether the job builds native packages, so the
            lane restores and saves conan's home around it.
        cache_dir: Workspace-relative directory restored before the job
            enters and saved after, keyed on the job name, runner,
            ``uv.lock`` and commit; ``""`` for none.
        deploy: The function naming the seam the job publishes a site
            through after the call, given the workspace's root; None
            for a job that publishes none. A ``pages`` seam is the
            forge's own hosting: GitHub's grant and upload, GitLab's
            ``pages`` job.
        publishes: The artifact the job uploads, ``""`` for none.
        paths: The paths the uploaded artifact carries, as the forge
            globs them; ``()`` for a job that publishes none.
        upload_always: Whether the artifact upload runs even when a
            previous step failed (``if: always()`` / ``when: always``),
            so red legs still hand diagnostic rows to downstream jobs.
        retention_days: Days the forge retains the uploaded artifact
            before automatic expiry; ``0`` uses the forge default.
        collects: The artifact the job downloads first, ``""`` for none.
        environment: The named deployment environment the job runs in,
            ``""`` for none.
        isolated: Module path of an isolated Tier 1 entry point (such
            as ``livery.workshop._govern_entry``) that runs via
            ``uv run --isolated --no-project`` under ``python3 -I``
            without entering the workspace, loading ``tasks.py``, or
            folding ``.repo.env``; ``""`` for normal workspace jobs.
        dispatches: Whether the job starts another workflow through the
            forge's API, which GitHub's workflow token may do only with
            the ``actions: write`` grant.
        inputs: The files the job's entries read, declared as a step
            declares its own: a pull request's run that changed none of
            them skips the entries. None for a job that always runs.
        step: What the forge's run page calls the one call; the job's
            name capitalised when empty.
        note: The comment the rendered shell prints above the job.
        joins: Whether the job is a contribution to a job the trigger
            already has, declared or inherited. It renders as no job of
            its own: its entries follow that job's, and its plumbing,
            what it collects and publishes, the seam it deploys through
            and the packages it installs, renders on that job under the
            contributing trigger's own event condition.
    """

    name: str
    matrix: str = ""
    runners: tuple[str, ...] = ()
    pythons: tuple[str, ...] = ()
    labels: Callable[[Path], Sequence[str]] | None = None
    needs: tuple[str, ...] = ()
    always: bool = False
    fetch: str = ""
    access: AccessLevel = "minimal"
    token: str = ""
    writes: bool = False
    pushes: bool = False
    publishes_index: bool = False
    installs: Callable[[Path], Sequence[str]] | None = None
    conan_cache: bool = False
    cache_dir: str = ""
    publishes: str = ""
    paths: tuple[str, ...] = ()
    upload_always: bool = False
    retention_days: int = 0
    collects: str = ""
    extra_collects: tuple[str, ...] = ()
    environment: str = ""
    environment_url: str = ""
    if_condition: str = ""
    host_only: bool = False
    deploy: bool = False
    when: Callable[[Path], bool] | None = None
    precheck: Callable[[Path | None, str], str] | None = None
    per_host: tuple[HostContribution, ...] = ()
    isolated: str = ""
    isolated_args: tuple[str, ...] = ()
    isolated_package: str = ""
    isolated_with: tuple[str, ...] = ()
    dispatches: bool = False
    inputs: Inputs | None = None
    credentials: tuple[CredentialSpec, ...] = ()
    vars: tuple[str, ...] = ()
    oidc_audiences: tuple[OidcAudience, ...] = ()
    concurrency: ConcurrencySpec | None = None
    hosts: tuple[CIHostKind, ...] = ()
    only_hosts: tuple[CIHostKind, ...] = ()
    host_steps: tuple[HostStepSpec, ...] = ()
    host_permissions: tuple[tuple[str, str], ...] = ()
    tools: tuple[str, ...] = ()
    step: str = ""
    step_id: str = ""
    outputs: tuple[tuple[str, str], ...] = ()
    note: str = ""
    joins: bool = False


@dataclass(frozen=True)
class Trigger:
    """One trigger: its workflow file, its events, and its jobs.

    Attributes:
        name: The trigger's name, and the ``--trigger`` its jobs pass.
        workflow: The workflow file the trigger's shell is, as GitHub and
            Gitea address a dispatch and name a run. Two triggers may
            share one, the gate and the merge trigger do, when their
            events do not overlap. GitLab has one pipeline document and
            names a dispatched pipeline after this.
        events: The events that start the trigger's runs, from
            `EVENT_NAMES`.
        jobs: The trigger's own jobs, in order.
        inherits: A trigger whose jobs this one runs first, the gate's
            for the merge trigger; ``""`` for none.
        inputs: The inputs a dispatch takes. A trigger with a required
            one is dispatched by a verb that supplies it, never by
            hand. Every job of a trigger that takes a ``workshop`` input
            installs the released workshop it names, over the
            checkout's own, before its one call.
        ref_input: The input naming the commit the jobs check out,
            ``""`` for the run's own commit.
        cron: When the clock starts the trigger, for a trigger whose
            events include ``schedule``, in cron's five fields, UTC.
            GitHub and Gitea read it from the workflow file; on
            GitLab the clock is a pipeline schedule the governance
            reconcile creates from it.
        trust: Whether code executed by this trigger is ``untrusted``
            (proposed change, ``minimal`` access only) or ``trusted``.
        workflow_run: Optional ``workflow_run`` event filter.
        pull_request_types: Activity types for ``pull_request`` or
            ``pull_request_target`` events.
        concurrency: Optional workflow-level concurrency group.
        push_paths: Optional path globs restricting ``push`` events to
            matching file changes.
        note: The comment the rendered shell prints under its name.
    """

    name: str
    workflow: str
    events: tuple[str, ...]
    jobs: tuple[Job, ...] = ()
    inherits: str = ""
    inputs: tuple[Input, ...] = ()
    ref_input: str = ""
    cron: str = ""
    trust: TrustLevel = "trusted"
    workflow_run: WorkflowRunFilter | None = None
    pull_request_types: tuple[str, ...] = (
        "opened",
        "synchronize",
        "reopened",
        "labeled",
    )
    push_paths: tuple[str, ...] = ()
    concurrency: ConcurrencySpec | None = None
    hosts: tuple[CIHostKind, ...] = ()
    destination_name: str = ""
    pages_path: str = ""
    periodic_every: str = ""
    note: str = ""


#: Default daily UTC cron for periodic workflows before per-trigger salting.
CLOCK = "17 4 * * *"

#: The five builtin triggers: pull-request, merge, audit, maintenance, release.
DECLARED: tuple[Trigger, ...] = (
    Trigger(
        "pull-request",
        "ci.yml",
        ("pull_request", "workflow_dispatch"),
        trust="untrusted",
        note=(
            "Pull-request and manual-dispatch CI: plan -> [static (+docs),"
            " test[0..N]] -> gate. On unsharded single-runner workspaces,"
            " static and test collapse into a single job before gate."
        ),
        jobs=(
            Job(
                "static",
                fetch="full",
                publishes="run-legs",
                paths=(".workshop/run-legs",),
                upload_always=True,
                retention_days=1,
                note=(
                    "Platform-independent static checks (lint, format, types,"
                    " security) and folded PR docs check on the primary runner."
                ),
            ),
            Job(
                "test",
                matrix="legs",
                fetch="full",
                publishes="run-legs",
                paths=(".workshop/run-legs",),
                upload_always=True,
                retention_days=1,
                note=(
                    "Platform-dependent test legs: each runs read-only with its"
                    " per-leg tool subset and uploads its timing row, coverage"
                    " part, and spooled trace for gate, even when a leg is red."
                ),
            ),
            Job(
                "gate",
                needs=("static", "test"),
                always=True,
                fetch="full",
                token="job",
                writes=True,
                collects="run-legs",
                vars=("LIVERY_SKIP_RUNNERS",),
                step="Verdict",
                note=(
                    "The one required context. Branch protection points here,"
                    " so the matrix can grow or shrink without touching"
                    " repository settings. Folds shard rows and coverage,"
                    " batch-pushes spooled traces, judges required jobs, and"
                    " stamps the proved tree."
                ),
            ),
        ),
    ),
    Trigger(
        "merge",
        "govern.yml",
        ("push",),
        inherits="pull-request",
        jobs=(
            Job(
                "govern",
                fetch="2",
                access="admin",
                token="admin",
                environment="govern",
                isolated="livery.workshop._govern_entry",
                isolated_args=("--if-changed",),
                note=(
                    "The repository settings reconciled when a merge changed"
                    " governed config or owners. Compiled into standalone"
                    " govern.yml with narrow path filters."
                ),
            ),
        ),
    ),
    Trigger(
        "audit",
        "audit.yml",
        ("schedule", "workflow_dispatch"),
        cron=cadence_to_cron("1d", salt="audit"),
        concurrency=ConcurrencySpec(group="audit", cancel_in_progress=False),
        periodic_every="1d",
        note=(
            "Full cross-OS and full Python-matrix audit over all workspace"
            " packages (including platform-neutral packages). Skips without"
            " checkout when main has not moved since the last green audit."
        ),
        jobs=(
            Job(
                "suite",
                matrix="legs",
                fetch="full",
                access="minimal",
                token="",
                writes=False,
                conan_cache=True,
                publishes="run-legs",
                paths=(".workshop/run-legs",),
                upload_always=True,
                retention_days=1,
                note=(
                    "Read-only full suite across (runners x gate_pythons) U"
                    " (runners[0] x non_gate_pythons), spooling timing rows"
                    " and traces for audit-verdict."
                ),
            ),
            Job(
                "audit-verdict",
                needs=("suite",),
                always=True,
                fetch="full",
                access="minimal",
                token="job",
                writes=True,
                collects="run-legs",
                step="Audit verdict",
                note=(
                    "Batch-pushes spooled suite traces and stamps"
                    " refs/workshop/audit-verdict when the full suite is green."
                ),
            ),
        ),
    ),
    Trigger(
        "maintenance",
        "maintenance.yml",
        ("schedule", "workflow_dispatch"),
        cron=cadence_to_cron("1d", salt="maintenance"),
        inputs=(
            Input(
                ONLY,
                description="Comma-separated tasks to run alone",
            ),
        ),
        concurrency=ConcurrencySpec(group="maintenance", cancel_in_progress=False),
        periodic_every="1d",
        note=(
            "Unconditional housekeeping and self-healing reconciliation:"
            " doctor --fix, janitor, overdue periodic recovery, and missed"
            " path-filtered workflow reconciliation."
        ),
        jobs=(
            Job(
                "maintenance",
                fetch="full",
                access="write",
                token="repository",
                writes=True,
                pushes=False,
                dispatches=True,
                environment="automation",
                step="Maintenance",
                note=(
                    "Runs doctor --fix, janitor, and ci.reconcile unconditionally"
                    " on its clock."
                ),
            ),
        ),
    ),
    Trigger(
        "release",
        "release.yml",
        ("push", "workflow_dispatch"),
        push_paths=(".release-manifests/**",),
        concurrency=ConcurrencySpec(group="release", cancel_in_progress=False),
        inputs=(
            Input(
                "ref",
                "the release squash to publish (defaults to HEAD on push)",
                required=False,
                default="",
            ),
            Input(
                "workshop",
                "a released livery-workshop version to drive the wave; empty"
                " runs the squash's own",
            ),
        ),
        ref_input="ref",
        note=(
            "The release train: starts directly on a push to main touching"
            " .release-manifests/** or via manual dispatch. Builds"
            " distributions read-only, publishes in Tier 1 isolation, and cuts"
            " receipt tags only after the index confirms each member."
        ),
        jobs=(
            Job(
                "build",
                fetch="full",
                publishes="dists",
                paths=(
                    "packages/*/dist/*",
                    "packages/*/*/dist/*",
                    "packages/.release-dists.json",
                    "packages/.release-traces",
                ),
                retention_days=1,
                step="Build release distributions",
                note=(
                    "Build the release's distributions in an unprivileged job"
                    " with no publishing credentials, record their SHA-256"
                    " digests, and spool the build trace inside dists."
                ),
            ),
            Job(
                "publish",
                needs=("build",),
                collects="dists",
                fetch="full",
                access="write",
                token="job",
                writes=True,
                pushes=True,
                publishes_index=True,
                environment="publish",
                isolated="livery.workshop._publish_entry",
                step="Publish the wave",
                step_id="publish",
                outputs=(("pending_receipts", "pending_receipts"),),
                note=(
                    "Verify prebuilt distributions in isolation, publish the"
                    " ref, push spooled build + publish traces, and cut receipt"
                    " tags after the index confirms each member."
                ),
            ),
            Job(
                "receipts",
                needs=("build", "publish"),
                collects="dists",
                fetch="full",
                access="write",
                token="repository",
                writes=True,
                pushes=True,
                environment="automation",
                if_condition="pending_receipts",
                isolated="livery.workshop._publish_entry",
                isolated_args=("--receipts-only",),
                only_hosts=("github-actions",),
                step="Push deferred receipt tags",
                note=(
                    "Fallback receipt tag push: runs only when publish hit"
                    " GitHub's workflow-file restriction on GITHUB_TOKEN."
                ),
            ),
        ),
    ),
)


#: Write-level host permissions that an untrusted trigger or minimal-access
#: host contribution may never request.
_UNTRUSTED_FORBIDDEN_WRITE_PERMISSIONS: frozenset[str] = frozenset(
    {
        "actions",
        "administration",
        "attestations",
        "deployments",
        "id-token",
        "packages",
        "pages",
        "security-events",
        "workflows",
    }
)


def _check_untrusted_permissions(
    permissions: Sequence[tuple[str, str]], *, where: str
) -> None:
    """Refuse privileged write permissions on untrusted triggers or minimal jobs."""
    for perm, level in permissions:
        key = perm.strip().lower()
        val = level.strip().lower()
        if val == "write" and key in _UNTRUSTED_FORBIDDEN_WRITE_PERMISSIONS:
            fail(
                f"{where}: untrusted trigger / minimal access may not request"
                f" privileged host permission {key}: {val}"
            )


def _effective_trust(trigger: Trigger) -> TrustLevel:
    """Any trigger on ``pull_request`` is untrusted regardless of declared trust."""
    if trigger.trust == "untrusted" or "pull_request" in trigger.events:
        return "untrusted"
    return "trusted"


def _verify_job_trust(
    trigger_name: str,
    job: Job,
    *,
    where: str,
    trust: TrustLevel,
) -> None:
    """Enforce trust-boundary invariants for *job* on *trigger_name*."""
    verify_access(
        trigger_name,
        job.access,
        where=where,
        trust=trust,
        has_oidc=bool(job.oidc_audiences),
    )
    if trust == "untrusted":
        if job.dispatches:
            fail(
                f"{where}: untrusted trigger {trigger_name!r} may not set"
                " dispatches=True (actions: write is restricted to trusted"
                " triggers)"
            )
        if job.credentials:
            names = ", ".join(cred.name for cred in job.credentials)
            fail(
                f"{where}: untrusted trigger {trigger_name!r} may not carry"
                f" credentials ({names})"
            )
        if job.oidc_audiences:
            fail(
                f"{where}: untrusted trigger {trigger_name!r} may not request"
                " OIDC identity tokens"
            )
        _check_untrusted_permissions(job.host_permissions, where=where)
        for host_item in job.per_host:
            _check_untrusted_permissions(host_item.permissions, where=where)


def verify_access(
    trigger: str,
    access: str,
    *,
    where: str,
    trust: TrustLevel = "trusted",
    has_oidc: bool = False,
) -> AccessLevel:
    """Validate *access* against *trigger*'s trust boundary and return it."""
    if access not in ACCESS_LEVELS:
        fail(
            f"{where}: access {access!r} is not valid; use one of"
            f" {', '.join(ACCESS_LEVELS)}"
        )
    allowed = ALLOWED_ACCESS_BY_TRIGGER.get(trigger)
    if trust == "untrusted" and access != "minimal":
        fail(
            f"{where}: untrusted trigger {trigger!r} permits 'minimal' access"
            f" only; got {access!r}"
        )
    if allowed is not None and access not in allowed:
        fail(
            f"{where}: trigger {trigger!r} does not permit {access!r} access;"
            f" permitted levels are {', '.join(allowed)}"
        )
    if has_oidc and access != "write":
        fail(f"{where}: OIDC identity tokens require access = 'write'; got {access!r}")
    return access


def verify_triggers(triggers: tuple[Trigger, ...]) -> None:
    """Refuse a set of declarations a shell cannot be rendered from.

    A trigger name declared twice, an event outside `EVENT_NAMES`, a
    trigger inheriting one that is not declared, two triggers sharing a
    workflow file whose events overlap (a run would belong to both),
    a job name declared twice in one trigger, a job needing a job the
    trigger does not have, a job collecting an artifact no job of the
    trigger publishes, a job collecting an artifact from jobs it
    does not wait for, an access level violating trust boundaries,
    ``workflow_run`` without a filter, or ``pull_request_target`` on a
    non-isolated job each refuse naming the trigger and the fault.
    """
    by_name: dict[str, Trigger] = {}
    for trigger in triggers:
        if trigger.name in by_name:
            fail(f"the {trigger.name} trigger is declared twice")
        by_name[trigger.name] = trigger
    for trigger in triggers:
        for event in trigger.events:
            if event not in EVENT_NAMES:
                fail(
                    f"the {trigger.name} trigger runs on {event!r}, which is not an"
                    f" event; the events are {', '.join(EVENT_NAMES)}"
                )
        if trigger.inherits and trigger.inherits not in by_name:
            fail(
                f"the {trigger.name} trigger inherits {trigger.inherits!r}, which is"
                " not a declared trigger"
            )
        if ("schedule" in trigger.events) != bool(trigger.cron):
            fail(
                f"the {trigger.name} trigger "
                + (
                    "runs on the clock and names no cron"
                    if "schedule" in trigger.events
                    else "names a cron and does not run on the clock"
                )
            )
        if "workflow_run" in trigger.events and trigger.workflow_run is None:
            fail(
                f"the {trigger.name} trigger runs on 'workflow_run' and declares no"
                " workflow_run filter"
            )
        for other in triggers:
            if other.name >= trigger.name or other.workflow != trigger.workflow:
                continue
            shared = sorted(set(trigger.events) & set(other.events))
            if shared:
                fail(
                    f"the {other.name} and {trigger.name} triggers share"
                    f" {trigger.workflow} and both run on {', '.join(shared)}:"
                    " a run would belong to both"
                )
        inherited = by_name[trigger.inherits].jobs if trigger.inherits else ()
        names: list[str] = [job.name for job in inherited if not job.joins]
        for job in trigger.jobs:
            _verify_job_trust(
                trigger.name,
                job,
                where=f"{trigger.name}/{job.name}",
                trust=_effective_trust(trigger),
            )
            if (
                "pull_request_target" in trigger.events
                and not job.joins
                and not job.isolated
            ):
                fail(
                    f"the {trigger.name} trigger's {job.name} job uses"
                    " 'pull_request_target' without Tier 1 isolation; only"
                    " isolated jobs may trigger on pull_request_target"
                )
            if job.joins:
                continue
            if job.name in names:
                fail(f"the {trigger.name} trigger declares the job {job.name!r} twice")
            names.append(job.name)
        lineage = (*inherited, *trigger.jobs)
        # A join renders on the job it joins: it waits for what that job
        # waits for, and its own needs never render.
        waits = {job.name: job.needs for job in lineage if not job.joins}
        for job in trigger.jobs:
            for need in job.needs:
                if need not in names:
                    fail(
                        f"the {trigger.name} trigger's {job.name} job needs"
                        f" {need!r}, which the trigger does not have; its jobs"
                        f" are {', '.join(names)}"
                    )
            collect_names = (
                (job.collects,) if job.collects else ()
            ) + job.extra_collects
            for artifact in collect_names:
                publishers = list(
                    dict.fromkeys(
                        other.name for other in lineage if other.publishes == artifact
                    )
                )
                if not publishers:
                    fail(
                        f"the {trigger.name} trigger's {job.name} job collects"
                        f" {artifact!r}, which no job of the trigger publishes"
                    )
                if not set(publishers) & set(waits.get(job.name, job.needs)):
                    fail(
                        f"the {trigger.name} trigger's {job.name} job collects"
                        f" {artifact!r} and waits for no job that publishes it"
                        f" ({', '.join(publishers)}); a job collects only from the"
                        " jobs it needs"
                    )


verify_triggers(DECLARED)

#: The builtin triggers by name.
TRIGGER_BY_NAME: dict[str, Trigger] = {trigger.name: trigger for trigger in DECLARED}

#: The builtin triggers, in the order a change meets them. A workspace
#: may have more: `triggers` adds the ones its packages contribute.
TRIGGERS = tuple(trigger.name for trigger in DECLARED)

#: What a contributed trigger's name may look like: a workflow file
#: name and a job name at once.
TRIGGER_NAME = re.compile(r"^[a-z][a-z0-9-]*$")


#: The runner's merged task tree, kept by the workshop's ``pre_tasks``
#: hook for the span of one invocation: discovery merges every extension's
#: tree into the invocation and resets the module-level root, so a
#: check against what this runner mounts reads it here.
MOUNTED: Tasks | None = None


def _mounted(task: str) -> bool:
    """Whether the runner mounts the task at the dotted address *task*.

    The invocation's merged tree when a run kept one. A process that
    kept no tree, a test reading the repository's own contract, holds
    only what it happened to import, never the workspace's mounted
    set, so it cannot answer and defers: the runner checks at the
    trigger's dispatch and at every load inside a run.
    """
    if MOUNTED is None:
        return True
    return MOUNTED.get(task) is not None


@dataclass(frozen=True)
class Contribution:
    """A trigger a package contributes, and the entry that runs it.

    Attributes:
        trigger: The trigger, a scheduled one with a dispatch entry and
            one job named after it.
        entry: The task the job runs, with its cadence.
    """

    trigger: Trigger
    entry: Entry


def contributed(
    root: Path, *, mounted: Callable[[str], bool] | None = None
) -> tuple[Contribution, ...]:
    """The ``[[ci.trigger]]`` declarations of *root*'s packages, refusing bad ones.

    Each table names a ``name`` (the trigger's, a workflow file name and
    a job name at once), a ``task``, and optionally ``args``,
    ``every`` (a cadence from `CADENCES`), ``runners`` (the root
    contract's when absent) and ``pythons`` (the newest gate Python
    when absent). A name that is a builtin trigger or that two packages
    claim, a name `TRIGGER_NAME` refuses, a cadence that is not one, a
    task *mounted* does not know (the runner's own registry when
    absent), and a permission, secret or environment key each refuse
    at load, naming the package and the trigger.
    """
    from livery.workshop._packages import discover_packages
    from livery.workshop._pythons import gate_pythons

    mounted = mounted or _mounted
    contract = load_contract(root / "workshop.toml")
    ci_table = contract.get("ci") or {}
    default_runners = tuple(
        str(r) for r in (ci_table.get("runners") or ["ubuntu-latest"])
    )
    default_pythons: tuple[str, ...] | None = None
    found: dict[str, str] = {}
    contributions: list[Contribution] = []
    for package in discover_packages(root):
        package_contract = load_contract(package.directory / "workshop.toml")
        raw = (package_contract.get("ci") or {}).get("trigger") or []
        if not isinstance(raw, list):
            fail(
                f"{package.path}: [ci] trigger must be a list of [[ci.trigger]] tables"
            )
        for index, item in enumerate(raw, start=1):
            where = f"{package.path} [[ci.trigger]] entry {index}"
            if not isinstance(item, dict):
                fail(f"{where} is not a table")
            name = str(item.get("name", ""))
            task = str(item.get("task", ""))
            if not name:
                fail(f"{where}: names no trigger")
            if name in TRIGGER_BY_NAME:
                fail(
                    f"{where}: {name!r} is a builtin trigger; a package contributes"
                    " a trigger of its own and adds no job to the gate"
                )
            if not TRIGGER_NAME.match(name):
                fail(
                    f"{where}: {name!r} is not a trigger name; a name is a workflow"
                    " file's, lower-case letters, digits and dashes, starting"
                    " with a letter"
                )
            if name in found:
                fail(
                    f"{where}: {name!r} is already the trigger {found[name]}"
                    " declares; two packages cannot share one"
                )
            if not task:
                fail(f"{where} ({name}): names no task")
            if not mounted(task):
                fail(
                    f"{where} ({name}): the runner mounts no task {task!r}; a"
                    " trigger runs a task some extension mounts"
                )
            args = item.get("args", [])
            every = str(item.get("every", "")).strip()
            cron_raw = str(item.get("cron", "")).strip()
            if every and cron_raw:
                fail(
                    f"{where} ({name}): cannot set both 'every' and 'cron';"
                    " choose one schedule form"
                )
            if every and every not in CADENCE_HOURS:
                fail(
                    f"{where} ({name}): every {every!r} is not valid; use one"
                    f" of {', '.join(TASK_CADENCES)}"
                )
            compiled_cron = (
                validate_cron(cron_raw, where=f"{where} ({name})")
                if cron_raw
                else cadence_to_cron(every or "1d", salt=name)
            )
            runners = item.get("runners", list(default_runners))
            pythons = item.get("pythons")
            if pythons is None:
                if default_pythons is None:
                    default_pythons = (gate_pythons(root)[-1],)
                pythons = list(default_pythons)
            for label, values in (("runners", runners), ("pythons", pythons)):
                if not values or not all(values):
                    fail(
                        f"{where} ({name}): {label} must be a non-empty list of strings"
                    )
            found[name] = package.path
            trigger = Trigger(
                name,
                f"{name}.yml",
                ("schedule", "workflow_dispatch"),
                cron=compiled_cron,
                concurrency=ConcurrencySpec(group=name, cancel_in_progress=False),
                periodic_every=every or ("" if cron_raw else "1d"),
                note=(
                    f"The {name} trigger, contributed by {package.path}: the clock"
                    " and a dispatch entry, one call per runner and Python it"
                    " names, with the job token and nothing more."
                ),
                jobs=(
                    Job(
                        name,
                        matrix="declared",
                        runners=tuple(str(r) for r in runners),
                        pythons=tuple(str(v) for v in pythons),
                        token="job",
                    ),
                ),
            )
            entry = Entry(
                name,
                name,
                task,
                tuple(args),
                source=package.path,
                every="2w" if every == "2w" else "",
            )
            contributions.append(Contribution(trigger, entry))
    return tuple(contributions)


@dataclass(frozen=True)
class JobContribution:
    """One job a mounted extension adds to a builtin trigger, with its entries.

    Attributes:
        trigger: The builtin trigger the job joins.
        job: The job, as the trigger would declare it.
        entries: The tasks the job runs, each naming the trigger and the job.
        gates: Whether the trigger's verdict waits for the job.
        extension: The extension that contributed it, for a refusal.
    """

    trigger: str
    job: Job
    entries: tuple[Entry, ...] = ()
    gates: bool = False
    extension: str = ""


@dataclass(frozen=True)
class TriggerContribution:
    """One custom CI trigger an extension contributes."""

    trigger: Trigger
    extension: str = ""


@dataclass(frozen=True)
class HostContribution:
    """Host-keyed steps, permissions, and artifact paths for a CI host."""

    host: CIHostKind
    access: AccessLevel
    permissions: tuple[tuple[str, str], ...] = ()
    steps: tuple[HostStepSpec, ...] = ()
    artifact_paths: tuple[str, ...] = ()
    extension: str = ""


@dataclass(frozen=True)
class _TriggersSnapshot:
    """Opaque snapshot of extension CI registrations and task tree for restore."""

    added: dict[tuple[str, str], JobContribution]
    joined: dict[tuple[str, str, str], JobContribution]
    triggers: dict[str, TriggerContribution]
    credentials: dict[str, tuple[WorkshopCredentialSpec, ...]]
    oidc: dict[str, tuple[OidcAudience, ...]]
    hosts: dict[tuple[str, CIHostKind, AccessLevel], HostContribution]
    tree: Tasks | None


_CONTRIBUTED_JOBS: dict[tuple[str, str], JobContribution] = {}

#: The jobs the extensions joined, by trigger, job and extension: several
#: extensions may join one job.
_JOINED_JOBS: dict[tuple[str, str, str], JobContribution] = {}

#: Custom triggers contributed by mounted extensions, by trigger name.
_CONTRIBUTED_TRIGGERS: dict[str, TriggerContribution] = {}

#: CI credentials declared by extensions, keyed by extension name.
_DECLARED_CREDENTIALS: dict[str, tuple[WorkshopCredentialSpec, ...]] = {}

#: OIDC audiences declared by extensions, keyed by extension name.
_DECLARED_OIDC: dict[str, tuple[OidcAudience, ...]] = {}

#: Host-keyed contributions by (extension, host, access).
_HOST_CONTRIBUTIONS: dict[tuple[str, CIHostKind, AccessLevel], HostContribution] = {}


def _all_declared_triggers(
    *, active: frozenset[str] | None = None
) -> dict[str, Trigger]:
    """Every builtin and extension-contributed trigger by name."""
    by_name = {declared.name: declared for declared in DECLARED}
    for name, item in _CONTRIBUTED_TRIGGERS.items():
        if _extension_active(item.extension, active):
            by_name[name] = item.trigger
    return by_name


def contribute_trigger(trigger: Trigger, *, extension: str) -> None:
    """Register a custom CI trigger *trigger* contributed by *extension*."""
    builtin = {declared.name for declared in DECLARED}
    if trigger.name in builtin:
        fail(
            f"{extension} contributes trigger {trigger.name!r}, which is a builtin"
            " trigger"
        )
    if not TRIGGER_NAME.match(trigger.name):
        fail(
            f"{extension} contributes trigger {trigger.name!r}, which is not a"
            " valid trigger name"
        )
    other = _CONTRIBUTED_TRIGGERS.get(trigger.name)
    if other is not None and other.extension != extension:
        fail(
            f"{extension} contributes trigger {trigger.name!r}, which"
            f" {other.extension} contributed already"
        )
    verify_triggers(
        (*DECLARED, *(item.trigger for item in _CONTRIBUTED_TRIGGERS.values()), trigger)
    )
    _CONTRIBUTED_TRIGGERS[trigger.name] = TriggerContribution(trigger, extension)


def contributed_triggers() -> tuple[TriggerContribution, ...]:
    """All triggers contributed by mounted extensions, in registration order."""
    return tuple(_CONTRIBUTED_TRIGGERS.values())


def register_credentials(extension: str, credentials: Sequence[CredentialSpec]) -> None:
    """Register CI credentials declared by *extension*."""
    if credentials:
        _DECLARED_CREDENTIALS[extension] = tuple(
            cred
            if isinstance(cred, WorkshopCredentialSpec)
            else WorkshopCredentialSpec(
                name=cred.name,
                access=cred.access,
                reads_as=cred.reads_as,
                secret=cred.secret,
                optional=cred.optional,
                doc=cred.doc,
                extension=extension,
            )
            for cred in credentials
        )


def declared_credentials(
    extension: str | None = None,
) -> tuple[WorkshopCredentialSpec, ...]:
    """Credentials declared by *extension*, or all mounted extensions when None."""
    if extension is not None:
        return _DECLARED_CREDENTIALS.get(extension, ())
    return tuple(cred for creds in _DECLARED_CREDENTIALS.values() for cred in creds)


def register_oidc(extension: str, audiences: tuple[OidcAudience, ...]) -> None:
    """Register OIDC audiences declared by *extension* for its ``write`` jobs."""
    if audiences:
        _DECLARED_OIDC[extension] = audiences


def declared_oidc(extension: str | None = None) -> tuple[OidcAudience, ...]:
    """OIDC audiences declared by *extension*, or all extensions when None."""
    if extension is not None:
        return _DECLARED_OIDC.get(extension, ())
    return tuple(aud for audiences in _DECLARED_OIDC.values() for aud in audiences)


def contribute_host(item: HostContribution) -> None:
    """Register a host-keyed contribution for an extension's jobs."""
    if item.access == "minimal":
        _check_untrusted_permissions(
            item.permissions,
            where=f"{item.extension} ({item.host}, access='minimal')",
        )
    _HOST_CONTRIBUTIONS[(item.extension, item.host, item.access)] = item


def host_contribution_for(
    extension: str, host: CIHostKind, access: AccessLevel
) -> HostContribution | None:
    """Host-keyed contribution for *(extension, host, access)*, or None."""
    return _HOST_CONTRIBUTIONS.get((extension, host, access))


def trigger_has_job(trigger: str, name: str, *, exclude_extension: str = "") -> bool:
    """Whether *trigger* (builtin or contributed) has the job *name*."""
    by_name = _all_declared_triggers()
    if trigger not in by_name:
        return False
    lineage = [trigger]
    if by_name[trigger].inherits:
        lineage.append(by_name[trigger].inherits)
    for name_ in lineage:
        if name in {job.name for job in by_name[name_].jobs}:
            return True
        if any(
            item.job.name == name
            and (not exclude_extension or item.extension != exclude_extension)
            for item in contributed_jobs(name_)
        ):
            return True
    return False


def verdict_jobs() -> tuple[tuple[str, str], ...]:
    """Each builtin trigger that declares a verdict job of its own, with the job's name.

    A verdict job runs whatever the jobs it needs did; the judges an
    extension adds join one of these.
    """
    return tuple(
        (trigger.name, job.name)
        for trigger in DECLARED
        for job in trigger.jobs
        if job.always
    )


def judges_refusal(trigger: str, job: str) -> str:
    """Why judges may not join *job* of *trigger*; empty when they may.

    Judges join a trigger's own verdict job alone: they run before it
    collects the run's rows, and a red one stops it before the verdict
    and the stamp.
    """
    known = verdict_jobs()
    if (trigger, job) in known:
        return ""
    listed = ", ".join(f"the {name} trigger's {verdict} job" for name, verdict in known)
    return (
        f"names judges on the {trigger} trigger's {job} job, which is not a verdict"
        f" job a trigger declares; judges join {listed}, before it collects the"
        " run's rows"
    )


def _apply_access_defaults(job: Job, *, extension: str) -> Job:
    """Attach default token/environment and declaring extension's credentials/OIDC."""
    token = job.token
    environment = job.environment
    writes = job.writes
    if token == "none":
        token = ""
        if not job.joins and not job.host_only and not environment:
            if job.access == "write":
                environment = "automation"
            elif job.access == "admin":
                environment = "govern"
    elif not job.joins and not job.host_only:
        if job.access == "write":
            if not token:
                token = "repository"
            if not environment:
                environment = "automation"
            writes = True
        elif job.access == "admin":
            if not token:
                token = "admin"
            if not environment:
                environment = "govern"

    ext_creds = tuple(
        cred for cred in declared_credentials(extension) if cred.access == job.access
    )
    merged_creds = tuple(dict.fromkeys((*job.credentials, *ext_creds)))
    ext_oidc = declared_oidc(extension) if job.access == "write" else ()
    merged_oidc = tuple(dict.fromkeys((*job.oidc_audiences, *ext_oidc)))
    return replace(
        job,
        token=token,
        environment=environment,
        writes=writes,
        credentials=merged_creds,
        oidc_audiences=merged_oidc,
    )


def contribute_job(
    trigger: str,
    job: Job,
    *,
    entries: tuple[Entry, ...] = (),
    gates: bool = False,
    extension: str,
) -> None:
    """Add *job* to *trigger* on behalf of *extension*, or join one."""
    by_name = _all_declared_triggers()
    if trigger not in by_name:
        fail(
            f"{extension} contributes the job {job.name!r} to {trigger!r}, which is"
            f" not a builtin trigger; the triggers are {', '.join(by_name)}"
        )
    target_trigger = by_name[trigger]
    effective_trust = _effective_trust(target_trigger)
    _verify_job_trust(
        trigger,
        job,
        where=f"{extension} {trigger}/{job.name}",
        trust=effective_trust,
    )
    if (
        "pull_request_target" in target_trigger.events
        and not job.joins
        and not job.isolated
    ):
        fail(
            f"{extension} contributes non-isolated job {job.name!r} to"
            f" {trigger!r} which triggers on pull_request_target"
        )
    for entry in entries:
        if entry.trigger != trigger or entry.job != job.name:
            fail(
                f"{extension} contributes the job {job.name!r} to the {trigger} trigger"
                f" with an entry for {entry.trigger}/{entry.job}; an entry names"
                " the job it runs in"
            )
    if any(entry.judges for entry in entries):
        why = judges_refusal(trigger, job.name)
        if why:
            fail(f"{extension} {why}")
    resolved_job = _apply_access_defaults(job, extension=extension)
    _verify_job_trust(
        trigger,
        resolved_job,
        where=f"{extension} {trigger}/{resolved_job.name}",
        trust=effective_trust,
    )
    if resolved_job.joins:
        if not trigger_has_job(trigger, resolved_job.name):
            fail(
                f"{extension} joins the job {resolved_job.name!r} of the {trigger}"
                " trigger, which has no such job"
            )
        if gates:
            fail(
                f"{extension} joins the job {resolved_job.name!r} of the {trigger}"
                " trigger and gates; a join adds entries and plumbing, and the"
                " verdict's needs stay the job's own"
            )
        _JOINED_JOBS[(trigger, resolved_job.name, extension)] = JobContribution(
            trigger, resolved_job, tuple(entries), False, extension
        )
        return
    declared_names = [declared.name for declared in target_trigger.jobs]
    if resolved_job.name in declared_names:
        fail(
            f"{extension} contributes the job {resolved_job.name!r} to the"
            f" {trigger} trigger, which declares it already"
        )
    other = _CONTRIBUTED_JOBS.get((trigger, resolved_job.name))
    if other is not None and other.extension != extension:
        fail(
            f"{extension} contributes the job {resolved_job.name!r} to the"
            f" {trigger} trigger, which {other.extension} contributed already"
        )
    _CONTRIBUTED_JOBS[(trigger, resolved_job.name)] = JobContribution(
        trigger, resolved_job, tuple(entries), gates, extension
    )


def snapshot(*, initial: bool = False) -> _TriggersSnapshot:
    """Snapshot all extension CI registrations and the kept task tree for restore."""
    if initial:
        return _TriggersSnapshot({}, {}, {}, {}, {}, {}, None)
    return _TriggersSnapshot(
        dict(_CONTRIBUTED_JOBS),
        dict(_JOINED_JOBS),
        dict(_CONTRIBUTED_TRIGGERS),
        dict(_DECLARED_CREDENTIALS),
        dict(_DECLARED_OIDC),
        dict(_HOST_CONTRIBUTIONS),
        MOUNTED,
    )


def restore(state: _TriggersSnapshot) -> None:
    """Restore extension CI registrations and the kept task tree to *state*."""
    global MOUNTED
    _CONTRIBUTED_JOBS.clear()
    _CONTRIBUTED_JOBS.update(state.added)
    _JOINED_JOBS.clear()
    _JOINED_JOBS.update(state.joined)
    _CONTRIBUTED_TRIGGERS.clear()
    _CONTRIBUTED_TRIGGERS.update(state.triggers)
    _DECLARED_CREDENTIALS.clear()
    _DECLARED_CREDENTIALS.update(state.credentials)
    _DECLARED_OIDC.clear()
    _DECLARED_OIDC.update(state.oidc)
    _HOST_CONTRIBUTIONS.clear()
    _HOST_CONTRIBUTIONS.update(state.hosts)
    MOUNTED = state.tree


def _active_extensions_for_root(root: Path | None) -> frozenset[str] | None:
    """Installed extensions active for a locked workspace *root*, or ``None``."""
    if (
        root is None
        or not (root / "workshop.toml").is_file()
        or not (root / "uv.lock").is_file()
    ):
        return None
    from livery.workshop._composition import extension_set
    from livery.workshop._contract import read_contract
    from livery.workshop._extensions import root_set
    from livery.workshop._packages import discover_packages

    try:
        ws = read_contract(root).get("workspace")
        if not isinstance(ws, dict) or "extensions" not in ws:
            return None
        active: set[str] = set(root_set(root))
    except Exception:
        return None
    with contextlib.suppress(Exception):
        for pkg in discover_packages(root):
            active.update(extension_set(pkg))
    for item in _CONTRIBUTED_JOBS.values():
        if (
            item.extension
            and item.job.isolated
            and not item.job.isolated.startswith("livery.extensions.")
        ):
            active.add(item.extension)
    return frozenset(active)


def _extension_active(extension: str, active: frozenset[str] | None) -> bool:
    """Whether *extension* is active for the target workspace."""
    if active is None or not extension or extension == "livery.workshop":
        return True
    if extension in active:
        return True
    from livery.workshop._extensions import installed_declaration

    return installed_declaration(extension) is None


def contributed_jobs(
    trigger: str, *, active: frozenset[str] | None = None
) -> tuple[JobContribution, ...]:
    """The jobs the extensions contributed to *trigger*, in contribution order."""
    return tuple(
        item
        for item in _CONTRIBUTED_JOBS.values()
        if item.trigger == trigger and _extension_active(item.extension, active)
    )


def joined_jobs(
    trigger: str, *, active: frozenset[str] | None = None
) -> tuple[JobContribution, ...]:
    """The joins the extensions made to *trigger*'s jobs, in contribution order."""
    return tuple(
        item
        for item in _JOINED_JOBS.values()
        if item.trigger == trigger and _extension_active(item.extension, active)
    )


def contributor_of(trigger: str, job: str) -> str:
    """The extension that contributed *job* to *trigger*; the base for its own jobs."""
    item = _CONTRIBUTED_JOBS.get((trigger, job))
    return item.extension if item is not None else "livery.workshop"


def verdict_needs(
    trigger: str, *, active: frozenset[str] | None = None
) -> tuple[str, ...]:
    """What *trigger*'s verdict waits for: its declared needs, then the gating jobs."""
    declared = _all_declared_triggers(active=active)
    verdict = next((job for job in declared[trigger].jobs if job.always), None)
    needs = tuple(verdict.needs) if verdict is not None else ()
    return needs + tuple(
        item.job.name for item in contributed_jobs(trigger, active=active) if item.gates
    )


def composed_triggers(root: Path | None = None) -> tuple[Trigger, ...]:
    """The builtin and extension-contributed triggers with contributed jobs in place."""
    active = _active_extensions_for_root(root)
    composed: list[Trigger] = []
    base_triggers = (
        *DECLARED,
        *(
            item.trigger
            for item in _CONTRIBUTED_TRIGGERS.values()
            if _extension_active(item.extension, active)
        ),
    )
    for trigger in base_triggers:
        added = [item.job for item in contributed_jobs(trigger.name, active=active)]
        joined = [item.job for item in joined_jobs(trigger.name, active=active)]
        if not added and not joined:
            composed.append(trigger)
            continue
        jobs = [
            _waiting(
                replace(job, needs=verdict_needs(trigger.name, active=active))
                if job.always
                else job,
                joined,
            )
            for job in trigger.jobs
        ]
        for job in added:
            needing = [i for i, other in enumerate(jobs) if job.name in other.needs]
            verdict = [i for i, other in enumerate(jobs) if other.always]
            jobs.insert((needing or verdict or [len(jobs)])[0], _waiting(job, joined))
        # A join renders as no job: it rides the trigger's jobs so every
        # reader of what a job installs, deploys and publishes sees it.
        jobs.extend(joined)
        composed.append(replace(trigger, jobs=tuple(jobs)))
    return tuple(composed)


def _waiting(job: Job, joins: Sequence[Job]) -> Job:
    """*job* with needs and isolated-with extras of matching joins added."""
    matching = [join for join in joins if join.name == job.name]
    if not matching:
        return job
    extra_needs = tuple(
        dict.fromkeys((*job.needs, *(need for join in matching for need in join.needs)))
    )
    extra_with = tuple(
        dict.fromkeys(
            (
                *job.isolated_with,
                *(pkg for join in matching for pkg in join.isolated_with),
            )
        )
    )
    if extra_needs == job.needs and extra_with == job.isolated_with:
        return job
    return replace(job, needs=extra_needs, isolated_with=extra_with)


def _apply_periodic_policy(
    root: Path, builtin: tuple[Trigger, ...]
) -> tuple[Trigger, ...]:
    """Apply ``[ci] audit-every`` and ``[ci] maintenance-every`` to builtin triggers."""
    if not (root / "workshop.toml").is_file():
        return builtin
    a_every = audit_every(root)
    m_every = maintenance_every(root)
    out: list[Trigger] = []
    for trigger in builtin:
        if trigger.name == "audit":
            if a_every == "off":
                continue
            out.append(
                replace(
                    trigger,
                    cron=cadence_to_cron(a_every, salt="audit"),
                    periodic_every=a_every,
                )
            )
            continue
        if trigger.name == "maintenance":
            if m_every == "off":
                continue
            out.append(
                replace(
                    trigger,
                    cron=cadence_to_cron(m_every, salt="maintenance"),
                    periodic_every=m_every,
                )
            )
            continue
        out.append(trigger)
    return tuple(out)


def triggers(root: Path | None) -> tuple[Trigger, ...]:
    """Every trigger *root* has: builtin, extension, standalone tasks, and packages."""
    builtin = composed_triggers(root)
    if root is None:
        verify_triggers(builtin)
        return builtin
    configured = _apply_periodic_policy(root, builtin)
    standalone, _ = _standalone_task_triggers(root, configured)
    pkg_triggers = tuple(item.trigger for item in contributed(root))
    everything = configured + standalone + pkg_triggers
    verify_triggers(everything)
    return everything


def _package_has_tree_build(package: Any) -> bool:
    """Whether *package* declares any tree-side (``isolated = false``) build step."""
    if not package.extensions:
        return False
    from livery.workshop._composition import extension_set
    from livery.workshop._extensions import installed_declaration
    from livery.workshop._phases import phase_steps

    return any(
        not step.isolated
        for step in phase_steps("build", extension_set(package), installed_declaration)
    )


def _destination_build_slug(path_key: str, used: set[str]) -> str:
    """Stable CI slug for a synthesized destination workflow or job."""
    base = (
        re.sub(r"[^a-z0-9]+", "-", path_key.rsplit("/", 1)[-1].lower()).strip("-")
        or "target"
    )
    candidate = (
        base
        if base not in used
        else (re.sub(r"[^a-z0-9]+", "-", path_key.lower()).strip("-") or "target")
    )
    if candidate in used:
        suffix = 2
        while f"{candidate}-{suffix}" in used:
            suffix += 1
        candidate = f"{candidate}-{suffix}"
    used.add(candidate)
    return candidate


def _owner_buildable_package(root: Path, norm_path: str) -> str:
    """Return the package path owning *norm_path* if that package has a tree build."""
    from livery.workshop._packages import (
        discover_packages,
        is_sparse_checkout,
        package_roots,
    )

    if not (
        any((root / pkg_root).is_dir() for pkg_root in package_roots(root))
        or is_sparse_checkout(root)
    ):
        return ""
    try:
        packages = discover_packages(root)
    except ValueError:
        return ""
    buildable = sorted(
        (pkg for pkg in packages if _package_has_tree_build(pkg)),
        key=lambda pkg: (-len(pkg.path), pkg.path),
    )
    owner = next(
        (pkg for pkg in buildable if norm_path.startswith(f"{pkg.path}/")),
        None,
    )
    return owner.path if owner is not None else ""


def _resolve_provider_credentials(
    spec: Any, all_creds: Sequence[CredentialSpec]
) -> tuple[CredentialSpec, ...]:
    """Resolve `CredentialSpec` tuples for a destination provider."""
    matched: list[CredentialSpec] = []
    seen_vars: set[str] = set()
    for cname in spec.credentials:
        hit = next(
            (
                c
                for c in all_creds
                if c.name == cname or c.reads_as == cname or c.secret == cname
            ),
            None,
        )
        if hit is not None:
            if hit.env_var not in seen_vars:
                matched.append(hit)
                seen_vars.add(hit.env_var)
        elif cname not in seen_vars:
            matched.append(
                WorkshopCredentialSpec(
                    name=cname.lower(),
                    access="write",
                    reads_as=cname,
                    secret=cname,
                    extension=spec.extension,
                )
            )
            seen_vars.add(cname)
    return tuple(matched)


def _destination_triggers_and_entries(
    root: Path,
) -> tuple[tuple[Trigger, ...], tuple[Entry, ...]]:
    """Synthesize per-target ``Build -> Publish`` workflows from destinations."""
    from livery.workshop._contract import is_unjudged, load_contract
    from livery.workshop._destinations import resolve_destinations

    if is_unjudged():
        return (), ()
    contract_path = root / "workshop.toml"
    if not contract_path.is_file():
        return (), ()
    contract = load_contract(contract_path)
    resolved = resolve_destinations(root)
    active = [item for item in resolved if item.mode != "skipped"]
    if not active:
        return (), ()

    pages_targets = [
        item
        for item in active
        if item.mode == "normal"
        and item.provider_spec is not None
        and (
            getattr(item.provider_spec, "host_native", "") == "pages"
            or item.effective_provider == "pages"
        )
    ]
    if len(pages_targets) > 1:
        names = ", ".join(item.name for item in pages_targets)
        fail(
            f"multiple active host-native pages destinations declared ({names});"
            " GitHub Pages and GitLab Pages support at most one site per repository"
        )

    all_creds = declared_credentials()
    docs_contrib = next(
        (
            item.job
            for item in contributed_jobs("pull-request")
            if item.job.name == "docs"
        ),
        None,
    )
    if docs_contrib is None:
        from livery.workshop._contract_keys import listed_extensions
        from livery.workshop._extensions import installed_declaration

        if "docs" in listed_extensions(contract):
            docs_decl = installed_declaration("docs")
            if docs_decl is not None:
                docs_contrib = next(
                    (
                        item.job
                        for item in docs_decl.additions.jobs
                        if item.trigger == "pull-request" and item.job.name == "docs"
                    ),
                    None,
                )

    dest_triggers: list[Trigger] = []
    dest_entries: list[Entry] = []
    used_slugs: set[str] = set()

    for item in active:
        spec = item.provider_spec
        host_native = spec.host_native if spec is not None else ""
        is_pages = item.mode == "normal" and (
            host_native == "pages" or item.effective_provider == "pages"
        )
        norm_path = item.path.strip().replace("\\", "/").strip("/")
        build_task = item.build_task.strip()

        if is_pages:
            trig_name = "pages"
            used_slugs.add("pages")
            group_opt = str((item.options or {}).get("concurrency-group") or "").strip()
            concurrency_group = group_opt or "pages"
        else:
            slug = _destination_build_slug(item.name, used_slugs)
            trig_name = f"deploy-{slug}"
            concurrency_group = trig_name

        workflow_name = f"{trig_name}.yml"
        is_scheduled = item.trigger == "scheduled"
        events: tuple[str, ...] = (
            ("schedule", "workflow_dispatch")
            if is_scheduled
            else ("push", "workflow_dispatch")
        )
        cron = cadence_to_cron("1d", salt=trig_name) if is_scheduled else ""

        jobs: list[Job] = []
        artifact_name = ""
        build_needs: tuple[str, ...] = ()

        is_docs_build = build_task == "docs.build" or (
            not build_task and norm_path == "site" and docs_contrib is not None
        )
        effective_build_task = build_task or ("docs.build" if is_docs_build else "")

        if effective_build_task and norm_path:
            artifact_name = f"dest-{trig_name}"
            build_needs = ("build",)
            jobs.append(
                Job(
                    "build",
                    access="minimal",
                    fetch="tags" if is_docs_build else "",
                    installs=docs_contrib.installs
                    if is_docs_build and docs_contrib
                    else None,
                    cache_dir=docs_contrib.cache_dir
                    if is_docs_build and docs_contrib
                    else "",
                    publishes=artifact_name,
                    paths=(norm_path,),
                    retention_days=1,
                    step=f"Build {item.name}",
                    note=f"Build {norm_path} for destination target {item.name}.",
                )
            )
            dest_entries.append(
                Entry(
                    trig_name,
                    "build",
                    effective_build_task,
                    source="livery.workshop",
                )
            )
        elif norm_path:
            owner_pkg = _owner_buildable_package(root, norm_path)
            if owner_pkg:
                artifact_name = f"dest-{trig_name}"
                build_needs = ("build",)
                jobs.append(
                    Job(
                        "build",
                        access="minimal",
                        publishes=artifact_name,
                        paths=(norm_path,),
                        retention_days=1,
                        step=f"Build {item.name}",
                        note=f"Build {owner_pkg} for destination target {item.name}.",
                    )
                )
                dest_entries.append(
                    Entry(
                        trig_name,
                        "build",
                        "build",
                        args=(owner_pkg,),
                        source="livery.workshop",
                    )
                )

        if item.mode == "local":
            jobs.append(
                Job(
                    "deploy",
                    needs=build_needs,
                    access="minimal",
                    deploy=True,
                    collects=artifact_name,
                    step=f"Deploy {item.name}",
                    note=(
                        f"Deploy destination target {item.name} through local provider."
                    ),
                )
            )
            dest_entries.append(
                Entry(
                    trig_name,
                    "deploy",
                    "deploy",
                    args=(f"--target={item.name}",),
                    source="livery.workshop",
                )
            )
        elif is_pages:
            pages_hosts = cast(
                "tuple[CIHostKind, ...]",
                tuple(item.hosts) if item.hosts else ("github-actions", "gitlab-ci"),
            )
            jobs.append(
                Job(
                    "deploy",
                    needs=build_needs,
                    access="write",
                    token="none",
                    deploy=True,
                    host_only=True,
                    collects=artifact_name,
                    environment=item.environment or "github-pages",
                    only_hosts=pages_hosts,
                    step=f"Deploy {item.name} to Pages",
                    note=f"Deploy {norm_path} via host-native Pages.",
                )
            )
        elif spec is not None and spec.isolated:
            creds = _resolve_provider_credentials(spec, all_creds)
            iso_args = (*spec.isolated_args, f"--target={item.name}")
            jobs.append(
                Job(
                    "publish",
                    needs=build_needs,
                    access="write",
                    token="none",
                    deploy=True,
                    collects=artifact_name,
                    environment=item.environment,
                    isolated=spec.isolated,
                    isolated_package=spec.isolated_package,
                    isolated_args=iso_args,
                    credentials=creds,
                    vars=spec.vars,
                    step=f"Publish {item.name}",
                    note=f"Publish {item.name} via {spec.name} in Tier 1 isolation.",
                )
            )
        else:
            creds = (
                _resolve_provider_credentials(spec, all_creds)
                if spec is not None
                else ()
            )
            jobs.append(
                Job(
                    "deploy",
                    needs=build_needs,
                    access="write",
                    token="none",
                    deploy=True,
                    collects=artifact_name,
                    environment=item.environment,
                    credentials=creds,
                    vars=spec.vars if spec is not None else (),
                    step=f"Deploy {item.name}",
                    note=f"Deploy destination target {item.name}.",
                )
            )
            dest_entries.append(
                Entry(
                    trig_name,
                    "deploy",
                    "deploy",
                    args=(f"--target={item.name}",),
                    source="livery.workshop",
                )
            )

        dest_triggers.append(
            Trigger(
                trig_name,
                workflow_name,
                events,
                jobs=tuple(jobs),
                cron=cron,
                concurrency=ConcurrencySpec(
                    group=concurrency_group, cancel_in_progress=False
                ),
                hosts=cast("tuple[CIHostKind, ...]", tuple(item.hosts)),
                destination_name=item.name,
                pages_path=norm_path if is_pages else "",
                periodic_every="1d" if is_scheduled else "",
                note=(
                    f"Build and deploy destination target {item.name}"
                    + (f" ({norm_path})" if norm_path else "")
                    + "."
                ),
            )
        )

    return tuple(dest_triggers), tuple(dest_entries)


def emitted_triggers(root: Path) -> tuple[Trigger, ...]:
    """`triggers`, plus derived jobs from ``[[ci.tasks]]`` and destination workflows."""
    everything = triggers(root)
    entries, derived_jobs = _resolve_declared_tasks(root, everything)
    dest_triggers, _ = _destination_triggers_and_entries(root)
    out: list[Trigger] = []
    for trigger in everything:
        names = {job.name for job in trigger.jobs} | {trigger.name}
        names |= {job.name for job in inherited_jobs(trigger, everything)}
        model = trigger.jobs[0] if trigger.jobs else Job(trigger.name)
        added: list[Job] = []
        for derived in derived_jobs.get(trigger.name, ()):
            if derived.name not in names:
                names.add(derived.name)
                added.append(derived)
        for entry in entries:
            if entry.trigger != trigger.name or entry.job in names:
                continue
            names.add(entry.job)
            added.append(
                Job(
                    entry.job,
                    fetch=model.fetch,
                    access=entry.access,
                    token=model.token,
                    writes=model.writes,
                    note=(
                        f"The {entry.job} job: the [[ci.tasks]] entries"
                        " that name it, on one runner."
                    ),
                )
            )
        out.append(replace(trigger, jobs=(*trigger.jobs, *added)) if added else trigger)
    existing_names = {t.name for t in out}
    for dtrig in dest_triggers:
        if dtrig.name not in existing_names:
            out.append(dtrig)
            existing_names.add(dtrig.name)
    return tuple(out)


def inherited_jobs(
    trigger: Trigger, everything: tuple[Trigger, ...]
) -> tuple[Job, ...]:
    """The jobs *trigger* runs before its own, from the trigger it inherits."""
    if not trigger.inherits:
        return ()
    return next(other for other in everything if other.name == trigger.inherits).jobs


def trigger_by_name(root: Path | None) -> dict[str, Trigger]:
    """All emitted triggers (builtin, standalone tasks, packages, dests), by name."""
    source = emitted_triggers(root) if root is not None else triggers(None)
    return {trigger.name: trigger for trigger in source}


def jobs_reading(root: Path, path: str) -> tuple[str, ...]:
    """The jobs whose declared inputs read *path*, each ``<trigger>/<job>``."""
    from livery.workshop._influence import reads

    return tuple(
        f"{trigger.name}/{job.name}"
        for trigger in triggers(root)
        for job in trigger.jobs
        if job.inputs is not None and reads(job.inputs, root, path)
    )


def unread_by_the_job(root: Path, trigger: str, job: str) -> str:
    """The line that skips *job* of *trigger* when nothing it reads changed, or empty.

    Only a job that declares ``inputs`` skips, and only on a pull
    request's run in a workspace declaring ``[ci] affected-legs``, the
    terms the check legs narrow on: a push, a dispatch, the clock and a
    person's own run always run every entry. The changes are the run's
    own ([livery.workshop.ci_changes][]), read the way the check legs
    read them, and the inputs select as a step's do, so a change to
    the sources of the extension that contributed the job runs it.
    """
    from livery.workshop._extensions import extension_provider
    from livery.workshop._influence import select
    from livery.workshop._packages import (
        discover_packages,
        is_sparse_checkout,
        package_roots,
    )
    from livery.workshop._quality import ci_changes

    declared = next(
        (item for item in trigger_by_name(root)[trigger].jobs if item.name == job), None
    )
    if declared is None or declared.inputs is None:
        return ""
    changes = ci_changes(root)
    if changes is None:
        return ""
    has_pkg_dirs = any((root / pkg_root).is_dir() for pkg_root in package_roots(root))
    packages = (
        discover_packages(root) if (has_pkg_dirs or is_sparse_checkout(root)) else ()
    )
    provider = extension_provider(contributor_of(trigger, job), packages)
    if select(declared.inputs, changes, provider=provider).runs:
        return ""
    return (
        f"  {trigger}/{job}: nothing the job reads changed in this run"
        f" ({len(changes.paths)} path(s) changed); its entries are skipped"
    )


def job_installs(
    root: Path, everything: tuple[Trigger, ...] | None = None
) -> dict[tuple[str, str], tuple[str, ...]]:
    """What each job installs before it enters, by its trigger and its name.

    Only a job that names an ``installs`` function has an entry. Its
    packages are sorted and named once, so the rendered file is the
    same on every run. *everything* is the points to read; *root*'s
    when absent.
    """
    everything = everything if everything is not None else triggers(root)
    return {
        (trigger.name, job.name): tuple(sorted(set(job.installs(root))))
        for trigger in everything
        for job in trigger.jobs
        if job.installs is not None
    }


def job_runners(
    root: Path, everything: tuple[Trigger, ...] | None = None
) -> dict[tuple[str, str], tuple[str, ...]]:
    """The runner labels each job's ``labels`` function names, by trigger and job.

    Only a job that names a ``labels`` function has an entry: the
    labels the function names for *root*, in its order and each once,
    so the rendered file is the same on every run. An empty entry is a
    ``runners`` job this workspace renders no job for. *everything* is
    the points to read; *root*'s when absent.
    """
    everything = everything if everything is not None else triggers(root)
    return {
        (trigger.name, job.name): tuple(dict.fromkeys(job.labels(root)))
        for trigger in everything
        for job in trigger.jobs
        if job.labels is not None
    }


def events_of(root: Path | None, trigger: str) -> tuple[str, ...]:
    """The events that start *trigger*'s runs; refuses a name that is not a trigger."""
    by_name = trigger_by_name(root)
    if trigger not in by_name:
        fail(f"{trigger!r} is not a trigger; the triggers are {', '.join(by_name)}")
    return by_name[trigger].events


def dispatchable(root: Path | None) -> tuple[str, ...]:
    """Triggers a person starts by hand: dispatch entry and no required ref input."""
    source = emitted_triggers(root) if root is not None else triggers(None)
    return tuple(
        trigger.name
        for trigger in source
        if "workflow_dispatch" in trigger.events
        and not trigger.ref_input
        and not any(item.required for item in trigger.inputs)
    )


#: The events that trigger each trigger's runs, in the forges' words.
EVENTS = {trigger.name: trigger.events for trigger in DECLARED}

#: The builtin triggers a person starts by hand through ``ci.dispatch``.
DISPATCHABLE = tuple(
    trigger.name
    for trigger in DECLARED
    if "workflow_dispatch" in trigger.events
    and not trigger.ref_input
    and not any(item.required for item in trigger.inputs)
)

#: A trigger whose jobs include another trigger's: the merge trigger runs
#: the gate's jobs and its own.
INHERITS = {trigger.name: trigger.inherits for trigger in DECLARED if trigger.inherits}


def _tracing(root: Path) -> bool:
    """Whether the jobs run profiled, for their timing rows (``[ci] timing``)."""
    from livery.workshop._traces import policy

    kept, _why = policy(root)
    return kept.timing


def _pushing(root: Path) -> bool:
    """Whether a job pushes its trace to the trace refs (``[ci] profile``)."""
    from livery.workshop._traces import policy

    kept, _why = policy(root)
    return kept.profile


def profile_box() -> AbstractContextManager[Path]:
    """The job's drop box, where every entry leaves its own timeline.

    The plugin owns the directory and its sweeping; this names it to the
    entries through the environment the runner already builds for them,
    which is why nothing here writes this process's own.
    """
    from livery.footman.profile import box

    return box()


def _push_about(root: Path) -> None:
    """Record the commit this run ran on, where the forge files it elsewhere.

    A line and never a verdict, like the trace beside it. Written per
    job because any job of the run can write it and the write merges;
    a run whose own head is the commit it checked out writes nothing.
    """
    from livery.workshop._traces import about

    try:
        line = about(root)
    except Exception as error:
        line = f"profile: what this run ran on was not recorded ({error})"
    if line:
        print(f"  {line}")


def _job_declaration(root: Path, trigger: str, job: str) -> Job | None:
    """The non-join `Job` declaration for *job* at *trigger* or its inherited one."""
    everything = (
        emitted_triggers(root) if (root / "workshop.toml").is_file() else triggers(None)
    )
    by_name = {item.name: item for item in everything}
    target = by_name.get(trigger)
    if target is None:
        return None
    for candidate in (*target.jobs, *inherited_jobs(target, everything)):
        if not candidate.joins and candidate.name == job:
            return candidate
    return None


def _spool_job(
    root: Path,
    drop: Path,
    *,
    job: str,
    leg: str,
    target_dir: Path | None = None,
) -> None:
    """Write a read-only job's trace to ``.workshop/run-legs/_traces/`` or target."""
    from livery.footman.profile import as_trace, swept
    from livery.workshop._traces import spool

    try:
        events, origin = swept(drop)
        if not events:
            return
        written = drop.parent / f"{drop.name}.json"
        written.write_text(as_trace(events, origin=origin), encoding="utf-8")
        line = spool(root, written, job=job, leg=leg, target_dir=target_dir)
        written.unlink(missing_ok=True)
    except Exception as error:
        line = f"profile: the job's trace was not spooled ({error})"
    if line:
        print(f"  {line}")


def _push_spooled(root: Path, drop: Path | None, *, job: str, leg: str) -> None:
    """Push spooled leg/plan traces and this job's own trace in one batch."""
    from livery.footman.profile import as_trace, swept
    from livery.workshop._traces import plan_spool_dir, push, push_spooled, spool_dir

    written: Path | None = None
    try:
        if drop is not None:
            events, origin = swept(drop)
            if events:
                written = drop.parent / f"{drop.name}.json"
                written.write_text(as_trace(events, origin=origin), encoding="utf-8")
        has_spooled = any(
            base.is_dir() and any(entry.is_dir() for entry in base.iterdir())
            for base in (spool_dir(root), plan_spool_dir(root))
        )
        if has_spooled:
            line = push_spooled(root, own_trace=written, own_job=job, own_leg=leg)
        elif written is not None:
            line = push(root, written, job=job, leg=leg)
        else:
            line = ""
    except Exception as error:
        line = f"profile: the run's traces were not kept ({error})"
    finally:
        if written is not None:
            written.unlink(missing_ok=True)
    if line:
        print(f"  {line}")


def _push_job(root: Path, drop: Path, *, job: str, leg: str) -> None:
    """Write the job's own trace from what its entries left, and push it.

    *leg* is the label this job gave the entries it spawned. This
    process is not one of them, so its own environment never carried
    the label and the push has to be told.

    Every line is printed and none is a verdict: a job's timeline is
    something noticed about the work, never part of deciding it.
    """
    from livery.footman.profile import as_trace, swept
    from livery.workshop._traces import push

    try:
        events, origin = swept(drop)
        if not events:
            return
        written = drop.parent / f"{drop.name}.json"
        written.write_text(as_trace(events, origin=origin), encoding="utf-8")
        line = push(root, written, job=job, leg=leg)
        written.unlink(missing_ok=True)
    except Exception as error:
        line = f"profile: the job's trace was not kept ({error})"
    if line:
        print(f"  {line}")


def trace_file(task: str) -> str:
    """The file an entry's own trace is written to, named after the task.

    One file per entry rather than one per job: the leg's timing row reads
    the gate's own file, and a person reading a runner's working directory
    can tell which entry a trace belongs to.
    """
    from livery.git import slug

    return f"fm-profile-{slug(task)}.json"


#: The gate's own trace, which the leg's timing row reads.
TRACE = trace_file("check")


@dataclass(frozen=True)
class Entry:
    """One scheduled task: at which trigger and job, which task, which arguments.

    Attributes:
        trigger: One of `TRIGGERS`.
        job: The job of the trigger the entry runs in.
        task: The task's dotted address, as the workspace mounts it.
        args: The arguments, each formatted with the run's facts:
            ``{display}`` the job's display name, ``{label}`` the
            leg's label, ``{os}`` and ``{python}`` the matrix values,
            ``{shard}`` the leg's shard spelled ``<i>of<n>`` (``1of1``
            on a leg that is not split), and each of the trigger's
            dispatch inputs by name (``{ref}`` on the release), empty
            when the run was not dispatched with it.
        source: Where the entry was declared.
        every: The cadence, ``""`` for every run of the trigger, ``1w``
            for one run a week, ``2w`` for one run every two weeks;
            a run on any other day skips the entry and names the day
            it runs next.
        if_changed: Whether the entry runs only when the ref's head has
            moved since the trigger last reached a verdict there, green or
            red; false when absent. A dispatch by hand runs regardless.
        once: Whether the entry runs on a matrix job's first leg alone,
            the first runner and the first Python, and on that leg's
            first shard alone; every leg and shard otherwise.
        sharded: Whether the entry takes the leg's shard,
            ``--shard=<i>of<n>`` after its arguments, when the leg
            runs as one of several shards; on a leg that runs as one
            shard of one the entry takes nothing more.
        last: Whether the entry runs after every entry an extension
            adds to the job, the janitor's shape; the added entries go
            before the first such entry.
        judges: Whether the entry judges the run before the verdict:
            a judge an extension adds to a trigger's verdict job runs
            before the job collects the run's rows, and a red one stops
            the job there, as a red builtin entry does.
    """

    trigger: str
    job: str
    task: str
    args: tuple[str, ...] = ()
    source: str = "builtin"
    every: str = ""
    if_changed: bool = False
    once: bool = False
    last: bool = False
    judges: bool = False
    sharded: bool = False
    access: AccessLevel = "minimal"
    runners: tuple[str, ...] = ()
    pythons: tuple[str, ...] = ()
    environment: str = ""
    isolated: str = ""
    isolated_args: tuple[str, ...] = ()
    isolated_package: str = ""
    isolated_with: tuple[str, ...] = ()


#: The cadences an entry may declare, in hours.
CADENCES = CADENCE_HOURS

#: The verdicts that count as a finished run for ``if-changed``.
VERDICTS = frozenset({"green", "red"})

today: Callable[[], date] = date.today
"""The day a run judges a cadence on, UTC as the runners keep it.

A variable, not a function, so a test fixes the day instead of
waiting for a Monday.
"""


def due(every: str, on: date) -> tuple[bool, date]:
    """Whether a cadence runs on *on*, and the day it runs next.

    Sub-weekly cadences (``1h``, ``6h``, ``12h``, ``1d``, ``3d``) are
    scheduled directly by cron and always due on their run day. A weekly
    entry runs on Mondays; a two-weekly entry on the Monday of an even
    ISO week.
    """
    if not every or every in ("1h", "6h", "12h", "1d", "3d"):
        return True, on
    monday = on - timedelta(days=on.weekday())
    if every == "1w":
        return on == monday, (monday if on == monday else monday + timedelta(days=7))
    even = monday.isocalendar().week % 2 == 0
    if on == monday and even:
        return True, on
    following = monday + timedelta(days=7)
    if following.isocalendar().week % 2 != 0:
        following += timedelta(days=7)
    return False, following


def _row_matches_trigger(data: Mapping[str, Any], trigger: str) -> bool:
    """Whether a metrics row *data* belongs to *trigger*."""
    row_trigger = str(data.get("trigger") or "")
    if row_trigger:
        return row_trigger == trigger
    jobs = data.get("jobs")
    if isinstance(jobs, Mapping):
        return any(
            name == trigger
            or name.startswith((f"{trigger} (", f"{trigger}: ["))
            or name.startswith("suite")
            for name in jobs
        )
    return False


def _matching_verdict(
    rows: Sequence[Row],
    *,
    trigger: str,
    ref: str,
    exclude_run: str,
) -> tuple[str, str, str]:
    """Return ``(sha, verdict, run_id)`` for the newest matching finished row."""
    for row in rows:
        data = row.data
        if exclude_run and str(data.get("run") or "") == exclude_run:
            continue
        if not _row_matches_trigger(data, trigger):
            continue
        row_ref = str(data.get("ref") or "")
        if ref and row_ref and row_ref != ref:
            continue
        verdict = str(data.get("verdict") or "")
        if verdict not in VERDICTS:
            continue
        return (
            str(data.get("sha") or ""),
            verdict,
            str(data.get("run") or ""),
        )
    return "", "", ""


def last_verdict_sha(
    root: Path,
    *,
    trigger: str,
    ref: str = "",
    rows: Sequence[Row] | None = None,
    exclude_run: str = "",
) -> tuple[str, str, str]:
    """The commit SHA, verdict and run id of *trigger*'s latest finished row on *ref*.

    A finished row carries ``verdict`` in `VERDICTS` (``green`` or ``red``).
    A cancelled or incomplete row has no verdict and is skipped. Rows matching
    *exclude_run* are skipped so a job or rerun never reads its own run's row.
    Reads only the newest metrics tail via ``only=`` batches before falling back
    to older rows if no match is in the recent window. Returns ``("", "", "")``
    when no finished row exists or the store cannot be read.
    """
    from livery import git
    from livery.workshop._metrics import SERIES as METRICS
    from livery.workshop._metrics import read_tail_window

    if rows is None:
        try:
            found = read_tail_window(
                state_store(root),
                batch_sizes=(50, 150),
                series=METRICS,
                done=lambda seen: bool(
                    _matching_verdict(
                        seen,
                        trigger=trigger,
                        ref=ref,
                        exclude_run=exclude_run,
                    )[1]
                ),
                fall_back_to_all=True,
            )
        except git.GitError:
            return "", "", ""
        if found.failed:
            return "", "", ""
        rows = found.rows
    return _matching_verdict(rows, trigger=trigger, ref=ref, exclude_run=exclude_run)


def _safe_head_sha(root: Path) -> str:
    """HEAD's commit SHA, or ``""`` outside a git checkout."""
    from livery import git

    try:
        return git.head_sha(root)
    except git.GitError:
        return ""


def entry_due(
    root: Path,
    entry: Entry,
    *,
    trigger: str,
    on: date | None = None,
    run: RunContext | None = None,
    head_sha: str | None = None,
    last_verdict: tuple[str, str, str] | None = None,
) -> tuple[bool, str]:
    """Whether *entry* is due to run now, and the reason when skipped.

    A dispatch by hand (``workflow_dispatch``) is always due. Otherwise
    ``every`` checks the day (`due`) and ``if_changed`` checks whether
    ``HEAD`` has moved since *trigger* last reached a verdict (`VERDICTS`)
    on the run's ref.
    """
    if run is not None and run.event == "workflow_dispatch":
        return True, ""
    if entry.every:
        is_due, when = due(entry.every, on or today())
        if not is_due:
            return (
                False,
                f"runs every {entry.every}; next on {when:%Y-%m-%d}, skipped",
            )
    if entry.if_changed:
        sha = _safe_head_sha(root) if head_sha is None else head_sha
        if sha:
            if last_verdict is None:
                ref = run.ref if run is not None else ""
                exclude_run = run.run_id if run is not None else ""
                last_verdict = last_verdict_sha(
                    root, trigger=trigger, ref=ref, exclude_run=exclude_run
                )
            last_sha, verdict, run_id = last_verdict
            if last_sha and last_sha == sha:
                return (
                    False,
                    f"head {sha[:12]} has not moved since run {run_id}"
                    f" ({verdict}); skipped",
                )
    return True, ""


def periodic_stamps_series() -> Any:
    """State-store series recording periodic workflow period-completion stamps."""
    from livery import git

    return git.Series("periodic-stamps", window=200)


def read_periodic_stamp(root: Path, workflow: str) -> tuple[dict[str, Any] | None, str]:
    """Return the latest recorded completion stamp row for *workflow*."""
    from livery import git

    try:
        found = periodic_stamps_series().rows(state_store(root))
    except git.GitError as error:
        return None, str(error)
    if found.failed:
        return None, found.reason
    for row in found.rows:
        if str(row.data.get("workflow", "") or "") == workflow:
            return dict(row.data), ""
    return None, ""


def write_periodic_stamp(
    root: Path,
    *,
    workflow: str,
    trigger: str,
    period: str,
    sha: str = "",
    run_id: str = "",
    verdict: str = "green",
) -> str:
    """Append a period-completion stamp for *workflow* to ``periodic-stamps``."""
    from livery import git

    now = datetime.now(UTC).isoformat()
    payload: dict[str, Any] = {
        "schema": 1,
        "workflow": workflow,
        "trigger": trigger,
        "period": period,
        "completed_at": now,
        "sha": sha,
        "run": run_id,
        "verdict": verdict,
    }
    try:
        return str(
            periodic_stamps_series().put(
                state_store(root),
                {f"{git.slug(workflow)}.json": payload},
                message=f"periodic: {workflow} ({period}) {verdict}",
            )
        )
    except git.GitError as error:
        return str(error)


#: The task that collects the run's rows in the verdict job: the
#: judges the extensions add run before it, so what they leave for
#: the run's row is folded in.
COLLECT = "ci.metrics.collect"

#: The task that drops the run's per-run refs, the last entry of a job
#: that collected: after its verdict, and only once every job that
#: puts a half has completed green.
DROP_TASK = "ci.metrics.drop"

#: The task that ends every job of a trigger with no verdict job: it
#: puts the job's half from the traces its entries left, collects the
#: run's row, and drops the refs when it is the run's last green job.
RECORD_TASK = "ci.metrics.record"

#: The workshop's own builtin schedule.
BUILTIN: tuple[Entry, ...] = (
    Entry("pull-request", "static", "check", ("--role=static",)),
    Entry("pull-request", "static", "ci.leg", ("--job={display}",), last=True),
    Entry("pull-request", "test", "check", ("--role=test",), sharded=True),
    Entry("pull-request", "test", "ci.leg", ("--job={display}",), last=True),
    Entry("pull-request", "gate", "ci.fold"),
    Entry("pull-request", "gate", COLLECT),
    Entry("pull-request", "gate", "ci.verdict", ("--needs=static,test",)),
    Entry(
        "pull-request",
        "gate",
        DROP_TASK,
        ("--trigger=pull-request", "--job={display}"),
        last=True,
    ),
    Entry("audit", "suite", "check", ("--full",), sharded=True),
    Entry("audit", "suite", "ci.leg", ("--job={display}",), last=True),
    Entry("audit", "audit-verdict", "ci.audit.verdict"),
    Entry("maintenance", "maintenance", "doctor", ("--fix",)),
    Entry("maintenance", "maintenance", "janitor"),
    Entry("maintenance", "maintenance", "ci.reconcile"),
)


def _derived_job_slug(text: str) -> str:
    """Turn a task or module name into a valid Actions job id segment."""
    cleaned = re.sub(r"[^a-z0-9-]+", "-", text.lower()).strip("-")
    return cleaned or "task"


def _standalone_task_triggers(
    root: Path,
    existing: tuple[Trigger, ...],
) -> tuple[tuple[Trigger, ...], tuple[Entry, ...]]:
    """Compile standalone ``[[ci.tasks]]`` (omitting ``trigger``) into triggers."""
    from livery.workshop._pythons import gate_pythons

    contract_path = root / "workshop.toml"
    if not contract_path.is_file():
        return (), ()
    contract = load_contract(contract_path)
    ci = contract.get("ci") or {}
    raw = ci.get("tasks") or []
    if not isinstance(raw, list):
        fail("[ci] tasks must be a list of [[ci.tasks]] tables")

    builtin_names = {t.name for t in DECLARED} | {t.name for t in existing}
    default_runners = tuple(str(r) for r in (ci.get("runners") or ["ubuntu-latest"]))
    default_gate_python: str | None = None

    grouped: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            fail(f"[[ci.tasks]] entry {index} is not a table")
        if str(item.get("trigger", "") or "").strip():
            continue
        task = str(item.get("task", "") or "").strip()
        isolated = str(item.get("isolated", "") or "").strip()
        if not task and not isolated:
            fail(f"[[ci.tasks]] entry {index}: names no task")
        slug = str(item.get("name", "") or "").strip() or _derived_job_slug(
            (task or isolated).replace(".", "-")
        )
        if not TRIGGER_NAME.match(slug):
            fail(
                f"[[ci.tasks]] entry {index}: name {slug!r} is not a valid"
                " workflow name (lower-case letters, digits and dashes,"
                " starting with a letter)"
            )
        if slug in builtin_names:
            fail(
                f"[[ci.tasks]] entry {index}: standalone name {slug!r} collides"
                " with a builtin or extension trigger; pick another name or set"
                f" trigger = {slug!r}"
            )
        grouped.setdefault(slug, []).append((index, item))

    out_triggers: list[Trigger] = []
    out_entries: list[Entry] = []

    for slug, items in grouped.items():
        events_list: list[str] = []
        compiled_cron = ""
        periodic_every = ""
        push_paths: list[str] = []
        jobs: list[Job] = []
        used_job_names: set[str] = set()

        for index, item in items:
            where = f"[[ci.tasks]] entry {index} ({slug})"
            task = str(item.get("task", "") or "").strip()
            isolated = str(item.get("isolated", "") or "").strip()
            if not task:
                task = isolated
            every = str(item.get("every", "") or "").strip()
            cron_raw = str(item.get("cron", "") or "").strip()
            raw_paths = item.get("paths") or ()
            if raw_paths and not isinstance(raw_paths, list):
                fail(f"{where}: paths must be a list of path globs")
            paths = tuple(str(p).strip() for p in raw_paths if str(p).strip())
            if every and cron_raw:
                fail(f"{where}: cannot set both 'every' and 'cron'")
            if every and every not in CADENCE_HOURS:
                fail(
                    f"{where}: every {every!r} is not valid; use one of"
                    f" {', '.join(TASK_CADENCES)}"
                )
            if (
                not every
                and not cron_raw
                and not paths
                and not compiled_cron
                and not push_paths
            ):
                fail(
                    f"{where}: standalone [[ci.tasks]] without 'trigger' must"
                    " set at least one of 'every', 'cron', or 'paths'"
                )
            if every or cron_raw:
                this_cron = (
                    validate_cron(cron_raw, where=where)
                    if cron_raw
                    else cadence_to_cron(every, salt=slug)
                )
                if compiled_cron and compiled_cron != this_cron:
                    fail(
                        f"{where}: tasks sharing name {slug!r} disagree on"
                        f" schedule ({compiled_cron!r} vs {this_cron!r})"
                    )
                compiled_cron = this_cron
                if every:
                    periodic_every = every
                if "schedule" not in events_list:
                    events_list.append("schedule")
            if paths:
                for p in paths:
                    if p not in push_paths:
                        push_paths.append(p)
                if "push" not in events_list:
                    events_list.append("push")

            raw_access = str(item.get("access", "minimal") or "minimal").strip()
            access = verify_access(slug, raw_access, where=where, trust="trusted")
            args = tuple(str(arg) for arg in item.get("args", ()))
            if_changed = bool(item.get("if-changed", False))
            once = bool(item.get("once", False))
            runners = tuple(str(r) for r in item.get("runners", ()))
            pythons = tuple(str(v) for v in item.get("pythons", ()))
            environment = str(item.get("environment", "") or "").strip()
            raw_secrets = tuple(
                str(s).strip() for s in (item.get("secrets") or ()) if str(s).strip()
            )
            raw_vars = tuple(
                str(v).strip() for v in (item.get("vars") or ()) if str(v).strip()
            )
            isolated_args = tuple(str(arg) for arg in item.get("isolated-args", ()))
            isolated_package = str(item.get("isolated-package", "") or "").strip()

            if "runners" in item and not runners:
                fail(f"{where}: runners must be a non-empty list of strings")
            if "pythons" in item and not pythons:
                fail(f"{where}: pythons must be a non-empty list of strings")
            if environment and access == "minimal":
                fail(
                    f"{where}: environment {environment!r} requires access ="
                    " 'write' or 'admin'"
                )
            if raw_secrets and access == "minimal":
                fail(
                    f"{where}: secrets ({', '.join(raw_secrets)}) require"
                    " access = 'write' or 'admin'"
                )

            creds = tuple(
                WorkshopCredentialSpec(
                    name=s.lower(),
                    access=access,
                    reads_as=s,
                    secret=s,
                )
                for s in raw_secrets
            )
            job_name = str(item.get("job", "") or "").strip() or slug
            if (
                len(items) > 1
                and job_name in used_job_names
                and (isolated or runners or pythons or environment or creds)
            ):
                base_j = _derived_job_slug(task.replace(".", "-"))
                job_name = base_j
                n = 2
                while job_name in used_job_names:
                    job_name = f"{base_j}-{n}"
                    n += 1

            if job_name not in used_job_names:
                used_job_names.add(job_name)
                if runners or pythons:
                    if default_gate_python is None:
                        default_gate_python = gate_pythons(root)[-1]
                    eff_runners = runners or (default_runners[0],)
                    eff_pythons = pythons or (default_gate_python,)
                    matrix = "declared"
                else:
                    eff_runners = ()
                    eff_pythons = ()
                    matrix = ""

                if access == "admin":
                    token = "admin"
                    writes = False
                    pushes = False
                    env_name = environment or "govern"
                elif access == "write":
                    token = "repository"
                    writes = True
                    pushes = not isolated
                    env_name = environment or "automation"
                else:
                    token = "job"
                    writes = True
                    pushes = False
                    env_name = ""

                jobs.append(
                    Job(
                        job_name,
                        matrix=matrix,
                        runners=eff_runners,
                        pythons=eff_pythons,
                        fetch="full",
                        access=access,
                        token=token,
                        writes=writes,
                        pushes=pushes,
                        environment=env_name,
                        credentials=creds,
                        vars=raw_vars,
                        isolated=isolated,
                        isolated_args=isolated_args,
                        isolated_package=isolated_package,
                        note=f"Standalone [[ci.tasks]] job for {slug}.",
                    )
                )

            out_entries.append(
                Entry(
                    slug,
                    job_name,
                    task,
                    args,
                    source="workshop.toml",
                    every="2w" if every == "2w" else "",
                    if_changed=if_changed,
                    once=once,
                    access=access,
                    runners=runners,
                    pythons=pythons,
                    environment=environment,
                    isolated=isolated,
                    isolated_args=isolated_args,
                    isolated_package=isolated_package,
                )
            )

        if "workflow_dispatch" not in events_list:
            events_list.append("workflow_dispatch")

        out_triggers.append(
            Trigger(
                slug,
                f"{slug}.yml",
                tuple(events_list),
                jobs=tuple(jobs),
                cron=compiled_cron,
                push_paths=tuple(push_paths),
                concurrency=ConcurrencySpec(group=slug, cancel_in_progress=False),
                periodic_every=periodic_every,
                note=f"Standalone task workflow {slug}.yml declared in workshop.toml.",
            )
        )

    return tuple(out_triggers), tuple(out_entries)


def _resolve_declared_tasks(
    root: Path,
    everything: tuple[Trigger, ...] | None = None,
) -> tuple[tuple[Entry, ...], dict[str, tuple[Job, ...]]]:
    """Parse ``[[ci.tasks]]`` entries (both standalone and trigger-attached)."""
    from livery.workshop._pythons import gate_pythons

    contract = load_contract(root / "workshop.toml")
    ci = contract.get("ci") or {}
    raw = ci.get("tasks") or []
    if not isinstance(raw, list):
        fail("[ci] tasks must be a list of [[ci.tasks]] tables")
    all_triggers = everything if everything is not None else triggers(root)
    by_name = {trigger.name: trigger for trigger in all_triggers}
    names = tuple(by_name)
    default_runners = tuple(str(r) for r in (ci.get("runners") or ["ubuntu-latest"]))

    _, standalone_entries = _standalone_task_triggers(root, composed_triggers(root))

    raw_entries: list[tuple[Entry, bool]] = []
    groups: dict[
        tuple[
            str,
            AccessLevel,
            tuple[str, ...],
            tuple[str, ...],
            str,
            str,
            tuple[str, ...],
            str,
            tuple[str, ...],
            tuple[str, ...],
        ],
        list[int],
    ] = {}

    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            fail(f"[[ci.tasks]] entry {index} is not a table")
        trigger = str(item.get("trigger", "") or "").strip()
        if not trigger:
            continue
        task = str(item.get("task", ""))
        isolated = str(item.get("isolated", ""))
        if trigger not in by_name:
            fail(
                f"[[ci.tasks]] entry {index}: trigger {trigger!r} is not a"
                f" trigger; the triggers are {', '.join(names)}"
            )
        if not task and not isolated:
            fail(f"[[ci.tasks]] entry {index} ({trigger}): names no task")
        if not task:
            task = isolated

        target = by_name[trigger]
        has_explicit_job = "job" in item
        has_explicit_access = "access" in item
        raw_access = str(item.get("access", "minimal"))
        access = verify_access(
            trigger,
            raw_access,
            where=f"[[ci.tasks]] entry {index} ({trigger})",
            trust=target.trust,
        )
        args = tuple(str(arg) for arg in item.get("args", ()))
        every = str(item.get("every", ""))
        if_changed = bool(item.get("if-changed", False))
        once = bool(item.get("once", False))
        runners = tuple(str(r) for r in item.get("runners", ()))
        pythons = tuple(str(v) for v in item.get("pythons", ()))
        environment = str(item.get("environment", ""))
        raw_secrets = tuple(
            str(s).strip() for s in (item.get("secrets") or ()) if str(s).strip()
        )
        raw_vars = tuple(
            str(v).strip() for v in (item.get("vars") or ()) if str(v).strip()
        )
        isolated_args = tuple(str(arg) for arg in item.get("isolated-args", ()))
        isolated_package = str(item.get("isolated-package", ""))

        if "runners" in item and not runners:
            fail(
                f"[[ci.tasks]] entry {index} ({trigger}): runners must be a"
                " non-empty list of strings"
            )
        if "pythons" in item and not pythons:
            fail(
                f"[[ci.tasks]] entry {index} ({trigger}): pythons must be a"
                " non-empty list of strings"
            )
        if environment and access == "minimal":
            fail(
                f"[[ci.tasks]] entry {index} ({trigger}): environment"
                f" {environment!r} requires access = 'write' or 'admin'"
            )
        if raw_secrets and access == "minimal":
            fail(
                f"[[ci.tasks]] entry {index} ({trigger}): secrets"
                f" ({', '.join(raw_secrets)}) require access = 'write' or 'admin'"
            )

        derives = not has_explicit_job and (
            has_explicit_access
            or bool(runners)
            or bool(pythons)
            or bool(environment)
            or bool(isolated)
            or bool(raw_secrets)
            or bool(raw_vars)
        )
        entry = Entry(
            trigger,
            str(item.get("job", trigger)),
            task,
            args,
            source="workshop.toml",
            every=every,
            if_changed=if_changed,
            once=once,
            access=access,
            runners=runners,
            pythons=pythons,
            environment=environment,
            isolated=isolated,
            isolated_args=isolated_args,
            isolated_package=isolated_package,
        )
        entry_idx = len(raw_entries)
        raw_entries.append((entry, derives))
        if derives:
            key = (
                trigger,
                access,
                runners,
                pythons,
                environment,
                isolated,
                isolated_args,
                isolated_package,
                raw_secrets,
                raw_vars,
            )
            groups.setdefault(key, []).append(entry_idx)

    counts_by_trigger_access: dict[tuple[str, AccessLevel], int] = {}
    for key in groups:
        trigger, access, _r, _p, _e, isolated, _ia, _ip, _s, _v = key
        if not isolated:
            counts_by_trigger_access[(trigger, access)] = (
                counts_by_trigger_access.get((trigger, access), 0) + 1
            )

    seen_by_trigger_access: dict[tuple[str, AccessLevel], int] = {}
    used_names_by_trigger: dict[str, set[str]] = {
        trigger.name: {job.name for job in trigger.jobs}
        | {job.name for job in inherited_jobs(trigger, all_triggers)}
        for trigger in all_triggers
    }
    derived_by_trigger: dict[str, list[Job]] = {}
    resolved_entries = [entry for entry, _ in raw_entries]

    default_gate_python: str | None = None

    for key, indices in groups.items():
        (
            trigger,
            access,
            runners,
            pythons,
            environment,
            isolated,
            isolated_args,
            isolated_package,
            raw_secrets,
            raw_vars,
        ) = key
        taken = used_names_by_trigger.setdefault(trigger, set())
        if isolated:
            base = f"{trigger}-{_derived_job_slug(isolated.rsplit('.', 1)[-1])}"
            job_name = base
            suffix = 2
            while job_name in taken:
                job_name = f"{base}-{suffix}"
                suffix += 1
        else:
            total = counts_by_trigger_access[(trigger, access)]
            seen_idx = seen_by_trigger_access.get((trigger, access), 0) + 1
            seen_by_trigger_access[(trigger, access)] = seen_idx
            base = (
                f"{trigger}-{access}"
                if total == 1
                else f"{trigger}-{access}-{seen_idx}"
            )
            job_name = base
            suffix = 2
            while job_name in taken:
                job_name = f"{base}-{suffix}"
                suffix += 1
        taken.add(job_name)

        for idx in indices:
            resolved_entries[idx] = replace(resolved_entries[idx], job=job_name)

        if runners or pythons:
            if default_gate_python is None:
                default_gate_python = gate_pythons(root)[-1]
            eff_runners = runners or (default_runners[0],)
            eff_pythons = pythons or (default_gate_python,)
            matrix = "declared"
        else:
            eff_runners = ()
            eff_pythons = ()
            matrix = ""

        if access == "admin":
            token = "admin"
            writes = False
            pushes = False
            env = environment or "govern"
        elif access == "write":
            token = "repository"
            writes = True
            pushes = not isolated
            env = environment or "automation"
        else:
            token = "job"
            writes = trigger != "pull-request"
            pushes = False
            env = ""

        creds = tuple(
            WorkshopCredentialSpec(
                name=s.lower(),
                access=access,
                reads_as=s,
                secret=s,
            )
            for s in raw_secrets
        )

        target = by_name[trigger]
        model = target.jobs[0] if target.jobs else Job(trigger)
        derived_by_trigger.setdefault(trigger, []).append(
            Job(
                job_name,
                matrix=matrix,
                runners=eff_runners,
                pythons=eff_pythons,
                fetch=model.fetch,
                access=access,
                token=token,
                writes=writes,
                pushes=pushes,
                environment=env,
                credentials=creds,
                vars=raw_vars,
                isolated=isolated,
                isolated_args=isolated_args,
                isolated_package=isolated_package,
                note=(
                    f"Derived {access}-access job for [[ci.tasks]] on the"
                    f" {trigger} trigger."
                ),
            )
        )

    return (*standalone_entries, *resolved_entries), {
        k: tuple(v) for k, v in derived_by_trigger.items()
    }


def declared(root: Path) -> tuple[Entry, ...]:
    """The ``[[ci.tasks]]`` entries of *root*'s contract, refusing bad ones.

    Each entry names a ``trigger`` (one of `triggers`), a ``task``, and
    optionally ``access`` (``minimal`` default, ``write``, ``admin``),
    ``runners``, ``pythons``, ``environment``, ``job``, ``args``,
    ``every``, ``if-changed``, ``once``, and ``isolated``.
    """
    entries, _derived = _resolve_declared_tasks(root)
    return entries


def builtin_schedule() -> tuple[Entry, ...]:
    """The builtin entries with the extensions' contributed jobs' entries in place.

    A contributed job's entries follow the declared entries of its
    trigger's jobs before the verdict, and the verdict's ``--needs``
    names the composed list.
    """
    from dataclasses import replace

    composed: list[Entry] = []
    for entry in BUILTIN:
        if entry.task == "ci.verdict":
            for item in contributed_jobs(entry.trigger):
                composed.extend(item.entries)
            composed.append(
                replace(
                    entry, args=(f"--needs={','.join(verdict_needs(entry.trigger))}",)
                )
            )
            continue
        composed.append(entry)
    seen = {(entry.trigger, entry.job, entry.task) for entry in composed}
    all_base = (*DECLARED, *(item.trigger for item in _CONTRIBUTED_TRIGGERS.values()))
    for trigger in all_base:
        if any(job.always for job in trigger.jobs):
            continue
        for item in contributed_jobs(trigger.name):
            composed.extend(
                entry
                for entry in item.entries
                if (entry.trigger, entry.job, entry.task) not in seen
            )
    for trigger in all_base:
        for item in joined_jobs(trigger.name):
            _join_entries(composed, item)
    return tuple(composed)


def _join_entries(composed: list[Entry], item: JobContribution) -> None:
    """Put *item*'s entries into *composed* where its job runs what it adds.

    Before the first entry of the job that runs last, else after the
    job's last entry, else at the end: the join's entries run after
    the job's own and before its sweep. A judge goes before the job's
    collect (`COLLECT`), so what it leaves for the run's row is folded
    in, and the verdict and the stamp come after it.
    """
    key = (item.trigger, item.job.name)
    owned = [i for i, e in enumerate(composed) if (e.trigger, e.job) == key]
    judges = [entry for entry in item.entries if entry.judges]
    if judges:
        at = next((i for i in owned if composed[i].task == COLLECT), None)
        if at is None:
            at = owned[-1] + 1 if owned else len(composed)
        composed[at:at] = judges
        owned = [i for i, e in enumerate(composed) if (e.trigger, e.job) == key]
    at = next((i for i in owned if composed[i].last), None)
    if at is None:
        at = owned[-1] + 1 if owned else len(composed)
    composed[at:at] = [entry for entry in item.entries if not entry.judges]


def schedule(root: Path) -> tuple[Entry, ...]:
    """Every entry: builtin, packages' contributed, contract's, and destinations'."""
    _, dest_entries = _destination_triggers_and_entries(root)
    scheduled = (
        builtin_schedule()
        + tuple(item.entry for item in contributed(root))
        + declared(root)
        + dest_entries
    )
    return scheduled + recording(root, scheduled)


def _has_verdict_job(trigger: Trigger) -> bool:
    """Whether *trigger*, or the trigger it inherits, declares a verdict job."""
    verdicts = {name for name, _job in verdict_jobs()}
    return trigger.name in verdicts or trigger.inherits in verdicts


def recording(root: Path, scheduled: tuple[Entry, ...]) -> tuple[Entry, ...]:
    """The record ending every job of each trigger of *root* with no verdict job."""
    entries: list[Entry] = []
    for trigger in emitted_triggers(root):
        if _has_verdict_job(trigger) or trigger.destination_name:
            continue
        jobs = [
            job.name for job in trigger.jobs if not job.isolated and not job.host_only
        ]
        for entry in scheduled:
            if entry.trigger == trigger.name and entry.job not in jobs:
                jobs.append(entry.job)
        entries.extend(
            Entry(
                trigger.name,
                job,
                RECORD_TASK,
                (f"--trigger={trigger.name}", "--job={display}"),
                last=True,
            )
            for job in jobs
        )
    return tuple(entries)


def half_writers(root: Path, trigger: str) -> tuple[str, ...]:
    """The jobs of *trigger* that put a half of the run's row, by their schedule names.

    The check legs of a trigger with a verdict job (`ci.leg`), and every
    job of a trigger without one (`RECORD_TASK`). A forge lists a matrix
    job's legs under the job's name with the leg in brackets, so a
    reader matches by prefix.
    """
    return tuple(
        dict.fromkeys(
            entry.job
            for entry in schedule(root)
            if entry.task in ("ci.leg", RECORD_TASK)
            and entry.trigger in (INHERITS.get(trigger), trigger)
        )
    )


def workflow_of(trigger: str, root: Path | None = None) -> str:
    """The workflow file *trigger*'s shell is; refuses a name that is not a trigger."""
    by_name = trigger_by_name(root)
    if trigger not in by_name:
        fail(f"{trigger!r} is not a trigger; the triggers are {', '.join(by_name)}")
    return by_name[trigger].workflow


def jobs_of(root: Path, trigger: str) -> tuple[str, ...]:
    """The jobs *trigger* has: declared ones, inherited first, then any an entry names.

    A ``[[ci.tasks]]`` entry may name a job no declaration has; it
    is listed after the declared jobs, in schedule order.
    """
    by_name = trigger_by_name(root)
    if trigger not in by_name:
        fail(f"{trigger!r} is not a trigger; the triggers are {', '.join(by_name)}")
    declared_trigger = by_name[trigger]
    inherited = (
        by_name[declared_trigger.inherits].jobs if declared_trigger.inherits else ()
    )
    names: list[str] = []
    for job in (*inherited, *declared_trigger.jobs):
        if job.name not in names:
            names.append(job.name)
    for entry in schedule(root):
        if entry.trigger in (INHERITS.get(trigger), trigger) and entry.job not in names:
            names.append(entry.job)
    return tuple(names)


def first_leg(root: Path, trigger: str, job: str) -> tuple[str, str]:
    """The first leg of *job* at *trigger*: its first runner and its first Python.

    An axis the job does not have is empty. The check legs fan out
    over ``[ci] runners`` and the gate's Pythons, the scheduled over every
    Python on the first runner, a declared job over its own lists. A
    ``runners`` job's call names no leg and a job with no matrix has
    none, so neither has a leg to name.
    """
    from livery.workshop._pythons import gate_pythons, python_matrix

    all_by_name = {item.name: item for item in emitted_triggers(root)}
    found = next((item for item in all_by_name[trigger].jobs if item.name == job), None)
    if found is None or not found.matrix:
        return "", ""
    ci = load_contract(root / "workshop.toml").get("ci") or {}
    runners = [str(runner) for runner in ci.get("runners") or ["ubuntu-latest"]]
    if found.matrix == "legs":
        return runners[0], gate_pythons(root)[0]
    if found.matrix == "pythons":
        return "", python_matrix(root)[0]
    if found.matrix == "declared":
        return (
            found.runners[0] if found.runners else "",
            found.pythons[0] if found.pythons else "",
        )
    return "", ""


def entries_for(root: Path, trigger: str, job: str) -> tuple[Entry, ...]:
    """The entries *job* of *trigger* runs, in order; refuses an unknown job.

    A trigger's own name is always a job of it, with nothing scheduled
    until an entry attaches: the scheduled shell exists before its
    first entry, and runs green and empty until then.
    """
    jobs = jobs_of(root, trigger)
    if job not in jobs and job != trigger:
        fail(
            f"the {trigger} trigger has no job {job!r}; its jobs are"
            f" {', '.join(jobs) or 'none'}"
        )
    matching = [
        entry
        for entry in schedule(root)
        if entry.trigger in (INHERITS.get(trigger), trigger) and entry.job == job
    ]
    return tuple(
        [entry for entry in matching if not entry.last]
        + [entry for entry in matching if entry.last]
    )


def scheduled_tasks(root: Path, trigger: str) -> tuple[str, ...]:
    """Every task *trigger* runs, across its jobs, in schedule order, once each."""
    found: dict[str, None] = {}
    for job in jobs_of(root, trigger):
        for entry in entries_for(root, trigger, job):
            found.setdefault(entry.task, None)
    return tuple(found)


def asked_tasks(root: Path, trigger: str, only: str) -> tuple[str, ...]:
    """The tasks a dispatch's *only* names, judged against what *trigger* runs.

    Empty for an empty *only*, which runs the whole schedule.

    Raises:
        Failed: when *only* names a task the trigger does not run, naming
            the ones it does.
    """
    asked = tuple(
        dict.fromkeys(name.strip() for name in only.split(",") if name.strip())
    )
    if not asked:
        return ()
    runs = scheduled_tasks(root, trigger)
    unknown = [name for name in asked if name not in runs]
    if unknown:
        fail(
            f"the {trigger} trigger runs {', '.join(runs) or 'nothing'}; --only names"
            f" {', '.join(unknown)}, which it does not run"
        )
    return asked


#: The label a pull request carries so the gate runs every runner for
#: it, where its check legs run on fewer. `fm submit
#: --every-runner` sets it through the forge, and a person sets it on
#: the forge by hand; the gate workflow runs on ``labeled``, its legs
#: job picks the full matrix while the label is there, and the coverage
#: union expects every leg. The repository configuration creates the
#: label (`fm workflow.configure`).
EVERY_RUNNER_LABEL = "ci:every-runner"


def pull_request_runners(ci: dict[str, Any]) -> list[str]:
    """The runners a pull request's check legs fan out to.

    ``[ci] pull-request-runners`` when the contract declares it, else
    the first runner ``[ci] runners`` names (``ubuntu-latest`` without
    that key). A one-runner pull request carries the other legs'
    coverage rows from main's record, so a package whose floor needs
    the platform legs' fresh rows on a pull request lists every runner.
    A label the runners list does not name refuses naming both lists,
    since a pull request's legs run on runners every event runs on; an
    empty list refuses too.
    """
    runners = [str(runner) for runner in ci.get("runners") or ["ubuntu-latest"]]
    declared: Any = ci.get("pull-request-runners")
    if declared is None:
        return runners[:1]
    chosen = [str(runner) for runner in declared]
    strangers = [runner for runner in chosen if runner not in runners]
    if strangers:
        fail(
            f"[ci] pull-request-runners names {', '.join(strangers)}, which [ci]"
            f" runners does not list ({', '.join(runners)}); a pull request's"
            " legs run on runners every event runs on"
        )
    if not chosen:
        fail(
            "[ci] pull-request-runners is empty; name a runner [ci] runners"
            " lists, or remove the key so the first runner runs"
        )
    return chosen


def pull_request_listed(ci: dict[str, Any]) -> str:
    """Name the list a pull request's runners come from, for a shard refusal.

    ``[ci] pull-request-runners`` when the contract declares it. When
    the key is absent the refusal names it and the first runner
    ``[ci] runners`` names, which stands in for it.
    """
    if ci.get("pull-request-runners") is not None:
        return "[ci] pull-request-runners"
    return "[ci] pull-request-runners (absent, so the first of [ci] runners)"


def pull_request_legs(root: Path) -> list[str]:
    """Name the test legs a pull request's run produces, ``test-<os>-<python>`` each."""
    from livery.workshop._pythons import gate_pythons

    contract = load_contract(root / "workshop.toml")
    ci = contract.get("ci") or {}
    pythons = gate_pythons(root)
    return [
        f"test-{runner}-{python}"
        for runner in pull_request_runners(ci)
        for python in pythons
    ]


def check_legs(root: Path) -> list[str]:
    """Name the test legs the gate produces, ``test-<os>-<python>`` each."""
    from livery.workshop._pythons import gate_pythons

    contract = load_contract(root / "workshop.toml")
    runners = list((contract.get("ci") or {}).get("runners") or ["ubuntu-latest"])
    pythons = gate_pythons(root)
    return [f"test-{runner}-{python}" for runner in runners for python in pythons]


def optional_check_legs(root: Path) -> list[str]:
    """Name the optional test legs declared under ``[ci] optional-runners``."""
    from livery.workshop._pythons import gate_pythons
    from livery.workshop._runners import optional_runners

    contract = load_contract(root / "workshop.toml")
    ci = contract.get("ci") or {}
    opt = optional_runners(ci)
    if not opt:
        return []
    pythons = gate_pythons(root)
    return [f"test-{runner}-{python}" for runner in opt for python in pythons]


def all_check_legs(root: Path) -> list[str]:
    """Every check leg declared by *root* (default runners plus optional runners)."""
    return [*check_legs(root), *optional_check_legs(root)]


#: The most shards a runner may take while ``[ci] shards-max`` is absent.
SHARDS_MAX = 4


def shards_max(ci: dict[str, Any]) -> int:
    """The most shards a runner may take: ``[ci] shards-max``, `SHARDS_MAX` when absent.

    A value that is not a whole number, or is below 1, fails naming it.
    """
    declared: Any = ci.get("shards-max")
    if declared is None:
        return SHARDS_MAX
    if isinstance(declared, bool) or not isinstance(declared, int):
        fail(
            f"[ci] shards-max is {declared!r}, which is not a whole number; it is"
            " the most shards a runner may take"
        )
    if declared < 1:
        fail(f"[ci] shards-max is {declared}; the cap is at least 1")
    return declared


def shard_counts(
    ci: dict[str, Any], *, key: str, runners: Sequence[str], listed: str
) -> dict[str, int]:
    """The shards per runner ``[ci] <key>`` gives, one for a runner it does not name.

    *runners* are the labels the legs fan out to and *listed* names the
    key they came from, for the refusal. The task fails, naming the key
    and the runner, when the table names a runner *runners* does not
    hold, gives a count below 1 or above `shards_max`, or gives one
    that is not a whole number.
    """
    cap = shards_max(ci)
    counts = dict.fromkeys(runners, 1)
    declared: Any = ci.get(key)
    if declared is None:
        return counts
    if not isinstance(declared, dict):
        fail(f"[ci] {key} is {declared!r}; it is a table of runner label to count")
    table: dict[str, Any] = declared
    strangers = [runner for runner in table if runner not in runners]
    if strangers:
        fail(
            f"[ci] {key} names {', '.join(strangers)}, which {listed} does not list"
            f" ({', '.join(runners)}); a count belongs to a runner the legs run on"
        )
    for runner, count in table.items():
        if isinstance(count, bool) or not isinstance(count, int):
            fail(
                f"[ci] {key} gives {runner} {count!r}, which is not a whole number;"
                f" a count is from 1 to {cap}"
            )
        if count < 1:
            fail(f"[ci] {key} gives {runner} {count}; a count is at least 1")
        if count > cap:
            fail(
                f"[ci] {key} gives {runner} {count}, above the cap of {cap}"
                " ([ci] shards-max); lower the count or raise the cap"
            )
        counts[runner] = count
    return counts


def _shard_legs(
    runners: Sequence[str], pythons: Sequence[str], counts: Mapping[str, int]
) -> list[str]:
    """One leg per runner and Python, split into shards where the count is above 1."""
    legs: list[str] = []
    for runner in runners:
        count = counts.get(runner, 1)
        for python in pythons:
            leg = f"test-{runner}-{python}"
            if count == 1:
                legs.append(leg)
            else:
                legs.extend(
                    f"{leg}-{Shard(index, count)}" for index in range(1, count + 1)
                )
    return legs


def check_shards(root: Path) -> list[str]:
    """Name the shard legs the gate produces, split as ``[ci] shards`` says.

    One leg per runner and Python [livery.workshop.check_legs][] names,
    spelled as that leg, ``check-<os>-<python>``, for a count of one,
    the count of every runner the table does not name; and
    ``check-<os>-<python>-<i>of<n>`` for each of the ``n`` shards
    otherwise, in order. ``[ci] shards-max`` caps a count, 4 when
    absent. The task fails, naming the key and the runner, when the
    table names a runner ``[ci] runners`` does not list, gives a count
    below 1 or above the cap, or gives one that is not a whole number.
    """
    from livery.workshop._pythons import gate_pythons
    from livery.workshop._runners import allowed_runners, optional_runners

    contract = load_contract(root / "workshop.toml")
    ci = contract.get("ci") or {}
    runners = [str(runner) for runner in ci.get("runners") or ["ubuntu-latest"]]
    opt = optional_runners(ci)
    allowed = allowed_runners(ci)
    listed = "[ci] runners or [ci] optional-runners" if opt else "[ci] runners"
    counts = shard_counts(ci, key="shards", runners=allowed, listed=listed)
    return _shard_legs(runners, gate_pythons(root), counts)


def pull_request_shards(root: Path) -> list[str]:
    """Name the shard legs a pull request's run produces, split as the contract says.

    One leg per runner and Python [livery.workshop.pull_request_legs][]
    names, split as [livery.workshop.check_shards][] splits the gate's:
    by ``[ci] pull-request-shards``, judged against the pull request's
    runners, or by ``[ci] shards`` when that key is absent. The task
    fails as `check_shards` fails, and as `pull_request_legs` fails.
    """
    from livery.workshop._pythons import gate_pythons
    from livery.workshop._runners import allowed_runners, optional_runners

    contract = load_contract(root / "workshop.toml")
    ci = contract.get("ci") or {}
    runners = pull_request_runners(ci)
    opt = optional_runners(ci)
    if ci.get("pull-request-shards") is None:
        allowed = allowed_runners(ci)
        listed = "[ci] runners or [ci] optional-runners" if opt else "[ci] runners"
        counts = shard_counts(ci, key="shards", runners=allowed, listed=listed)
    else:
        pr_allowed = (*runners, *opt)
        pr_listed = (
            f"{pull_request_listed(ci)} or [ci] optional-runners"
            if opt
            else pull_request_listed(ci)
        )
        counts = shard_counts(
            ci,
            key="pull-request-shards",
            runners=pr_allowed,
            listed=pr_listed,
        )
    return _shard_legs(runners, gate_pythons(root), counts)


def sharded_legs(root: Path) -> list[str]:
    """The platform legs the contract splits into shards, on any event.

    Each platform leg once, in matrix order: one ``[ci] shards`` or
    ``[ci] pull-request-shards`` gives above one
    ([livery.workshop.check_shards][],
    [livery.workshop.pull_request_shards][]). Empty without a root
    contract. The task fails as those fail, naming the key and the
    runner.
    """
    if not (root / "workshop.toml").is_file():
        return []
    found: dict[str, None] = {}
    for leg in (*check_shards(root), *pull_request_shards(root)):
        if shard_of(leg) != ONE:
            found.setdefault(platform_leg(leg), None)
    return list(found)


def effective_trigger(trigger: str) -> str:
    """The trigger a shell's ``pull-request`` means on a main push: the merge trigger.

    The shared jobs spell ``--trigger=pull-request``; inside CI, a push
    to the default branch (never a ``livery-queue/**`` branch) is the merge
    trigger, so the promotion happens here and never in the YAML. Outside
    CI, and on every other event or branch, the trigger stands.
    """
    run = run_context()
    if trigger == "pull-request" and is_main_push(run):
        return "merge"
    return trigger


def _spool_red_leg_proved(root: Path, label: str) -> None:
    """Copy a failed check/suite leg's spooled files into ``run-legs``."""
    if not label:
        return
    import json

    from livery import git
    from livery.workshop._metrics import LEG_SPOOL, RUN_LEGS, write_leg_bundle
    from livery.workshop._proved import (
        ESCAPES_SPOOL_FILE,
        MEASURES_SPOOL_FILE,
        PROVED_SHARDED_FILE,
    )

    dest_dir = root / RUN_LEGS / git.slug(label)
    bundle: dict[str, Mapping[str, Any]] = {}
    for filename in (PROVED_SHARDED_FILE, ESCAPES_SPOOL_FILE, MEASURES_SPOOL_FILE):
        spool_file = root / LEG_SPOOL / filename
        if not spool_file.is_file() or (dest_dir / filename).is_file():
            continue
        try:
            payload = json.loads(spool_file.read_text("utf-8"))
        except Exception as error:
            print(f"  {label}: failed to spool {filename} ({error})")
            continue
        if isinstance(payload, dict):
            bundle[filename] = payload
    if not bundle:
        return
    if dest_dir.is_dir():
        for existing in sorted(dest_dir.glob("*.json")):
            if existing.name in bundle:
                continue
            try:
                loaded = json.loads(existing.read_text("utf-8"))
            except Exception:
                continue
            if isinstance(loaded, dict):
                bundle[existing.name] = loaded
    try:
        write_leg_bundle(root, label, bundle)
        names = ", ".join(sorted(bundle))
        print(
            f"  {label}: spooled {names} to {RUN_LEGS}/{git.slug(label)} after failure"
        )
    except Exception as error:
        print(f"  {label}: failed to spool red-leg bundle ({error})")


def _spawn(argv: list[str], env: dict[str, str]) -> int:
    """Run one entry as a child of the runner's own command; its exit code.

    Streamed, never captured: the job's log is the run's evidence,
    and what each verb said belongs there in order, green or red.
    *env* is the child's whole environment.
    """
    from livery.footman import run

    return run(argv, nofail=True, capture=False, env=env).code


def run_trigger(
    root: Path,
    trigger: str,
    job: str,
    *,
    os_label: str = "",
    python: str = "",
    shard: str = "",
    spawn: Callable[[list[str], dict[str, str]], int] = _spawn,
) -> None:
    """Run every entry of *job* at *trigger*, in order; a red entry fails the job.

    A red builtin entry stops the job at once, since the entries after
    it read its verdict, and so does a red judge an extension adds to
    the verdict job; a red entry of the contract's schedule stands
    on its own, so the scheduled entries after it still run, and the
    job fails at the end naming each red one. A dispatch that names
    tasks in the scheduled's ``only`` input runs those alone, builtin or
    scheduled, and says what it skipped.

    *os_label* and *python* are the matrix facts the shell passes for
    a matrix job; they format the entries' arguments and name the
    leg. *shard* is the leg's shard, ``2of4``, on a check leg the
    contract splits; empty runs as one shard of one. A count above
    one ends the label and the display name
    (``check-windows-latest-3.14-2of4``, ``check (windows-latest,
    3.14, 2of4)``, and on GitLab ``check: [2of4]``, as it lists a job
    run as ``parallel: matrix``), and an entry declared ``sharded``
    takes ``--shard=2of4``; one shard of one leaves the label, the
    display name and every call as the unsplit leg's. A spelling outside
    ``<i>of<n>`` fails naming it, before any entry runs. An entry
    with ``once`` runs on the first leg's first shard alone, and the
    skip line names the shard when the leg is the first. An entry
    with a cadence runs only on its day, judged by
    `today`, and says when it runs next otherwise. Every entry runs
    under ``--profile``, writing its own trace beside the others, and
    the job's box collects them into one timeline, which the runner
    pushes where ``[ci] profile`` asks; ``[ci] timing = false`` does
    none of that. Every child's
    environment names the leg in
    `livery.workshop._ci_context.LEG_VARIABLE`, the key of the leg's rows
    and stamps, and the resolved trigger in
    [livery.workshop.TRIGGER_VARIABLE][], which selects the tests a trigger
    runs. A job that declares ``inputs`` runs no entry on
    a pull request that changed nothing it reads (`unread_by_the_job`).
    *spawn* runs one entry's command in that environment and returns
    its exit code; the default is the runner's own child.
    """
    from livery.git import remote_snapshot
    from livery.workshop._ci_context import SNAPSHOT_VARIABLE

    try:
        split = Shard.parse(shard) if shard else ONE
    except ValueError as error:
        fail(str(error))
    resolved = effective_trigger(trigger)
    entries = entries_for(root, resolved, job)
    if resolved != trigger:
        print(f"  trigger: {trigger} on a push is the {resolved} trigger")
    skip = unread_by_the_job(root, resolved, job)
    if skip:
        print(skip)
        return
    # The display name is the job's name as the forge lists it, since
    # the collect step joins the leg's row with the forge's job by it:
    # GitHub and Gitea show a matrix job as ``check (ubuntu-latest,
    # 3.14)``; GitLab names the job by its key alone, the matrix
    # riding its variables and never its name, except that a job run
    # as ``parallel: matrix`` is listed as ``check: [2of4]``.
    run = run_context()
    # Only the dimensions the matrix actually has: the scheduled trigger runs a
    # matrix of pythons and no runners, and the forge lists that job as
    # ``scheduled (3.14)``. Spelling an absent dimension as an empty one gave
    # ``scheduled (, 3.14)``, which matched no job the forge had.
    parts = [part for part in (os_label, python) if part]
    # The shard ends the label and the display name only where the leg
    # is one of several: one shard of one is the unsplit leg, spelled
    # as the platform leg every record is keyed by.
    if split.count > 1:
        parts.append(str(split))
    gitlab = run is not None and run.forge == "gitlab"
    if gitlab:
        ci_job_name = os.environ.get("CI_JOB_NAME", "").strip()
        display = ci_job_name or (f"{job}: [{split}]" if split.count > 1 else job)
    else:
        display = f"{job} ({', '.join(parts)})" if parts else job
    label = "-".join([job, *parts])
    facts = {
        "display": display,
        "label": label,
        "os": os_label,
        "python": python,
        "shard": str(split),
    }
    # A dispatched trigger's inputs, as the run received them, by name:
    # the release's ``{ref}`` names the squash the wave publishes.
    from livery.workshop._ci_context import dispatch_inputs

    resolved_trig = trigger_by_name(root)[resolved]
    facts.update(dispatch_inputs(tuple(item.name for item in resolved_trig.inputs)))
    if resolved_trig.ref_input and not facts.get(resolved_trig.ref_input):
        facts[resolved_trig.ref_input] = (
            os.environ.get("GITHUB_SHA")
            or os.environ.get("CI_COMMIT_SHA")
            or _safe_head_sha(root)
        )
    if (
        resolved == "release"
        and job == "build"
        and run is not None
        and run.event == "push"
    ):
        from livery import git as _git

        try:
            diff_out = _git.run(
                root,
                "diff-tree",
                "--no-commit-id",
                "--name-status",
                "-r",
                "HEAD",
                "--",
                ".release-manifests/",
            )
        except _git.GitError:
            diff_out = ""
        has_live_manifest = any(
            line.split("\t", 1)[0].strip()[:1] in ("A", "M", "R", "C")
            and line.strip().endswith(".json")
            for line in diff_out.splitlines()
            if "\t" in line
        )
        if not has_live_manifest:
            print(
                "  release/build: push touched .release-manifests/ with deletions"
                " only; nothing to build"
            )
            return
    if (
        resolved_trig.periodic_every
        and run is not None
        and run.event == "schedule"
        and resolved != "maintenance"
    ):
        current_period = period_key(resolved_trig.periodic_every)
        stamp, _why = read_periodic_stamp(root, resolved_trig.workflow)
        if stamp is not None and str(stamp.get("period", "")) == current_period:
            print(
                f"  {resolved}/{job}: period {current_period} already completed"
                f" for {resolved_trig.workflow}; delayed schedule skipped"
            )
            return
    asked = asked_tasks(root, resolved, facts.get(ONLY, ""))
    prog = footman.prog()
    # One listing of the state store's namespace for the whole job:
    # every entry reads through it and records what it writes for the
    # entries after it, so the job lists once, not once per entry.
    with contextlib.ExitStack() as scope:
        # Every entry writes its own trace and drops a copy in the job's
        # box, so the job's own timeline is the union of the work it did,
        # and a check leg's timing row is read from the gate's. `[ci]
        # timing = false` opens no box, passes no flag, and pushes
        # nothing: off costs nothing rather than less. `[ci] profile`
        # decides whether the box's union leaves the runner at the end;
        # off, nothing is assembled from the box at all.
        drop = scope.enter_context(profile_box()) if _tracing(root) else None
        pushing = drop is not None and _pushing(root)
        app_minted_tok = ""
        if (
            run is not None
            and run.forge == "github"
            and (root / "workshop.toml").is_file()
        ):
            from livery.workshop._contract import load_contract_unjudged
            from livery.workshop._forge_lane import _repo_name_or_empty
            from livery.workshop._tokens import (
                configure_ci_git_push_token,
                identity_config,
                resolve_role_token,
            )

            if (
                identity_config(
                    load_contract_unjudged(root / "workshop.toml"), "automation"
                ).source
                == "app"
            ):
                app_minted_tok, _ = resolve_role_token(
                    root, "automation", repo=_repo_name_or_empty(root)
                )
                if app_minted_tok:
                    configure_ci_git_push_token(root, app_minted_tok)
        published = scope.enter_context(
            remote_snapshot(state_store(root), publish=True)
        )
        env = {**os.environ, LEG_VARIABLE: label, TRIGGER_VARIABLE: resolved}
        if app_minted_tok and not env.get("FORGE_TOKEN"):
            env["FORGE_TOKEN"] = app_minted_tok
        from livery.workshop._runners import RUNNER_VARIABLE

        runner_key = os_label
        if not runner_key:
            from livery.workshop._degrade import configured_runners

            declared = configured_runners(root)
            runner_key = declared[0] if declared else ""
        if runner_key:
            env[RUNNER_VARIABLE] = runner_key
        runner_envs = ci_runner_env(root)
        if runner_envs:
            for key, value in runner_envs.get(runner_key, {}).items():
                env.setdefault(key, value)
        if (
            run is not None
            and run.forge == "github"
            and env.get("FORGE_TOKEN")
            and not env.get("GH_TOKEN")
            and not env.get("GITHUB_TOKEN")
        ):
            # Tools that read GitHub's API (such as toolroom.refresh)
            # authenticate with GH_TOKEN / GITHUB_TOKEN; the rendered step
            # hands the run's token as FORGE_TOKEN alone. Only on GitHub:
            # a Gitea or GitLab token must never reach GitHub's API host.
            env["GH_TOKEN"] = env["FORGE_TOKEN"]
        if published:
            env[SNAPSHOT_VARIABLE] = published
        if drop is not None:
            # Named here and nowhere else: a workspace that keeps no traces
            # never imports the plugin that writes them.
            from livery.footman.profile import DROP

            env[DROP] = str(drop)
        red: list[str] = []
        failed = False
        record_ran = False
        needs_head = (run is None or run.event != "workflow_dispatch") and any(
            entry.if_changed for entry in entries
        )
        head_sha = _safe_head_sha(root) if needs_head else ""
        ref = run.ref if run is not None else ""
        exclude_run = run.run_id if run is not None else ""
        last_verdict = (
            last_verdict_sha(root, trigger=resolved, ref=ref, exclude_run=exclude_run)
            if needs_head
            else ("", "", "")
        )
        superseded_batch_tree = None
        if (
            resolved == "merge"
            and job in ("docs", "gate")
            and run is not None
            and run.event != "workflow_dispatch"
        ):
            from livery.workshop._proved import is_superseded_batch_member

            candidate_tree, is_superseded = is_superseded_batch_member(root, run=run)
            if is_superseded and candidate_tree is not None:
                superseded_batch_tree = candidate_tree
        if superseded_batch_tree is not None and job == "docs":
            print(
                f"  {resolved}/{job}: tree {superseded_batch_tree.tree[:12]} is a"
                f" superseded batch-member of"
                f" {superseded_batch_tree.batch_tree[:12]} on origin/main;"
                " fast-exiting"
            )
            return
        try:
            for entry in entries:
                if (
                    superseded_batch_tree is not None
                    and job == "gate"
                    and entry.trigger == "merge"
                ):
                    print(
                        f"  {resolved}/{job}: {entry.task} ({entry.source}) skipped"
                        f" (superseded batch-member of"
                        f" {superseded_batch_tree.batch_tree[:12]} on origin/main)"
                    )
                    continue
                if asked and entry.task not in asked:
                    print(
                        f"  {resolved}/{job}: {entry.task} ({entry.source}) is not"
                        " among the tasks this dispatch asked for; skipped"
                    )
                    continue
                if entry.once:
                    first_os, first_python = first_leg(root, resolved, job)
                    leg_is_first = (not os_label or os_label == first_os) and (
                        not python or python == first_python
                    )
                    if not leg_is_first:
                        first = ", ".join(
                            part for part in (first_os, first_python) if part
                        )
                        print(
                            f"  {resolved}/{job}: {entry.task} ({entry.source}) runs"
                            f" once, on the first leg ({first}); skipped"
                        )
                        continue
                    if not split.first:
                        print(
                            f"  {resolved}/{job}: {entry.task} ({entry.source}) runs"
                            f" once, on the first shard ({Shard(1, split.count)});"
                            " skipped"
                        )
                        continue
                is_due, why = entry_due(
                    root,
                    entry,
                    trigger=resolved,
                    run=run,
                    head_sha=head_sha,
                    last_verdict=last_verdict,
                )
                if not is_due:
                    print(f"  {resolved}/{job}: {entry.task} ({entry.source}) {why}")
                    continue
                argv = [prog]
                if drop is not None:
                    argv.append(f"--profile={trace_file(entry.task)}")
                argv.append(entry.task)
                entry_args = [arg.format(**facts) for arg in entry.args]
                if (
                    entry.task == "check"
                    and "--role=test" in entry_args
                    and os.environ.get("WORKSHOP_COLLAPSED_CHECK") == "1"
                ):
                    entry_args = [a for a in entry_args if a != "--role=test"]
                argv.extend(entry_args)
                if entry.sharded and split.count > 1:
                    argv.append(f"--shard={split}")
                print(f"  {resolved}/{job}: {entry.task} ({entry.source})")
                # The record lists the store for itself: a sibling job's
                # half may have landed after this job's listing was
                # taken, and the job's listing never learns a new ref.
                handed = env
                if entry.task == RECORD_TASK:
                    handed = {k: v for k, v in env.items() if k != SNAPSHOT_VARIABLE}
                    if red:
                        argv.append("--verdict=red")
                    record_ran = True
                code = spawn(argv, handed)
                if code != 0:
                    reason = f"{resolved}/{job}: {entry.task} exited {code}"
                    if entry.source == "builtin" or entry.judges:
                        failed = True
                        fail(reason)
                    print(f"  {reason}; the scheduled entries after it still run")
                    red.append(reason)
            if red:
                failed = True
        finally:
            # A red gate job still collects a metrics row with its red
            # verdict, so red runs appear beside green ones in the store.
            if failed and any(entry.task == COLLECT for entry in entries):
                collect_argv = [
                    prog,
                    COLLECT,
                    "--verdict=red",
                    f"--trigger={resolved}",
                ]
                try:
                    spawn(collect_argv, env)
                except Exception as error:
                    print(f"  {resolved}/{job}: red metrics collect failed ({error})")
            # A red job of a trigger without a gate job still records its red
            # verdict if RECORD_TASK did not already run.
            if failed and not record_ran:
                rec_entry = next(
                    (entry for entry in entries if entry.task == RECORD_TASK), None
                )
                if rec_entry is not None:
                    rec_argv = [
                        prog,
                        RECORD_TASK,
                        *(arg.format(**facts) for arg in rec_entry.args),
                        "--verdict=red",
                    ]
                    rec_env = {k: v for k, v in env.items() if k != SNAPSHOT_VARIABLE}
                    try:
                        spawn(rec_argv, rec_env)
                    except Exception as error:
                        print(
                            f"  {resolved}/{job}: red metrics record failed ({error})"
                        )
            # A red job's timeline is the one most worth having, so the
            # handoff happens whatever the entries did. Jobs without write
            # permission never push to origin: check legs spool their trace
            # into .workshop/run-legs/_traces/ for the gate job to batch-push,
            # and other read-only jobs skip remote writes cleanly.
            decl = _job_declaration(root, resolved, job)
            can_write = decl is None or decl.writes
            spools_legs = decl is not None and decl.publishes == "run-legs"
            spools_release = (
                resolved == "release"
                and job == "build"
                and decl is not None
                and decl.publishes == "dists"
            )
            collects_legs = decl is not None and decl.collects == "run-legs"
            if failed and spools_legs:
                _spool_red_leg_proved(root, label)
            if pushing:
                if can_write and collects_legs:
                    _push_spooled(root, drop, job=display, leg=label)
                elif can_write and drop is not None:
                    _push_job(root, drop, job=display, leg=label)
                elif spools_legs and drop is not None:
                    _spool_job(root, drop, job=display, leg=label)
                elif spools_release and drop is not None:
                    from livery.workshop._traces import release_spool_dir

                    _spool_job(
                        root,
                        drop,
                        job=display,
                        leg=label,
                        target_dir=release_spool_dir(root),
                    )
            if can_write:
                _push_about(root)
            if (
                not failed
                and can_write
                and resolved_trig.periodic_every
                and run is not None
                and not run.is_fork_pr
            ):
                write_periodic_stamp(
                    root,
                    workflow=resolved_trig.workflow,
                    trigger=resolved,
                    period=period_key(resolved_trig.periodic_every),
                    sha=_safe_head_sha(root),
                    run_id=run.run_id,
                    verdict="green",
                )
        if red:
            fail("; ".join(red))
    if not entries:
        print(f"  {resolved}/{job}: nothing scheduled")
