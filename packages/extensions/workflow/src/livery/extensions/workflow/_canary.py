"""``workflow.canary``: scheduled dependency update, release, and retention loop.

One deterministic CI task designed for ``[[ci.tasks]]`` on scheduled
runs:

1. If any reserved workflow (update or release) is already active or
   needs attention, report it and exit cleanly without competing.
2. Run ``workflow.update`` (armed when ``--armed``); if an update pull
   request was opened, stop here so CI and the merge queue prove and
   land it first.
3. Otherwise, when ``--release`` is set:
   - Dispatch any pending merged release wave with uncut receipts, or
   - When unreleased commits exist on ``main``, open a non-blocking
     release pull request (``wave_timeout=0.0``) so the scheduled job
     returns immediately while CI and the merge queue finish the merge.
4. When ``--keep-releases > 0``, prune forge releases and forge-hosted
   package versions older than the newest ``keep_releases`` per package
   without touching git tags or history.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Annotated

from livery.extensions.workflow._prune import (
    PruneResult,
    prune_releases,
    render_prune_result,
)
from livery.extensions.workflow._release_driver import (
    ReleaseDriver,
    dispatch_flow,
    pending_release_waves,
    run_release,
    unreleased_members,
)
from livery.extensions.workflow._update_driver import GATE_FAILED_TRAILER, UpdateDriver
from livery.extensions.workflow._workflow_engine import run_workflow
from livery.extensions.workflow._workflow_state import (
    Blocker,
    WorkflowState,
    WorkflowStatus,
    workflow_states,
)
from livery.extensions.workflow._workflow_tasks import workflow
from livery.footman import doc, dry_run, fail
from livery.forge import Forge, Repository
from livery.workshop import this_forge, this_repository, workspace_root

#: Workflow states that mean a reserved workflow is active or requires attention.
_ACTIVE_STATES = frozenset(
    {
        WorkflowState.PREPARING,
        WorkflowState.IN_PROGRESS,
        WorkflowState.AWAITING_REVIEW,
        WorkflowState.FAILED,
        WorkflowState.UNKNOWN,
    }
)


@dataclass(frozen=True)
class CanaryResult:
    """Outcome of one scheduled canary pass."""

    action: str
    detail: str = ""
    pruned: PruneResult | None = None


def _maybe_prune(
    repo: Repository,
    root: Path,
    *,
    forge: Forge | None,
    keep_releases: int,
    dry_run: bool,
) -> PruneResult | None:
    if keep_releases <= 0:
        return None
    pruned = prune_releases(
        repo, root, forge=forge, keep=keep_releases, dry_run=dry_run
    )
    render_prune_result(pruned)
    return pruned


def _is_recoverable_update(wf: WorkflowStatus) -> bool:
    """Whether an open ``update/dependencies`` PR should be refreshed by canary."""
    if wf.name != "update/dependencies":
        return False
    return wf.state in (
        WorkflowState.FAILED,
        WorkflowState.AWAITING_REVIEW,
    ) or wf.blocker in (
        Blocker.CONFLICTS,
        Blocker.CI_FAILING,
        Blocker.DISARMED,
    )


def canary_flow(
    repo: Repository,
    root: Path,
    *,
    forge: Forge | None = None,
    armed: bool = False,
    release: bool = False,
    keep_releases: int = 5,
    dry_run: bool = False,
) -> CanaryResult:
    """Run one scheduled canary maintenance pass on *repo* / *root*."""
    if keep_releases < 0:
        fail(f"--keep-releases must be 0 or greater (got {keep_releases})")

    states = workflow_states(repo, root)
    update_wf = next((wf for wf in states if wf.name == "update/dependencies"), None)
    active = tuple(
        wf
        for wf in states
        if wf.state in _ACTIVE_STATES and not _is_recoverable_update(wf)
    )
    if active:
        listed = ", ".join(f"{wf.name} ({wf.state.value})" for wf in active)
        print(f"  canary: reserved workflow already in flight ({listed}); skipping")
        return CanaryResult(action="busy", detail=listed)
    refresh_blocked = update_wf is not None and _is_recoverable_update(update_wf)

    if dry_run:
        print("  canary: dry-run — would check dependency updates (workflow.update)")
    else:
        update_driver = UpdateDriver(
            root,
            "dependencies",
            armed=armed,
            refresh=refresh_blocked,
            allow_red_pr=True,
        )
        try:
            if refresh_blocked:
                run_workflow(update_driver, repo, root, current_user="")
            else:
                run_workflow(update_driver, repo, root)
        except SystemExit as exc:
            # UpdateDriver._reexec exits 0 after a fresh-interpreter submit
            # when livery-workshop itself upgraded.
            if exc.code not in (0, None):
                raise
        if update_driver.obsolete:
            from livery.extensions.workflow._submit import teardown_branch

            print(
                f"  canary: closing obsolete {update_driver.branch} (base already"
                " caught up)"
            )
            teardown_branch(repo, root, update_driver.branch, update_driver.base)
        opened = repo.pr.find_by_head(update_driver.branch)
        if opened is not None and opened.state == "open":
            detail = f"PR #{opened.number}"
            pr_body = opened.body or ""
            if GATE_FAILED_TRAILER in pr_body or "## Gate Failures" in pr_body:
                print(
                    f"  canary: update {detail} ({update_driver.branch}) is blocked"
                    " with gate failure report; deferring release"
                )
                return CanaryResult(action="update-blocked", detail=detail)
            print(
                f"  canary: opened update {detail} ({update_driver.branch});"
                " deferring release until merged"
            )
            return CanaryResult(action="updated", detail=detail)

    if release:
        pending = pending_release_waves(root)
        if pending:
            squash, missing = pending[0]
            if dry_run:
                print(
                    f"  canary: dry-run — would dispatch pending release wave at"
                    f" {squash[:12]} ({', '.join(missing)})"
                )
            else:
                for line in dispatch_flow(root, repo, at=squash):
                    print(line)
            pruned = _maybe_prune(
                repo, root, forge=forge, keep_releases=keep_releases, dry_run=dry_run
            )
            return CanaryResult(action="dispatched", detail=squash[:12], pruned=pruned)

        members = unreleased_members(root)
        if members:
            names = ", ".join(pkg.member for pkg in members)
            if dry_run:
                print(f"  canary: dry-run — would release {names}")
            else:
                run_release(
                    partial(
                        ReleaseDriver,
                        root,
                        repo,
                        members,
                        armed=armed,
                        wave_timeout=0.0,
                    ),
                    repo,
                    root,
                    armed=armed,
                )
            pruned = _maybe_prune(
                repo, root, forge=forge, keep_releases=keep_releases, dry_run=dry_run
            )
            return CanaryResult(action="released", detail=names, pruned=pruned)

    pruned = _maybe_prune(
        repo, root, forge=forge, keep_releases=keep_releases, dry_run=dry_run
    )
    print("  canary: everything current")
    return CanaryResult(action="idle", detail="everything current", pruned=pruned)


@workflow.task(name="canary", rehearse=True)
def workflow_canary(
    armed: Annotated[
        bool, doc("arm opened update or release PRs to merge on green")
    ] = False,
    release: Annotated[
        bool, doc("open a non-blocking release PR when unreleased commits exist")
    ] = False,
    keep_releases: Annotated[
        int,
        doc("newest forge releases and packages to keep per package (0 disables)"),
    ] = 5,
) -> None:
    """Run one scheduled canary pass: update dependencies, release, and prune."""
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    repo = this_repository(root)
    forge = this_forge(root)
    canary_flow(
        repo,
        root,
        forge=forge,
        armed=armed,
        release=release,
        keep_releases=keep_releases,
        dry_run=dry_run(),
    )
