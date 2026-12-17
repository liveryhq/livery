"""Workshop query hooks contributed by the trunk-based workflow extension.

Answers two workspace-level queries:

- ``change.send``: delivers an automated change by branching from ``main``,
  committing, and opening (and optionally arming) a pull request.
- ``sync.branch``: steps off a branch whose pull request merged and keeps
  reserved ``workflow/`` branches untouched during ``fm sync``.
"""

from __future__ import annotations

from pathlib import Path

import livery.footman as footman
from livery import git
from livery.footman import fail
from livery.forge import ForgeError
from livery.workshop import (
    ChangeRequest,
    ChangeResult,
    ChangeSender,
    SyncBranchHook,
    this_repository,
)


def _send_pr_change(root: Path, request: ChangeRequest) -> ChangeResult:
    """Deliver *request* as a pull request on *request.branch*."""
    repo = request.repo if request.repo is not None else this_repository(root)

    if request.allow_empty:
        found = repo.pr.find_by_head(request.branch)
        if found is not None:
            return ChangeResult(
                kind="pull-request",
                reference=f"already-open:#{found.number}",
                armed=False,
                pr_number=found.number,
            )
        push_to = request.push_target or "origin"

        def _push_branch() -> None:
            if request.push_env is not None:
                git.run(
                    root, "push", "-q", push_to, request.branch, env=request.push_env
                )
            else:
                git.run(root, "push", "-q", push_to, request.branch)

        branches = git.run(root, "branch", "--list", request.branch)
        if not branches.strip():
            git.run(root, "branch", request.branch, "main")
        _push_branch()
        tip = git.run(root, "rev-parse", request.branch).strip()
        main_sha = git.run(root, "rev-parse", "main").strip()
        title = (
            f"{request.type}({request.scope}): {request.subject}"
            if request.scope
            else f"{request.type}: {request.subject}"
        )
        if tip == main_sha:
            git.run(root, "switch", "-q", request.branch)
            try:
                if request.apply is not None:
                    request.apply(root)
                    git.run(root, "add", "-A")
                git.run(root, "commit", "-q", "--allow-empty", "-m", title)
                _push_branch()
            finally:
                if not git.is_clean(root):
                    git.call(root, "reset", "--hard", "HEAD")
                git.run(root, "switch", "-q", "main")
        try:
            opened = repo.pr.open(request.branch, "main", title, request.body)
        except ForgeError as error:
            fail(f"the setup PR did not open:\n{error}")
        return ChangeResult(
            kind="pull-request",
            reference=f"PR #{opened.number}",
            armed=False,
            pr_number=opened.number,
        )

    from livery.extensions.workflow._commit import commit_flow
    from livery.extensions.workflow._start import fetch_base, start_here
    from livery.extensions.workflow._submit import forge_failures_named, submit_flow

    came_from = git.current_branch(root) or git.head_sha(root)
    fetch_base(root)
    start_here(root, repo, request.branch)
    try:
        if request.apply is not None:
            request.apply(root)
        title = commit_flow(
            root,
            request.type,
            request.subject,
            scope=request.scope,
            body=request.body,
            check=False,
        )
        with forge_failures_named():
            number = submit_flow(
                repo,
                root,
                title=title,
                armed=request.armed,
                armed_reason=request.armed_reason,
                urgent=request.urgent,
                local_check=request.local_check,
                follow_to_verdict=False,
            )
        return ChangeResult(
            kind="pull-request",
            reference=f"PR #{number}",
            armed=request.armed,
            pr_number=number,
        )
    finally:
        if not git.is_clean(root):
            git.call(root, "reset", "--hard", "HEAD")
        if git.local_branch_exists(root, came_from):
            git.switch(root, came_from)
            print(f"  back on {came_from}")
        else:
            git.run(root, "checkout", "--detach", came_from)
            print(f"  back at {came_from[:12]}, detached as before")


def change_sender(root: Path) -> ChangeSender:
    """Answer ``change.send`` with the trunk-based pull-request sender."""
    del root
    return _send_pr_change


def _leave_merged_branch(
    root: Path,
    branch: str,
    *,
    reserved: bool = False,
) -> bool:
    """Step off *branch* when its pull request merged; True when handled."""
    from livery.extensions.workflow._submit import merged_pull_request, only_local_work
    from livery.extensions.workflow._sweep import _is_linked_worktree, finish_branch

    try:
        repo = this_repository(root)
        pull = merged_pull_request(repo, root, branch)
    except Exception:
        repo = None
        pull = None
    if repo is None or pull is None:
        if reserved:
            print(
                f"  {branch}: a reserved branch; the engine owns it until its pull"
                " request merges"
            )
            return True
        return False
    why = only_local_work(root, branch, merged_head=pull.head_sha)
    if why:
        print(f"  {branch}: PR #{pull.number} merged, but the branch holds {why}; kept")
        return True
    if not reserved and _is_linked_worktree(root):
        print(
            f"  {branch}: PR #{pull.number} merged; run `{footman.prog()} finish`"
            " to remove this worktree"
        )
        return True
    print(f"  {branch}: PR #{pull.number} merged; stepping off")
    finish_branch(
        root, branch, current=branch, dry_run=False, allow_switch=True, repo=repo
    )
    return True


def _sync_branch(root: Path, branch: str) -> bool:
    """Handle reserved ``workflow/`` and merged feature branches during sync."""
    if branch.startswith("workflow/"):
        _leave_merged_branch(root, branch, reserved=True)
        return True
    if not git.is_clean(root):
        return False
    remote_exists = branch in git.remote_branches(root, "")
    behind_base = git.run(root, "rev-list", "--count", f"{branch}..origin/main").strip()
    if not remote_exists or behind_base != "0":
        return _leave_merged_branch(root, branch)
    return False


def sync_branch_hooks(root: Path) -> tuple[SyncBranchHook, ...]:
    """Answer ``sync.branch`` with the trunk+PR merged-branch hook."""
    del root
    return (_sync_branch,)
