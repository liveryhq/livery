"""Workshop query hooks contributed by the serial merge queue extension.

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
from livery.extensions.queue._engine import queue_status, read_queue_config
from livery.footman import fail
from livery.forge import ForgeError, PullRequest, Repository, Unsupported
from livery.workshop import ArmHandler, Verdict, VerdictContributor


def _queue_arm(
    repo: Repository,
    root: Path,
    number: int,
    *,
    title: str,
    message: str,
) -> None:
    """Queue pull request *number* by applying the workspace's queue label."""
    del title, message
    cfg = read_queue_config(root)
    try:
        repo.pr.add_labels(number, (cfg.label,))
    except ForgeError as error:
        fail(
            f"PR #{number} exists, but {cfg.label} could not be set on it:"
            f" {error}\n  `{footman.prog()} workflow.configure` creates the"
            " label on the repository; then re-run"
            f" `{footman.prog()} submit --armed`"
        )
    base = "main"
    try:
        pr = repo.pr.get(number)
        if pr is not None and pr.base_branch:
            base = pr.base_branch
        repo.checks.dispatch("queue.yml", ref=base)
    except (ForgeError, Unsupported):
        pass
    print(f"  queued: PR #{number} labelled {cfg.label} (merges via queue)")


def arm_handler(root: Path) -> ArmHandler:
    """Answer ``submit.arm``: queue the PR with the configured queue label."""
    del root
    return _queue_arm


def _queue_verdict(repo: Repository, root: Path, pr: PullRequest) -> Verdict | None:
    """Classify a pull request carrying the queue label as ``queued (#<pos>)``."""
    cfg = read_queue_config(root)
    if cfg.label not in pr.labels:
        return None
    entries = queue_status(
        repo,
        label=cfg.label,
        required_context=cfg.required_context,
        base_branch=pr.base_branch,
        forge_kind=cfg.forge_kind,
    )
    entry = next((item for item in entries if item.pr_number == pr.number), None)
    if entry is None:
        return None
    return Verdict(
        state=f"queued (#{entry.position})",
        exit_code=0,
        detail=f"PR #{pr.number} [{entry.state}] — {entry.detail}",
        pr_number=pr.number,
    )


def verdict_contributors(root: Path) -> tuple[VerdictContributor, ...]:
    """Answer ``status.verdict``: report queue position and state for queued PRs."""
    del root
    return (_queue_verdict,)
