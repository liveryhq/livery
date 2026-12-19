"""Workshop query hooks contributed by the merge queue extension.

Answers two workspace-level queries:

- ``submit.arm``: intercepts ``fm submit --armed`` and ``fm submit.arm`` to
  apply the configured queue label (default ``ci:queued``) instead of calling
  ``repo.pr.arm()``.
- ``status.verdict``: classifies queued pull requests in ``fm status`` and
  ``follow_pull_request`` as ``queued (#<position>)`` (exit code 0).
"""

from __future__ import annotations

from pathlib import Path

import livery.footman as footman
from livery import git
from livery.extensions.queue._batch import GitBatchStateStore
from livery.extensions.queue._engine import (
    _protection_cache,
    queue_status,
    read_queue_config,
)
from livery.footman import fail
from livery.forge import ForgeError, PullRequest, Repository, Unsupported
from livery.workshop import (
    EXIT_BEHIND,
    EXIT_CI_FAILED,
    EXIT_CONFLICTS,
    ArmHandler,
    Verdict,
    VerdictContributor,
    fork_context,
)


def _pr_is_behind(repo: Repository, root: Path, pr: PullRequest) -> bool:
    """Whether *pr* is behind its base branch locally or according to *repo*."""
    fork = fork_context(root)
    try:
        standing, _head = git.position(root)
        probe = (
            "HEAD"
            if standing == pr.head_branch
            else (
                git.sha_of(root, pr.head_sha)
                or git.sha_of(root, f"origin/{pr.head_branch}")
            )
        )
        if probe:
            behind = (
                git.behind_base(
                    root, pr.base_branch, head=probe, remote=fork.base_remote
                )
                if fork.base_remote != "origin"
                else git.behind_base(root, pr.base_branch, head=probe)
            )
            if behind > 0:
                return True
    except git.GitError:
        pass
    try:
        return repo.pr.is_behind(pr.number)
    except ForgeError:
        return False


def _queue_arm(
    repo: Repository,
    root: Path,
    number: int,
    *,
    title: str,
    message: str,
    urgent: bool = False,
) -> None:
    """Queue pull request *number* by applying the workspace's queue label."""
    del title, message
    cfg = read_queue_config(root)
    target_label = cfg.urgent_label if urgent else cfg.label
    flag = " --urgent" if urgent else ""
    try:
        repo.pr.add_labels(number, (target_label,))
    except ForgeError as error:
        fail(
            f"PR #{number} exists, but {target_label} could not be set on it:"
            f" {error}\n  `{footman.prog()} workflow.configure` creates the"
            " label on the repository; then re-run"
            f" `{footman.prog()} submit --armed{flag}`"
        )
    base = "main"
    try:
        pr = repo.pr.get(number)
        if pr is not None and pr.base_branch:
            base = pr.base_branch
        repo.checks.dispatch("queue.yml", ref=base)
    except (ForgeError, Unsupported):
        pass
    suffix = " (urgent; merges via queue)" if urgent else " (merges via queue)"
    print(f"  queued: PR #{number} labelled {target_label}{suffix}")


def arm_handler(root: Path) -> ArmHandler:
    """Answer ``submit.arm``: queue the PR with the configured queue label."""
    del root
    return _queue_arm


def _queue_verdict(repo: Repository, root: Path, pr: PullRequest) -> Verdict | None:
    """Classify a queued or recently queue-evicted pull request."""
    cfg = read_queue_config(root)
    in_normal = cfg.label in pr.labels
    in_urgent = bool(cfg.urgent_label and cfg.urgent_label in pr.labels)
    if not in_normal and not in_urgent:
        if (
            pr.state != "open"
            or pr.merged
            or cfg.mode not in ("batched", "speculative")
        ):
            return None
        eviction = GitBatchStateStore(root).read().eviction_for(pr.number, pr.head_sha)
        if eviction is None:
            return None
        if _pr_is_behind(repo, root, pr):
            if eviction.action == "evicted-conflict":
                return Verdict(
                    state="conflicts",
                    exit_code=EXIT_CONFLICTS,
                    detail=f"PR #{pr.number} evicted from queue: {eviction.reason}",
                    pr_number=pr.number,
                )
            return Verdict(
                state="behind",
                exit_code=EXIT_BEHIND,
                detail=(
                    f"PR #{pr.number} evicted from queue while behind"
                    f" {pr.base_branch}: {eviction.reason}"
                ),
                pr_number=pr.number,
            )
        return Verdict(
            state="ci-failed",
            exit_code=EXIT_CI_FAILED,
            detail=f"PR #{pr.number} evicted from queue: {eviction.reason}",
            pr_number=pr.number,
        )
    with _protection_cache(repo):
        entries = queue_status(
            repo,
            label=cfg.label,
            urgent_label=cfg.urgent_label,
            required_context=cfg.required_context,
            base_branch=pr.base_branch,
            forge_kind=cfg.forge_kind,
            root=root,
            mode=cfg.mode,
            pr_number=pr.number,
        )
    entry = next((item for item in entries if item.pr_number == pr.number), None)
    if entry is None:
        return None
    parts = [f"#{entry.position}"]
    if entry.urgent:
        parts.append("urgent")
    if entry.batch_role:
        parts.append(entry.batch_role)
    return Verdict(
        state=f"queued ({', '.join(parts)})",
        exit_code=0,
        detail=f"PR #{pr.number} [{entry.state}] — {entry.detail}",
        pr_number=pr.number,
        watch_sha=entry.watch_sha,
    )


def verdict_contributors(root: Path) -> tuple[VerdictContributor, ...]:
    """Answer ``status.verdict``: report queue position and state for queued PRs."""
    del root
    return (_queue_verdict,)
