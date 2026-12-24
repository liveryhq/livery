"""The workflow extension's public API: trunk-based, pull-request, and release train.

Provides the development and release-train building blocks that ``issues``,
``queue``, and ``livery-workshop-e2e`` compose on: branch and worktree helpers
([livery.extensions.workflow.start_context][],
[livery.extensions.workflow.worktree_home][],
[livery.extensions.workflow.worktree_for][]), pull request submission and
classification ([livery.extensions.workflow.submit_flow][],
[livery.extensions.workflow.arm_flow][],
[livery.extensions.workflow.classify][],
[livery.extensions.workflow.follow_pull_request][],
[livery.extensions.workflow.status_flow][]), commit helpers
([livery.extensions.workflow.commit_flow][],
[livery.extensions.workflow.scope_of][]), merged worktree/branch sweep
([livery.extensions.workflow.finish_flow][],
[livery.extensions.workflow.finish_branch][],
[livery.extensions.workflow.finish_worktree][]), and release-train
orchestration ([livery.extensions.workflow.MemberPlan][],
[livery.extensions.workflow.resolve_set][],
[livery.extensions.workflow.local_release][]).
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.extensions.workflow._board import BoardRow as BoardRow
    from livery.extensions.workflow._board import collect_board as collect_board
    from livery.extensions.workflow._board import render_board as render_board
    from livery.extensions.workflow._board import (
        status_board_flow as status_board_flow,
    )
    from livery.extensions.workflow._canary import CanaryResult as CanaryResult
    from livery.extensions.workflow._canary import canary_flow as canary_flow
    from livery.extensions.workflow._commit import commit_flow as commit_flow
    from livery.extensions.workflow._commit import scope_of as scope_of
    from livery.extensions.workflow._dev_release import (
        unchanged_since_release as unchanged_since_release,
    )
    from livery.extensions.workflow._prune import PruneResult as PruneResult
    from livery.extensions.workflow._prune import prune_releases as prune_releases
    from livery.extensions.workflow._release_driver import MemberPlan as MemberPlan
    from livery.extensions.workflow._release_driver import (
        bump_set_floors as bump_set_floors,
    )
    from livery.extensions.workflow._release_driver import (
        local_release as local_release,
    )
    from livery.extensions.workflow._release_driver import release_name as release_name
    from livery.extensions.workflow._release_driver import resolve_set as resolve_set
    from livery.extensions.workflow._release_driver import (
        runs_the_train as runs_the_train,
    )
    from livery.extensions.workflow._release_driver import (
        validate_member as validate_member,
    )
    from livery.extensions.workflow._start import KINDS as KINDS
    from livery.extensions.workflow._start import SLUG_CAP as SLUG_CAP
    from livery.extensions.workflow._start import (
        WORKTREE_HOME_VARIABLE as WORKTREE_HOME_VARIABLE,
    )
    from livery.extensions.workflow._start import fetch_base as fetch_base
    from livery.extensions.workflow._start import parse_pr_ref as parse_pr_ref
    from livery.extensions.workflow._start import start_context as start_context
    from livery.extensions.workflow._start import start_here as start_here
    from livery.extensions.workflow._start import start_pr as start_pr
    from livery.extensions.workflow._start import worktree_home as worktree_home
    from livery.extensions.workflow._submit import SubmitBodyHook as SubmitBodyHook
    from livery.extensions.workflow._submit import arm_flow as arm_flow
    from livery.extensions.workflow._submit import ci_automerge as ci_automerge
    from livery.extensions.workflow._submit import (
        default_submit_timeout as default_submit_timeout,
    )
    from livery.extensions.workflow._submit import (
        follow_merge_state as follow_merge_state,
    )
    from livery.extensions.workflow._submit import (
        forge_failures_named as forge_failures_named,
    )
    from livery.extensions.workflow._submit import (
        merged_pull_request as merged_pull_request,
    )
    from livery.extensions.workflow._submit import only_local_work as only_local_work
    from livery.extensions.workflow._submit import parse_number as parse_number
    from livery.extensions.workflow._submit import (
        submit_body_context as submit_body_context,
    )
    from livery.extensions.workflow._submit import submit_flow as submit_flow
    from livery.extensions.workflow._submit import teardown_branch as teardown_branch
    from livery.extensions.workflow._submit import worktree_for as worktree_for
    from livery.extensions.workflow._sweep import finish_branch as finish_branch
    from livery.extensions.workflow._sweep import finish_flow as finish_flow
    from livery.extensions.workflow._sweep import finish_worktree as finish_worktree
    from livery.extensions.workflow._sweep import sweep_branches as sweep_branches
    from livery.extensions.workflow._sweep import sweep_worktrees as sweep_worktrees
    from livery.extensions.workflow._sweep import (
        sweep_worktrees_in as sweep_worktrees_in,
    )
    from livery.extensions.workflow._verdict import classify as classify
    from livery.extensions.workflow._verdict import (
        follow_pull_request as follow_pull_request,
    )
    from livery.extensions.workflow._verdict import status_flow as status_flow
    from livery.extensions.workflow._workflow_state import WorkflowKind as WorkflowKind
    from livery.extensions.workflow._workflow_state import (
        WorkflowState as WorkflowState,
    )
    from livery.extensions.workflow._workflow_state import (
        WorkflowStatus as WorkflowStatus,
    )
    from livery.extensions.workflow._workflow_state import (
        workflow_states as workflow_states,
    )

__version__: str = _distribution_version("livery-extensions-workflow")

__all__ = [
    "KINDS",
    "SLUG_CAP",
    "WORKTREE_HOME_VARIABLE",
    "BoardRow",
    "CanaryResult",
    "MemberPlan",
    "PruneResult",
    "SubmitBodyHook",
    "WorkflowKind",
    "WorkflowState",
    "WorkflowStatus",
    "__version__",
    "arm_flow",
    "bump_set_floors",
    "canary_flow",
    "ci_automerge",
    "classify",
    "collect_board",
    "commit_flow",
    "default_submit_timeout",
    "fetch_base",
    "finish_branch",
    "finish_flow",
    "finish_worktree",
    "follow_merge_state",
    "follow_pull_request",
    "forge_failures_named",
    "local_release",
    "merged_pull_request",
    "only_local_work",
    "parse_number",
    "parse_pr_ref",
    "prune_releases",
    "release_name",
    "render_board",
    "resolve_set",
    "runs_the_train",
    "scope_of",
    "start_context",
    "start_here",
    "start_pr",
    "status_board_flow",
    "status_flow",
    "submit_body_context",
    "submit_flow",
    "sweep_branches",
    "sweep_worktrees",
    "sweep_worktrees_in",
    "teardown_branch",
    "unchanged_since_release",
    "validate_member",
    "workflow_states",
    "worktree_for",
    "worktree_home",
]

_EXPORTS: dict[str, str] = {
    "KINDS": "livery.extensions.workflow._start",
    "SLUG_CAP": "livery.extensions.workflow._start",
    "WORKTREE_HOME_VARIABLE": "livery.extensions.workflow._start",
    "BoardRow": "livery.extensions.workflow._board",
    "CanaryResult": "livery.extensions.workflow._canary",
    "MemberPlan": "livery.extensions.workflow._release_driver",
    "PruneResult": "livery.extensions.workflow._prune",
    "SubmitBodyHook": "livery.extensions.workflow._submit",
    "WorkflowKind": "livery.extensions.workflow._workflow_state",
    "WorkflowState": "livery.extensions.workflow._workflow_state",
    "WorkflowStatus": "livery.extensions.workflow._workflow_state",
    "arm_flow": "livery.extensions.workflow._submit",
    "bump_set_floors": "livery.extensions.workflow._release_driver",
    "canary_flow": "livery.extensions.workflow._canary",
    "ci_automerge": "livery.extensions.workflow._submit",
    "classify": "livery.extensions.workflow._verdict",
    "collect_board": "livery.extensions.workflow._board",
    "commit_flow": "livery.extensions.workflow._commit",
    "default_submit_timeout": "livery.extensions.workflow._submit",
    "fetch_base": "livery.extensions.workflow._start",
    "finish_branch": "livery.extensions.workflow._sweep",
    "finish_flow": "livery.extensions.workflow._sweep",
    "finish_worktree": "livery.extensions.workflow._sweep",
    "follow_merge_state": "livery.extensions.workflow._submit",
    "follow_pull_request": "livery.extensions.workflow._verdict",
    "forge_failures_named": "livery.extensions.workflow._submit",
    "local_release": "livery.extensions.workflow._release_driver",
    "merged_pull_request": "livery.extensions.workflow._submit",
    "only_local_work": "livery.extensions.workflow._submit",
    "parse_number": "livery.extensions.workflow._submit",
    "parse_pr_ref": "livery.extensions.workflow._start",
    "prune_releases": "livery.extensions.workflow._prune",
    "release_name": "livery.extensions.workflow._release_driver",
    "render_board": "livery.extensions.workflow._board",
    "resolve_set": "livery.extensions.workflow._release_driver",
    "runs_the_train": "livery.extensions.workflow._release_driver",
    "scope_of": "livery.extensions.workflow._commit",
    "start_context": "livery.extensions.workflow._start",
    "start_here": "livery.extensions.workflow._start",
    "start_pr": "livery.extensions.workflow._start",
    "status_board_flow": "livery.extensions.workflow._board",
    "status_flow": "livery.extensions.workflow._verdict",
    "submit_body_context": "livery.extensions.workflow._submit",
    "submit_flow": "livery.extensions.workflow._submit",
    "sweep_branches": "livery.extensions.workflow._sweep",
    "sweep_worktrees": "livery.extensions.workflow._sweep",
    "sweep_worktrees_in": "livery.extensions.workflow._sweep",
    "teardown_branch": "livery.extensions.workflow._submit",
    "unchanged_since_release": "livery.extensions.workflow._dev_release",
    "validate_member": "livery.extensions.workflow._release_driver",
    "workflow_states": "livery.extensions.workflow._workflow_state",
    "worktree_for": "livery.extensions.workflow._submit",
    "worktree_home": "livery.extensions.workflow._start",
}


def __getattr__(name: str) -> object:
    """Serve a public name from its module, each time it is read."""
    import importlib

    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(
            f"module 'livery.extensions.workflow' has no attribute {name!r}"
        )
    return getattr(importlib.import_module(module), name)
