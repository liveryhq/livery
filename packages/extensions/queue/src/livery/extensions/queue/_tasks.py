"""The merge queue verbs, ``fm queue.*``: tick, watch, status, add, drop.

Loaded through the ``livery.extensions.queue`` entry point while a
workspace lists ``queue`` in ``[workspace] extensions``.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

from livery import git
from livery.extensions.queue._engine import (
    QueueConfig,
    QueueTickResult,
    queue_status,
    queue_tick,
    read_queue_config,
)
from livery.footman import doc, fail, group
from livery.forge import ForgeError, PullRequest, Repository, Unsupported
from livery.workshop import this_forge, this_repository, workspace_root

queue = group("queue", help="Merge queue over labelled pull requests")


def _root() -> Path:
    """The workspace root, failing cleanly outside a workspace."""
    found = workspace_root()
    if found is None:
        fail("no workshop.toml found above the current directory")
    return found


def _base_branch(root: Path, repo: Repository) -> str:
    """Resolve the repository's default base branch, falling back to ``main``."""
    try:
        info = this_forge(root).get_repo(repo.owner, repo.name)
    except ForgeError:
        return "main"
    if info is not None and info.default_branch:
        return info.default_branch
    return "main"


def _resolve_pr(repo: Repository, root: Path, ref: str) -> PullRequest:
    """Resolve *ref* (PR number) or the current branch's open pull request."""
    cleaned = ref.strip().lstrip("#")
    if cleaned:
        try:
            number = int(cleaned)
        except ValueError:
            fail(f"invalid pull request number: {ref!r}")
        found = repo.pr.get(number)
        if found is None:
            fail(f"pull request #{number} does not exist")
        return found
    try:
        branch = git.current_branch(root)
    except git.GitError as exc:
        fail(f"cannot determine current branch: {exc}")
    if not branch:
        fail("HEAD is detached; pass a pull request number explicitly")
    found = repo.pr.find_by_head(branch, state="open")
    if found is None:
        fail(f"no open pull request for branch {branch!r}")
    return found


def _print_tick(result: QueueTickResult) -> None:
    """Print a concise one-line-per-action summary of *result*."""
    if not result.actions:
        print("  queue empty")
        return
    for entry in result.actions:
        print(f"  PR #{entry.pr_number}: {entry.action} — {entry.detail}")


def _context() -> tuple[Path, Repository, QueueConfig, str]:
    """Resolve the workspace root, repository, queue config, and base branch."""
    root = _root()
    cfg = read_queue_config(root)
    repo = this_repository(root)
    base = _base_branch(root, repo)
    return root, repo, cfg, base


def _watch_loop(
    repo: Repository,
    cfg: QueueConfig,
    *,
    base_branch: str,
    interval: int,
    root: Path | None = None,
    sleep: Callable[[float], None] | None = None,
    max_ticks: int | None = None,
) -> None:
    """Run ``queue_tick`` repeatedly until interrupted or *max_ticks* reached."""
    pause = time.sleep if sleep is None else sleep
    ticks = 0
    last_summary = ""
    try:
        while max_ticks is None or ticks < max_ticks:
            result = queue_tick(
                repo,
                label=cfg.label,
                urgent_label=cfg.urgent_label,
                required_context=cfg.required_context,
                base_branch=base_branch,
                forge_kind=cfg.forge_kind,
                root=root,
                mode=cfg.mode,
                max_batch_size=cfg.max_batch_size,
                max_speculative=cfg.max_speculative,
                batch_window_seconds=cfg.batch_window_seconds,
                sleep=sleep,
            )
            summary = (
                "empty"
                if not result.actions
                else ";".join(f"{a.pr_number}:{a.action}" for a in result.actions)
            )
            if summary != last_summary or any(
                a.action in ("merged", "updated", "evicted-conflict", "evicted-red")
                for a in result.actions
            ):
                _print_tick(result)
                last_summary = summary
            ticks += 1
            if max_ticks is not None and ticks >= max_ticks:
                break
            pause(interval)
    except KeyboardInterrupt:
        print("  queue watch stopped")


@queue.task(name="tick")
def tick() -> None:
    """Run one deterministic tick of the merge queue."""
    root, repo, cfg, base = _context()
    result = queue_tick(
        repo,
        label=cfg.label,
        urgent_label=cfg.urgent_label,
        required_context=cfg.required_context,
        base_branch=base,
        forge_kind=cfg.forge_kind,
        root=root,
        mode=cfg.mode,
        max_batch_size=cfg.max_batch_size,
        max_speculative=cfg.max_speculative,
        batch_window_seconds=cfg.batch_window_seconds,
    )
    _print_tick(result)


@queue.task(name="watch", infinite=True)
def watch(
    interval: Annotated[
        int,
        doc("seconds between polls; contract [queue] poll-seconds when 0"),
    ] = 0,
) -> None:
    """Poll the merge queue on the configured cadence until interrupted."""
    root, repo, cfg, base = _context()
    cadence = interval if interval > 0 else cfg.poll_seconds
    _watch_loop(repo, cfg, base_branch=base, interval=cadence, root=root)


def _print_degraded_banner(repo: Repository) -> None:
    """Print a loud banner when ``LIVERY_SKIP_RUNNERS`` is actively set."""
    from livery.workshop import (
        SKIP_RUNNERS_VAR,
        format_duration,
        parse_degraded_runners,
    )

    try:
        raw = repo.variables.get(SKIP_RUNNERS_VAR)
    except (ForgeError, Unsupported):
        return
    if not raw:
        return
    active = parse_degraded_runners(raw, warn=lambda _msg: None)
    for entry in active:
        remaining = format_duration(entry.remaining())
        print(
            f"  DEGRADED: skipping {entry.runner} until"
            f" {entry.format_expiry()} ({remaining} remaining)"
        )


@queue.task(name="status", effect="query")
def status() -> None:
    """List queued pull requests in FIFO order with their current state."""
    root_dir, repo, cfg, base = _context()
    _print_degraded_banner(repo)
    entries = queue_status(
        repo,
        label=cfg.label,
        urgent_label=cfg.urgent_label,
        required_context=cfg.required_context,
        base_branch=base,
        forge_kind=cfg.forge_kind,
        root=root_dir,
        mode=cfg.mode,
    )
    if not entries:
        print("  queue empty")
        return
    for entry in entries:
        parts: list[str] = [entry.state]
        if entry.urgent:
            parts.append("urgent")
        if entry.batch_role:
            parts.append(entry.batch_role)
        badge = ", ".join(parts)
        print(
            f"  {entry.position}. PR #{entry.pr_number} [{badge}]"
            f" {entry.title} — {entry.detail}"
        )


@queue.task(name="add")
def add(
    pr: Annotated[
        str,
        doc(
            "pull request number (optional leading #); this branch's open PR when empty"
        ),
    ] = "",
    urgent: Annotated[
        bool,
        doc("queue with urgent priority ahead of normal FIFO"),
    ] = False,
) -> None:
    """Add the queue label to a pull request (this branch's PR when omitted)."""
    from livery.extensions.queue._hooks import _maybe_dispatch_queue

    root, repo, cfg, _base = _context()
    found = _resolve_pr(repo, root, pr)
    if found.state != "open":
        fail(f"PR #{found.number} is {found.state} and cannot be queued")
    target = cfg.urgent_label if urgent else cfg.label
    repo.pr.add_labels(found.number, (target,))
    _maybe_dispatch_queue(repo, root, found, cfg=cfg, urgent=urgent)
    suffix = f"{target}, urgent" if urgent else target
    print(f"  queued PR #{found.number} ({suffix})")


@queue.task(name="drop")
def drop(
    pr: Annotated[
        str,
        doc(
            "pull request number (optional leading #); this branch's open PR when empty"
        ),
    ] = "",
) -> None:
    """Remove queue labels from a pull request (this branch's PR when omitted)."""
    root, repo, cfg, _base = _context()
    found = _resolve_pr(repo, root, pr)
    present = tuple(
        name
        for name in dict.fromkeys(
            item for item in (cfg.urgent_label, cfg.label) if item
        )
        if name in found.labels
    )
    targets = present or (cfg.label,)
    for name in targets:
        repo.pr.remove_label(found.number, name)
    print(f"  dropped PR #{found.number} ({', '.join(targets)})")


__all__ = ["add", "drop", "queue", "status", "tick", "watch"]
