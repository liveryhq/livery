"""Workshop query hooks contributed by the merge queue extension.

Answers two workspace-level queries:

- ``submit.arm``: intercepts ``fm submit --armed`` and ``fm submit.arm`` to
  apply the configured queue label (default ``ci:queued``) instead of calling
  ``repo.pr.arm()``.
- ``status.verdict``: classifies queued pull requests in ``fm status`` and
  ``follow_pull_request`` as ``queued (#<position>)`` (exit code 0).
"""

from __future__ import annotations

import json
import shlex
import sys
import weakref
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType

import livery.footman as footman
from livery import git
from livery.extensions.queue._batch import (
    BatchQueueState,
    GitBatchStateStore,
    MemoryBatchStateStore,
)
from livery.extensions.queue._engine import (
    QueueConfig,
    QueueStatusEntry,
    _check_verdict_for,
    _classify_hold,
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


_PRECHECK_PY = """\
import base64, json, os, subprocess, sys, urllib.parse, urllib.request
out = os.environ.get("GITHUB_OUTPUT", "")
def emit(v: str) -> None:
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"active={v}\\n")
if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
    emit("true")
    raise SystemExit(0)
try:
    wanted = set(json.loads(sys.argv[1]))
    token = os.environ.get("FORGE_TOKEN", "")
    server = os.environ.get("GITHUB_SERVER_URL", "").rstrip("/")
    api = (os.environ.get("GITHUB_API_URL", "") or f"{server}/api/v1").rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip("/")
    if not api or not repo or not token:
        emit("true")
        raise SystemExit(0)
    req = urllib.request.Request(
        f"{api}/repos/{repo}/pulls?state=open&per_page=100",
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "livery-queue-precheck",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        prs = json.loads(resp.read().decode("utf-8"))
    if not isinstance(prs, list) or len(prs) >= 100 or any(
        isinstance(lb, dict) and lb.get("name") in wanted
        for pr in prs if isinstance(pr, dict)
        for lb in (pr.get("labels") or [])
    ):
        emit("true")
        raise SystemExit(0)
    parsed = urllib.parse.urlsplit(server)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    if parsed.scheme in ("http", "https") and parsed.netloc:
        origin = f"{parsed.scheme}://{parsed.netloc}"
        b64 = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
        env.update(
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"http.{origin}/.extraHeader",
                "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: Basic {b64}",
            }
        )
    ls = subprocess.run(
        [
            "git",
            "-c",
            "credential.helper=",
            "ls-remote",
            "--heads",
            f"{server}/{repo}.git",
            "refs/heads/livery-queue/*",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
        check=False,
    )
    if ls.returncode != 0 or ls.stdout.strip():
        emit("true")
        raise SystemExit(0)
    print("  queue idle: no queued pull requests or active batches; skipping checkout")
    emit("false")
except Exception as exc:
    print(f"  queue precheck fail-open ({exc})")
    emit("true")
"""


def precheck_script(root: Path | None, host_kind: str) -> str:
    """Return a zero-checkout Actions precheck command for ``queue.yml``."""
    if host_kind not in ("github-actions", "gitea-actions"):
        return ""
    cfg = (
        read_queue_config(root)
        if root is not None and (root / "workshop.toml").is_file()
        else QueueConfig()
    )
    wanted = sorted({lb for lb in (cfg.label, cfg.urgent_label) if lb})
    return (
        f"python3 -I -c {shlex.quote(_PRECHECK_PY)} {shlex.quote(json.dumps(wanted))}"
    )


def _should_dispatch_on_arm(
    repo: Repository,
    root: Path,
    pr: PullRequest | None,
    *,
    cfg: QueueConfig,
    urgent: bool,
) -> bool:
    """Whether queueing *pr* must immediately dispatch ``queue.yml``.

    On Actions hosts (``github``, ``gitea``), ``queue.yml`` runs automatically on
    ``workflow_run`` when ``ci.yml`` completes. If *pr* is non-urgent, free of
    merge conflicts (and not behind base in ``serial`` mode), and its required
    checks on ``pr.head_sha`` are still ``pending``, an immediate dispatch would
    only boot an idle VM that exits waiting for ``ci.yml``.
    """
    if pr is None or not pr.head_sha:
        return True
    if cfg.forge_kind not in ("github", "gitea") or urgent:
        return True
    try:
        hold_state = _classify_hold(
            repo.pr.merge_hold(pr.number), forge_kind=cfg.forge_kind
        )
        if hold_state == "conflict":
            return True
        if cfg.mode == "serial" and (
            hold_state == "behind" or _pr_is_behind(repo, root, pr)
        ):
            return True
        verdict = _check_verdict_for(
            repo,
            pr.head_sha,
            required_context=cfg.required_context,
            base_branch=pr.base_branch,
        )
    except (ForgeError, Unsupported):
        return True
    return verdict.state != "pending"


def _maybe_dispatch_queue(
    repo: Repository,
    root: Path,
    pr: PullRequest | None,
    *,
    cfg: QueueConfig,
    urgent: bool,
) -> bool:
    """Best-effort dispatch ``queue.yml`` when *pr* is actionable right now."""
    if not _should_dispatch_on_arm(repo, root, pr, cfg=cfg, urgent=urgent):
        return False
    base = pr.base_branch if pr is not None and pr.base_branch else "main"
    try:
        repo.checks.dispatch("queue.yml", ref=base)
    except (ForgeError, Unsupported):
        return False
    return True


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
    try:
        pr = repo.pr.get(number)
    except (ForgeError, Unsupported):
        pr = None
    _maybe_dispatch_queue(repo, root, pr, cfg=cfg, urgent=urgent)
    suffix = " (urgent; merges via queue)" if urgent else " (merges via queue)"
    print(f"  queued: PR #{number} labelled {target_label}{suffix}")


def arm_handler(root: Path) -> ArmHandler:
    """Answer ``submit.arm``: queue the PR with the configured queue label."""
    del root
    return _queue_arm


@dataclass
class _StatusRenderSnapshot:
    """Per-render single-fetch cache for `status.verdict` across board rows."""

    repo: Repository
    root: Path
    cfg: QueueConfig
    board_token: weakref.ReferenceType[set[int]] | None = None
    batch_state: BatchQueueState | None = None
    entries_by_base: dict[str, dict[int, QueueStatusEntry]] = field(
        default_factory=dict
    )
    seen_prs: set[int] = field(default_factory=set)


_EXPLICIT_RENDER: ContextVar[bool] = ContextVar(
    "_queue_status_explicit_render", default=False
)
_RENDER_SNAPSHOT: ContextVar[_StatusRenderSnapshot | None] = ContextVar(
    "_queue_status_render_snapshot", default=None
)


def _detect_board_render_set() -> set[int] | None:
    """Return the active `collect_board` `seen_pr_numbers` set when on stack."""
    frame: FrameType | None = sys._getframe(0)
    depth = 0
    while frame is not None and depth < 16:
        code = frame.f_code
        if (
            code.co_name == "collect_board"
            and frame.f_globals.get("__name__") == "livery.extensions.workflow._board"
        ):
            candidate = frame.f_locals.get("seen_pr_numbers")
            return candidate if isinstance(candidate, set) else None
        frame = frame.f_back
        depth += 1
    return None


@contextmanager
def status_render_cache() -> Generator[None]:
    """Scope and clear the `status.verdict` single-fetch cache for one render."""
    exp_tok = _EXPLICIT_RENDER.set(True)
    snap_tok = _RENDER_SNAPSHOT.set(None)
    try:
        yield
    finally:
        _RENDER_SNAPSHOT.reset(snap_tok)
        _EXPLICIT_RENDER.reset(exp_tok)


def _active_render_snapshot(
    repo: Repository, root: Path, pr_number: int
) -> _StatusRenderSnapshot | None:
    """Return the active board-render snapshot, or None for single-PR calls."""
    explicit = _EXPLICIT_RENDER.get()
    board_set = None if explicit else _detect_board_render_set()
    if not explicit and board_set is None:
        return None
    root_key = root.resolve()
    snap = _RENDER_SNAPSHOT.get()
    need_fresh = (
        snap is None
        or snap.repo is not repo
        or snap.root != root_key
        or pr_number in snap.seen_prs
    )
    if not need_fresh and board_set is not None and snap is not None:
        need_fresh = snap.board_token is None or snap.board_token() is not board_set
    if need_fresh:
        snap = _StatusRenderSnapshot(
            repo=repo,
            root=root_key,
            cfg=read_queue_config(root),
            board_token=weakref.ref(board_set) if board_set is not None else None,
        )
        _RENDER_SNAPSHOT.set(snap)
    assert snap is not None
    snap.seen_prs.add(pr_number)
    return snap


def _queue_verdict(repo: Repository, root: Path, pr: PullRequest) -> Verdict | None:
    """Classify a queued or recently queue-evicted pull request."""
    snap = _active_render_snapshot(repo, root, pr.number)
    cfg = snap.cfg if snap is not None else read_queue_config(root)
    in_normal = cfg.label in pr.labels
    in_urgent = bool(cfg.urgent_label and cfg.urgent_label in pr.labels)
    if not in_normal and not in_urgent:
        if (
            pr.state != "open"
            or pr.merged
            or cfg.mode not in ("batched", "speculative")
        ):
            return None
        if snap is not None:
            if snap.batch_state is None:
                snap.batch_state = GitBatchStateStore(root).read()
            batch_state = snap.batch_state
        else:
            batch_state = GitBatchStateStore(root).read()
        eviction = batch_state.eviction_for(pr.number, pr.head_sha)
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
    if snap is not None:
        base_entries = snap.entries_by_base.get(pr.base_branch)
        entry = base_entries.get(pr.number) if base_entries is not None else None
        if entry is None or entry.head_sha != pr.head_sha:
            if snap.batch_state is None and cfg.mode in ("batched", "speculative"):
                snap.batch_state = GitBatchStateStore(root).read()
            preloaded_store = (
                MemoryBatchStateStore(snap.batch_state)
                if snap.batch_state is not None
                else None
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
                    state_store=preloaded_store,
                    mode=cfg.mode,
                )
            base_entries = {item.pr_number: item for item in entries}
            snap.entries_by_base[pr.base_branch] = base_entries
            entry = base_entries.get(pr.number)
    else:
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
