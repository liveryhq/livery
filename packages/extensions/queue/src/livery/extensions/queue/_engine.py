"""Pure deterministic merge queue state machine over ``livery.forge``."""

from __future__ import annotations

from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TypeAlias

from livery import git
from livery.extensions.queue._batch import (
    DEFAULT_BATCH_STARTUP_TIMEOUT_SECONDS,
    DEFAULT_BATCH_WINDOW_SECONDS,
    DEFAULT_MAX_BATCH_SIZE,
    DEFAULT_MAX_SPECULATIVE,
    MAX_BATCH_WINDOW_SECONDS,
    BatchBuilder,
    BatchMember,
    BatchStateStore,
    ConflictResult,
    GitBatchBuilder,
    SynthesizedBatch,
)
from livery.extensions.queue._batched import (
    BatchFlakyLookup,
    _active_failing_jobs,
    _format_batch_role,
    active_batch_lookup,
    batched_queue_tick,
)
from livery.extensions.queue._post_merge import (
    backfill_security_sensitive_prs,
    check_uncut_releases,
    post_land_housekeeping,
)
from livery.forge import (
    ForgeError,
    Job,
    Protection,
    PullRequest,
    Repository,
    ReviewState,
    Run,
    Unsupported,
    classify_github_mergeable_state,
    classify_gitlab_detailed_status,
    classify_merge_refusal,
)
from livery.workshop import flaky_failing_units, is_tree_proved, read_contract

#: Default label marking pull requests queued for merge.
DEFAULT_LABEL = "ci:queued"

#: Default label marking urgent pull requests queued ahead of normal FIFO.
DEFAULT_URGENT_LABEL = "ci:urgent"

#: Default queue execution mode.
DEFAULT_MODE = "serial"

#: Default interval in seconds between polls in ``fm queue.watch``.
DEFAULT_POLL_SECONDS = 15

#: Default required CI check context name.
DEFAULT_REQUIRED_CONTEXT = "gate"

QueueAction: TypeAlias = Literal[
    "merged",
    "updated",
    "waiting",
    "held",
    "evicted-conflict",
    "evicted-red",
]
"""What [livery.extensions.queue.queue_tick][] did with one queued pull request."""

QueueState: TypeAlias = Literal[
    "ready",
    "behind",
    "waiting",
    "held",
    "conflict",
    "red",
]
"""Read-only state of a queued PR from [livery.extensions.queue.queue_status][]."""

#: Merge-state vocabulary members representing a review or governance hold.
_HOLD_STATES = frozenset(
    {
        "approvals-missing",
        "changes-requested",
        "draft",
        "discussions-open",
        "blocked-by-dependency",
        "hooks-refused",
        "blocked",
    }
)

#: Merge-state vocabulary members indicating the forge has not finished computing.
_COMPUTING_STATES = frozenset(
    {
        "computing",
        "approvals-syncing",
        "contexts-settling",
    }
)

#: Conclusions indicating a run stopped without finishing (not a red test verdict).
_UNFINISHED_CONCLUSIONS = frozenset(
    {
        "cancelled",
        "timed_out",
        "stale",
        "action_required",
    }
)

#: Detail prefixes produced for transient forge-recompute waits.
_COMPUTING_DETAILS = (
    "forge computing mergeability",
    "the forge is still computing mergeability",
    "the forge is syncing approvals",
    "the checks read green and the forge's protection view is catching up",
)

#: Forge-agnostic map for published hold tokens when ``forge_kind`` is empty.
_NEUTRAL_HOLDS: dict[str, str] = {
    "dirty": "conflict",
    "conflict": "conflict",
    "behind": "behind",
    "need_rebase": "behind",
    "unknown": "computing",
    "checking": "computing",
    "unchecked": "computing",
    "preparing": "computing",
    "approvals_syncing": "approvals-syncing",
    "unstable": "ci-running",
    "ci_still_running": "ci-running",
    "ci_must_pass": "checks-red",
    "draft": "draft",
    "draft_status": "draft",
    "not_approved": "approvals-missing",
    "requested_changes": "changes-requested",
    "discussions_not_resolved": "discussions-open",
    "blocked_status": "blocked-by-dependency",
    "blocked": "blocked",
    "has_hooks": "hooks-refused",
}


@dataclass(frozen=True)
class QueueConfig:
    """Workspace merge queue configuration read from ``workshop.toml``.

    Attributes:
        label: Label marking pull requests in the queue.
        urgent_label: Label marking urgent pull requests ordered ahead of
            normal FIFO entries.
        mode: Execution mode (``"serial"``, ``"batched"``, or ``"speculative"``).
        poll_seconds: Polling cadence for ``fm queue.watch``.
        required_context: Required check context name (from ``[ci]``).
        forge_kind: Forge backend kind (``github``, ``gitea``, ``gitlab``, or ``""``).
        max_batch_size: Maximum pull requests combined in one batch.
        max_speculative: Maximum concurrent speculative trains in speculative mode.
        batch_window_seconds: In-runner settle window in seconds (``0..60``).
    """

    label: str = DEFAULT_LABEL
    urgent_label: str = DEFAULT_URGENT_LABEL
    mode: str = DEFAULT_MODE
    poll_seconds: int = DEFAULT_POLL_SECONDS
    required_context: str = DEFAULT_REQUIRED_CONTEXT
    forge_kind: str = ""
    max_batch_size: int = DEFAULT_MAX_BATCH_SIZE
    max_speculative: int = DEFAULT_MAX_SPECULATIVE
    batch_window_seconds: int = DEFAULT_BATCH_WINDOW_SECONDS


@dataclass(frozen=True)
class QueueEntry:
    """One action taken by [livery.extensions.queue.queue_tick][] on a pull request.

    Attributes:
        pr_number: The pull request number acted on.
        action: The transition recorded for the pull request.
        detail: One concise line explaining the decision.
        head_sha: The pull request's head commit when evaluated.
    """

    pr_number: int
    action: QueueAction
    detail: str
    head_sha: str = ""


@dataclass(frozen=True)
class QueueTickResult:
    """The deterministic outcome of one [livery.extensions.queue.queue_tick][] call.

    Attributes:
        actions: Ordered actions taken during this tick (empty when the queue is empty).
        remaining: Pull request numbers still waiting in the queue after this tick,
            in FIFO order.
    """

    actions: tuple[QueueEntry, ...] = ()
    remaining: tuple[int, ...] = ()


@dataclass(frozen=True)
class QueueStatusEntry:
    """One queued PR's read-only status from [livery.extensions.queue.queue_status][].

    Attributes:
        position: 1-based FIFO position in the queue.
        pr_number: Pull request number.
        title: Pull request title.
        head_sha: Pull request head commit SHA.
        state: Current classified queue state.
        detail: One concise explanation of ``state``.
        urgent: True when the pull request carries the urgent queue label.
        batch_id: Active synthetic batch id when this PR belongs to a batch.
        batch_role: Human-readable batch/train role (e.g.
            ``batch #1 [3 PRs, running]`` or ``train #2 [2 PRs, speculative]``).
        watch_sha: Commit SHA to watch for live CI jobs (batch tip when batched).
        slot: 1-based active train/batch slot number, or ``0`` when not in a slot.
    """

    position: int
    pr_number: int
    title: str
    head_sha: str
    state: QueueState
    detail: str
    urgent: bool = False
    batch_id: str = ""
    batch_role: str = ""
    watch_sha: str = ""
    slot: int = 0


def parse_queue_config(contract: dict[str, object]) -> QueueConfig:
    """Parse ``[queue]``, ``[ci]``, and ``[forge]`` settings from raw *contract* data.

    Pure data extraction: does not trigger workspace contract judging, so
    isolated Tier 1 entries can read ``workshop.toml`` without installing
    unrelated workspace extensions.
    """
    queue_table = contract.get("queue")
    ci_table = contract.get("ci")
    forge_table = contract.get("forge")
    label = DEFAULT_LABEL
    urgent_label = DEFAULT_URGENT_LABEL
    mode = DEFAULT_MODE
    poll_seconds = DEFAULT_POLL_SECONDS
    max_batch_size = DEFAULT_MAX_BATCH_SIZE
    max_speculative = DEFAULT_MAX_SPECULATIVE
    batch_window_seconds = DEFAULT_BATCH_WINDOW_SECONDS
    if isinstance(queue_table, dict):
        raw_label = queue_table.get("label")
        if isinstance(raw_label, str) and raw_label:
            label = raw_label
        raw_urgent = queue_table.get("urgent-label")
        if isinstance(raw_urgent, str) and raw_urgent:
            urgent_label = raw_urgent
        raw_mode = queue_table.get("mode")
        if isinstance(raw_mode, str) and raw_mode:
            mode = raw_mode
        raw_poll = queue_table.get("poll-seconds")
        if (
            isinstance(raw_poll, int)
            and not isinstance(raw_poll, bool)
            and raw_poll > 0
        ):
            poll_seconds = raw_poll
        raw_max_batch = queue_table.get("max-batch-size")
        if (
            isinstance(raw_max_batch, int)
            and not isinstance(raw_max_batch, bool)
            and raw_max_batch >= 1
        ):
            max_batch_size = raw_max_batch
        raw_max_spec = queue_table.get("max-speculative")
        if (
            isinstance(raw_max_spec, int)
            and not isinstance(raw_max_spec, bool)
            and raw_max_spec >= 1
        ):
            max_speculative = raw_max_spec
        raw_window = queue_table.get("batch-window-seconds")
        if (
            isinstance(raw_window, int)
            and not isinstance(raw_window, bool)
            and 0 <= raw_window <= MAX_BATCH_WINDOW_SECONDS
        ):
            batch_window_seconds = raw_window
    required_context = DEFAULT_REQUIRED_CONTEXT
    if isinstance(ci_table, dict):
        raw_context = ci_table.get("required-context")
        if isinstance(raw_context, str) and raw_context:
            required_context = raw_context
    forge_kind = ""
    if isinstance(forge_table, dict):
        raw_kind = forge_table.get("kind")
        if isinstance(raw_kind, str):
            forge_kind = raw_kind
    return QueueConfig(
        label=label,
        urgent_label=urgent_label,
        mode=mode,
        poll_seconds=poll_seconds,
        required_context=required_context,
        forge_kind=forge_kind,
        max_batch_size=max_batch_size,
        max_speculative=max_speculative,
        batch_window_seconds=batch_window_seconds,
    )


def read_queue_config(root: Path) -> QueueConfig:
    """Read ``[queue]`` settings from *root*'s ``workshop.toml`` with defaults.

    Args:
        root: Workspace root directory containing ``workshop.toml``.

    Returns:
        The resolved [livery.extensions.queue.QueueConfig][].
    """
    path = root / "workshop.toml"
    if not path.is_file():
        return QueueConfig()
    return parse_queue_config(read_contract(root))


def _time_sort_key(stamp: str) -> tuple[int, float, str]:
    """Uniform ascending sort key for an ISO-8601 timestamp string."""
    if not stamp:
        return (2, 0.0, "")
    try:
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return (1, 0.0, stamp)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return (0, parsed.timestamp(), "")


def _is_urgent(pr: PullRequest, urgent_label: str) -> bool:
    """Whether *pr* carries *urgent_label*."""
    return bool(urgent_label and urgent_label in pr.labels)


def _label_time(repo: Repository, pr: PullRequest, active_label: str) -> str:
    """When *active_label* was applied to *pr*, falling back to ``pr.created_at``."""
    try:
        applied = repo.pr.label_applied_at(pr.number, active_label)
    except (ForgeError, Unsupported):
        applied = ""
    return applied or pr.created_at


#: Active per-tick ``repo.protection(branch)`` cache, scoped to one tick or status call.
_PROTECTION_CACHE: ContextVar[
    tuple[Repository, dict[str, Protection | None]] | None
] = ContextVar("_queue_protection_cache", default=None)


@contextmanager
def _protection_cache(repo: Repository) -> Generator[dict[str, Protection | None]]:
    """Cache ``repo.protection(branch)`` results for one queue tick or status read."""
    active = _PROTECTION_CACHE.get()
    if active is not None and active[0] is repo:
        yield active[1]
        return
    cache: dict[str, Protection | None] = {}
    token = _PROTECTION_CACHE.set((repo, cache))
    try:
        yield cache
    finally:
        _PROTECTION_CACHE.reset(token)


def _branch_protection(repo: Repository, branch: str) -> Protection | None:
    """Return *branch* protection rules, reusing the active per-tick cache."""
    if not branch:
        return None
    active = _PROTECTION_CACHE.get()
    if active is not None and active[0] is repo and branch in active[1]:
        return active[1][branch]
    try:
        protection = repo.protection(branch)
    except (ForgeError, Unsupported):
        protection = None
    if active is not None and active[0] is repo:
        active[1][branch] = protection
    return protection


def _make_tree_proved(
    root: Path | None,
    override: Callable[[str], bool] | None,
) -> Callable[[str], bool]:
    """Build a per-tick memoized ``proved/trees`` predicate for synthesized trees."""
    seen: dict[str, bool] = {}

    def _check(tree_id: str) -> bool:
        if not tree_id:
            return False
        cached = seen.get(tree_id)
        if cached is not None:
            return cached
        if override is not None:
            result = override(tree_id)
        elif root is not None:
            result = is_tree_proved(root, tree_id, fetch=True)
        else:
            result = False
        seen[tree_id] = result
        return result

    return _check


def _queued_prs(
    repo: Repository,
    *,
    label: str,
    urgent_label: str = DEFAULT_URGENT_LABEL,
    base_branch: str,
) -> tuple[PullRequest, ...]:
    """Open queued PRs targeting *base_branch*: urgent tier first, label-time FIFO.

    Scans open pull requests in a single pass, partitioning urgent and normal
    tiers directly and skipping ``label_applied_at`` queries for any tier with
    at most one entry. Within each multi-PR tier, pull requests order by
    ``repo.pr.label_applied_at`` ascending, falling back deterministically to
    ``pr.created_at`` and then ``pr.number`` ascending when a label timestamp
    is unavailable.
    """
    urgent_prs: list[PullRequest] = []
    normal_prs: list[PullRequest] = []
    for pr in repo.pr.list(state="open"):
        if base_branch and pr.base_branch != base_branch:
            continue
        if _is_urgent(pr, urgent_label):
            urgent_prs.append(pr)
        elif label in pr.labels:
            normal_prs.append(pr)

    def _sort_tier(prs: list[PullRequest], active_label: str) -> None:
        if len(prs) <= 1:
            return
        keys = {
            pr.number: (*_time_sort_key(_label_time(repo, pr, active_label)), pr.number)
            for pr in prs
        }
        prs.sort(key=lambda pr: keys[pr.number])

    _sort_tier(urgent_prs, urgent_label)
    _sort_tier(normal_prs, label)
    return (*urgent_prs, *normal_prs)


def _classify_hold(hold: str, *, forge_kind: str = "") -> str:
    """Map a verbatim ``merge_hold`` token onto the neutral merge-state vocabulary."""
    if hold in ("", "clean", "mergeable"):
        return ""
    if forge_kind == "github":
        if hold == "blocked":
            return "blocked"
        return classify_github_mergeable_state(hold).state
    if forge_kind == "gitlab":
        return classify_gitlab_detailed_status(hold).state
    return _NEUTRAL_HOLDS.get(hold, "")


def _deciding_runs(runs: tuple[Run, ...]) -> tuple[Run, ...]:
    """The newest run of each workflow at a commit."""
    newest: dict[str, Run] = {}
    for run in runs:
        held = newest.get(run.workflow)
        if held is None or (run.id, run.attempt) > (held.id, held.attempt):
            newest[run.workflow] = run
    return tuple(newest.values())


def is_computing_wait(entry: QueueEntry) -> bool:
    """Whether *entry* is a transient forge-recompute wait worth polling briefly."""
    return entry.action == "waiting" and any(
        entry.detail.startswith(prefix) for prefix in _COMPUTING_DETAILS
    )


@dataclass(frozen=True)
class _CheckVerdict:
    state: Literal["green", "pending", "unfinished", "red"]
    detail: str
    unfinished_run: Run | None = None
    failed_run: Run | None = None
    attempts: int = 1
    note: str = ""


def _run_attempts(all_runs: tuple[Run, ...], run: Run) -> int:
    """How many attempts *run*'s workflow has had on its commit."""
    same_workflow = sum(1 for item in all_runs if item.workflow == run.workflow)
    return max(same_workflow, run.attempt)


def _context_matches_job(context: str, run: Run, job: Job) -> bool:
    """Whether *job* of *run* satisfies required status check *context*.

    Matches exact job names (GitHub, GitLab, FakeForge) as well as Gitea's
    ``<workflow> / <job> (<event>)`` status-context spelling (treating a
    branch-protection ``(pull_request)`` suffix as matching a ``push`` run
    of the same workflow and job on a synthetic batch branch).
    """
    if not context:
        return False
    if context == job.name:
        return True
    wf_base = run.workflow.rsplit("/", 1)[-1]
    wf_base = wf_base.removesuffix(".yml").removesuffix(".yaml")
    if not wf_base:
        return False
    if context in (
        f"{wf_base} / {job.name}",
        f"{wf_base} / {job.name} ({run.event})",
    ):
        return True
    return run.event == "push" and context == f"{wf_base} / {job.name} (pull_request)"


def _protection_required_contexts(
    repo: Repository, *, required_context: str, base_branch: str
) -> tuple[str, ...]:
    """Return protection's required contexts when they add beyond *required_context*."""
    protection = _branch_protection(repo, base_branch)
    if protection is None or not protection.required_contexts:
        return ()
    extra = tuple(
        dict.fromkeys(
            ctx
            for ctx in protection.required_contexts
            if ctx and ctx != required_context
        )
    )
    if not extra:
        return ()
    base = (required_context,) if required_context else ()
    return tuple(dict.fromkeys((*base, *extra)))


def _classify_run_problem(
    run: Run,
    jobs: tuple[Job, ...],
    *,
    wanted_contexts: tuple[str, ...],
) -> tuple[Literal["ok", "failed", "unfinished"], str]:
    """Classify one deciding workflow *run* and its *jobs*."""
    non_gate_failures = [
        job
        for job in jobs
        if job.conclusion == "failure"
        and not any(_context_matches_job(ctx, run, job) for ctx in wanted_contexts)
    ]
    gate_failures = [
        job
        for job in jobs
        if job.conclusion == "failure"
        and any(_context_matches_job(ctx, run, job) for ctx in wanted_contexts)
    ]
    unfinished_jobs = [job for job in jobs if job.conclusion in _UNFINISHED_CONCLUSIONS]
    if non_gate_failures:
        return ("failed", f"{run.workflow}: {non_gate_failures[0].name} (failure)")
    if unfinished_jobs:
        summary = ", ".join(f"{job.name} ({job.conclusion})" for job in unfinished_jobs)
        return ("unfinished", f"{run.workflow}: {summary}")
    if gate_failures:
        return ("failed", f"{run.workflow}: {gate_failures[0].name} (failure)")
    if run.conclusion == "failure":
        return ("failed", f"{run.workflow} (failure)")
    if run.conclusion in _UNFINISHED_CONCLUSIONS:
        return ("unfinished", f"{run.workflow} ({run.conclusion})")
    return ("ok", "")


def _non_required_note(
    other_runs: list[tuple[Run, tuple[Job, ...]]],
    *,
    wanted_contexts: tuple[str, ...],
) -> str:
    """Format an informational note for failing or unfinished non-required runs."""
    problems: list[str] = []
    for run, jobs in other_runs:
        kind, detail = _classify_run_problem(run, jobs, wanted_contexts=wanted_contexts)
        if kind != "ok" and detail:
            problems.append(detail)
    if not problems:
        return ""
    return f"non-required check failed: {'; '.join(problems)}"


def _check_verdict_for(
    repo: Repository,
    head_sha: str,
    *,
    required_context: str,
    base_branch: str = "",
) -> _CheckVerdict:
    """Evaluate checks for *head_sha* including any extra branch protection contexts."""
    extra_contexts = _protection_required_contexts(
        repo, required_context=required_context, base_branch=base_branch
    )
    if extra_contexts:
        return _check_verdict(
            repo,
            head_sha,
            required_context=required_context,
            required_contexts=extra_contexts,
        )
    return _check_verdict(repo, head_sha, required_context=required_context)


def _check_verdict(
    repo: Repository,
    head_sha: str,
    *,
    required_context: str,
    required_contexts: tuple[str, ...] = (),
) -> _CheckVerdict:
    """Evaluate CI checks for *head_sha*: green, pending, unfinished, or red."""
    wanted = tuple(
        dict.fromkeys(ctx for ctx in (required_context, *required_contexts) if ctx)
    )
    status = repo.checks.status(head_sha)
    if status.state in ("pending", "none"):
        short = head_sha[:10] if head_sha else "unknown"
        return _CheckVerdict(
            "pending", f"CI {status.state} for {short} ({required_context})"
        )

    all_runs = repo.checks.runs(head_sha=head_sha)
    deciding = _deciding_runs(all_runs)
    if not deciding:
        if status.state == "failure":
            return _CheckVerdict("red", f"{required_context} failed")
        if wanted:
            return _CheckVerdict("pending", f"waiting for {', '.join(wanted)}")
        return _CheckVerdict("green", "")

    required_runs: list[tuple[Run, tuple[Job, ...]]] = []
    other_runs: list[tuple[Run, tuple[Job, ...]]] = []
    satisfied: set[str] = set()
    for run in deciding:
        jobs = repo.checks.jobs(run.id)
        matched_here = [
            ctx
            for ctx in wanted
            if any(_context_matches_job(ctx, run, job) for job in jobs)
        ]
        if matched_here:
            required_runs.append((run, jobs))
            if run.status == "completed":
                for ctx in matched_here:
                    if any(
                        _context_matches_job(ctx, run, job)
                        and job.status == "completed"
                        and job.conclusion == "success"
                        for job in jobs
                    ):
                        satisfied.add(ctx)
        else:
            other_runs.append((run, jobs))

    if not wanted:
        required_runs = other_runs
        other_runs = []

    def _verdict_from_runs(
        runs_with_jobs: list[tuple[Run, tuple[Job, ...]]],
    ) -> _CheckVerdict | None:
        failed_runs: list[Run] = []
        first_failure = ""
        unfinished: tuple[Run, str] | None = None
        for run, jobs in runs_with_jobs:
            kind, detail = _classify_run_problem(run, jobs, wanted_contexts=wanted)
            if kind == "failed":
                if not first_failure:
                    first_failure = detail
                failed_runs.append(run)
            elif kind == "unfinished" and unfinished is None:
                unfinished = (run, detail)
        if failed_runs:
            target_run = failed_runs[0] if len(failed_runs) == 1 else None
            attempts = (
                _run_attempts(all_runs, target_run) if target_run is not None else 2
            )
            return _CheckVerdict(
                "red",
                first_failure,
                failed_run=target_run,
                attempts=attempts,
            )
        if any(run.status != "completed" for run, _jobs in runs_with_jobs):
            suffix = " (re-run in progress)" if status.state == "failure" else ""
            return _CheckVerdict(
                "pending",
                f"waiting for {', '.join(wanted) or required_context}{suffix}",
            )
        if unfinished is not None:
            run, detail = unfinished
            return _CheckVerdict(
                "unfinished",
                detail,
                unfinished_run=run,
                attempts=_run_attempts(all_runs, run),
            )
        return None

    if required_runs:
        req_verdict = _verdict_from_runs(required_runs)
        if req_verdict is not None:
            return req_verdict

    missing = [ctx for ctx in wanted if ctx not in satisfied]
    note = _non_required_note(other_runs, wanted_contexts=wanted)

    if not missing:
        return _CheckVerdict("green", "", note=note)

    if any(run.status != "completed" for run, _jobs in other_runs):
        return _CheckVerdict("pending", f"waiting for {', '.join(missing)}", note=note)

    if not required_runs and other_runs:
        fallback = _verdict_from_runs(other_runs)
        if fallback is not None:
            return fallback

    return _CheckVerdict("pending", f"waiting for {', '.join(missing)}", note=note)


def _review_hold(
    repo: Repository,
    pr: PullRequest,
    *,
    hold_state: str,
    hold_raw: str,
) -> str:
    """Return a non-empty hold reason when reviews or governance block *pr*."""
    if hold_state in _HOLD_STATES:
        suffix = f" ({hold_raw})" if hold_raw and hold_raw != hold_state else ""
        return f"held by {hold_state}{suffix}"
    protection = _branch_protection(repo, pr.base_branch)
    if protection is None:
        return ""
    if protection.required_approvals <= 0 and not protection.block_on_rejected:
        return ""
    try:
        reviews = repo.pr.reviews(pr.number)
    except ForgeError:
        return ""
    latest: dict[str, ReviewState] = {}
    for review in reviews:
        if review.state in ("approved", "changes_requested"):
            latest[review.author] = review.state
    if protection.block_on_rejected:
        rejectors = sorted(
            author for author, state in latest.items() if state == "changes_requested"
        )
        if rejectors:
            return f"changes requested by {', '.join(rejectors)}"
    if protection.required_approvals > 0:
        approvers = [author for author, state in latest.items() if state == "approved"]
        missing = protection.required_approvals - len(approvers)
        if missing > 0:
            word = "approval" if missing == 1 else "approvals"
            return (
                f"awaiting {missing} {word}"
                f" ({len(approvers)}/{protection.required_approvals})"
            )
    return ""


def _comment_best_effort(repo: Repository, number: int, body: str) -> str:
    """Post an eviction comment on *number*; note refusal if the forge rejects it."""
    try:
        repo.pr.comment(number, body)
    except ForgeError as exc:
        return f" (comment skipped: {exc})"
    return ""


def _remove_queue_labels(
    repo: Repository, pr: PullRequest, *, label: str, urgent_label: str
) -> tuple[str, ...]:
    """Remove every active queue label on *pr*; return the removed label names."""
    present = tuple(
        name
        for name in dict.fromkeys(item for item in (urgent_label, label) if item)
        if name in pr.labels
    )
    targets = present or ((label,) if label else ())
    for name in targets:
        repo.pr.remove_label(pr.number, name)
    return targets


def _evict_conflict(
    repo: Repository,
    pr: PullRequest,
    *,
    label: str,
    urgent_label: str = DEFAULT_URGENT_LABEL,
    reason: str,
) -> QueueEntry:
    """Remove queue labels, comment best-effort, and return ``evicted-conflict``."""
    removed = _remove_queue_labels(repo, pr, label=label, urgent_label=urgent_label)
    shown = ", ".join(f"`{name}`" for name in removed)
    note = _comment_best_effort(
        repo,
        pr.number,
        f"Removed {shown} from PR #{pr.number}: merge conflict with"
        f" `{pr.base_branch}` ({reason}). Resolve conflicts and re-queue.",
    )
    return QueueEntry(
        pr_number=pr.number,
        action="evicted-conflict",
        detail=f"{reason}{note}",
        head_sha=pr.head_sha,
    )


def _evict_red(
    repo: Repository,
    pr: PullRequest,
    *,
    label: str,
    urgent_label: str = DEFAULT_URGENT_LABEL,
    failing: str,
) -> QueueEntry:
    """Remove queue labels, comment naming *failing*, and return ``evicted-red``."""
    removed = _remove_queue_labels(repo, pr, label=label, urgent_label=urgent_label)
    shown = ", ".join(f"`{name}`" for name in removed)
    note = _comment_best_effort(
        repo,
        pr.number,
        f"Removed {shown} from PR #{pr.number}: required check failed"
        f" ({failing}). Fix the failure and re-queue.",
    )
    return QueueEntry(
        pr_number=pr.number,
        action="evicted-red",
        detail=f"{failing}{note}",
        head_sha=pr.head_sha,
    )


def _is_conflict_error(exc: ForgeError) -> bool:
    """Whether *exc* reports a merge or rebase conflict."""
    return exc.status == 409 or "conflict" in str(exc).lower()


def _update_or_evict(
    repo: Repository,
    pr: PullRequest,
    *,
    label: str,
    urgent_label: str = DEFAULT_URGENT_LABEL,
) -> QueueEntry:
    """Update *pr*'s branch onto base, or evict it when the update conflicts."""
    try:
        repo.pr.update_branch(pr.number)
    except ForgeError as exc:
        if _is_conflict_error(exc):
            return _evict_conflict(
                repo, pr, label=label, urgent_label=urgent_label, reason=str(exc)
            )
        raise
    return QueueEntry(
        pr_number=pr.number,
        action="updated",
        detail=f"updated branch onto {pr.base_branch}; waiting for CI",
        head_sha=pr.head_sha,
    )


def _format_flaky_units(units: Sequence[str], *, limit: int = 3) -> str:
    """Format failing flaky unit ids concisely for a queue waiting detail."""
    shown = list(dict.fromkeys(units))
    if len(shown) <= limit:
        return ", ".join(shown)
    return f"{', '.join(shown[:limit])} (+{len(shown) - limit} more)"


def _flaky_retry_entry(
    repo: Repository,
    pr: PullRequest,
    verdict: _CheckVerdict,
    *,
    root: Path | None,
    flaky_lookup: Callable[[str, str], Sequence[str]] | None,
) -> QueueEntry | None:
    """Trigger one bounded rerun when *verdict* failed solely on flagged flaky units."""
    if verdict.failed_run is None or verdict.attempts > 1:
        return None
    if flaky_lookup is not None:
        flaky = tuple(flaky_lookup(pr.head_sha, pr.head_branch))
    elif root is not None:
        flaky = flaky_failing_units(root, pr.head_sha, branch=pr.head_branch)
    else:
        return None
    if not flaky:
        return None
    try:
        repo.checks.rerun(verdict.failed_run.id)
    except (ForgeError, Unsupported):
        return None
    names = _format_flaky_units(flaky)
    return QueueEntry(
        pr_number=pr.number,
        action="waiting",
        detail=f"re-running flagged flaky unit(s): {names}",
        head_sha=pr.head_sha,
    )


def _try_serial_proved_tree_merge(
    repo: Repository,
    pr: PullRequest,
    *,
    label: str,
    urgent_label: str,
    required_context: str,
    forge_kind: str,
    root: Path | None,
    flaky_lookup: Callable[[str, str], Sequence[str]] | None,
    builder: BatchBuilder | None,
    tree_proved: Callable[[str], bool] | None,
    hold_state: str,
    hold_raw: str,
    verdict: _CheckVerdict,
) -> tuple[QueueEntry, bool] | None:
    """Merge *pr* immediately in serial mode when its synthesized tree is proved.

    Synthesizes *pr* onto ``repo.branch_sha(pr.base_branch)`` without pushing
    any branch. Merges only when *pr* has no review/governance hold, synthesis
    succeeds cleanly, and ``tree_proved(expected_tree)`` returns True. Returns
    ``None`` to fall back to the normal serial update/wait path.
    """
    if tree_proved is None:
        return None
    active_builder = builder
    if active_builder is None:
        if root is None or not (root / ".git").exists():
            return None
        active_builder = GitBatchBuilder(root)
    if _review_hold(repo, pr, hold_state=hold_state, hold_raw=hold_raw):
        return None
    base_sha = repo.branch_sha(pr.base_branch) or ""
    if not base_sha:
        return None
    member = BatchMember(
        number=pr.number,
        head_sha=pr.head_sha,
        branch=pr.head_branch,
        title=pr.title,
        body=pr.body,
    )
    try:
        synthesized = active_builder.synthesize(
            base_sha,
            (member,),
            base_branch=pr.base_branch,
            head_ref=repo.pr.head_ref,
        )
    except (git.GitError, OSError):
        return None
    if isinstance(synthesized, ConflictResult):
        return (
            _evict_conflict(
                repo,
                pr,
                label=label,
                urgent_label=urgent_label,
                reason=synthesized.reason,
            ),
            True,
        )
    if not isinstance(synthesized, SynthesizedBatch) or not synthesized.members:
        return None
    tip_tree = synthesized.members[-1].expected_tree
    if not tip_tree or not tree_proved(tip_tree):
        return None

    from livery.extensions.queue._batched import (
        _neutralize_skip_ci,
        _strip_security_warning_banner,
    )

    try:
        repo.pr.merge_now(
            pr.number,
            title=_neutralize_skip_ci(pr.title),
            message=_neutralize_skip_ci(_strip_security_warning_banner(pr.body)),
            expected_head=pr.head_sha,
        )
    except ForgeError as exc:
        outcome = _handle_merge_refusal(
            repo,
            pr,
            exc,
            label=label,
            urgent_label=urgent_label,
            required_context=required_context,
            forge_kind=forge_kind,
            root=root,
            flaky_lookup=flaky_lookup,
        )
        return outcome, outcome.action in ("merged", "evicted-conflict", "evicted-red")
    if root is not None and (root / ".git").exists():
        post_base = repo.branch_sha(pr.base_branch) or ""
        post_land_housekeeping(
            repo,
            root,
            base_branch=pr.base_branch,
            pre_batch_base=base_sha,
            landed_shas=(post_base,) if post_base else (),
        )
    merged_detail = f"merged into {pr.base_branch} (proved-tree fast-path)"
    if verdict.note:
        merged_detail = f"{merged_detail} ({verdict.note})"
    return (
        QueueEntry(
            pr_number=pr.number,
            action="merged",
            detail=merged_detail,
            head_sha=pr.head_sha,
        ),
        True,
    )


def _evaluate_serial_pr(
    repo: Repository,
    pr: PullRequest,
    *,
    label: str,
    urgent_label: str,
    required_context: str,
    forge_kind: str,
    root: Path | None,
    flaky_lookup: Callable[[str, str], Sequence[str]] | None,
    builder: BatchBuilder | None = None,
    tree_proved: Callable[[str], bool] | None = None,
) -> tuple[QueueEntry, bool]:
    """Evaluate one queued PR under serial rules; return ``(entry, continue_next)``."""
    hold_raw = repo.pr.merge_hold(pr.number)
    hold_state = _classify_hold(hold_raw, forge_kind=forge_kind)

    if hold_state == "conflict":
        reason = f"merge conflict ({hold_raw})" if hold_raw else "merge conflict"
        return (
            _evict_conflict(
                repo, pr, label=label, urgent_label=urgent_label, reason=reason
            ),
            True,
        )

    if hold_state in _COMPUTING_STATES:
        return (
            QueueEntry(
                pr_number=pr.number,
                action="waiting",
                detail=f"forge computing mergeability ({hold_raw})",
                head_sha=pr.head_sha,
            ),
            False,
        )

    has_proved_lookup = tree_proved is not None and (
        builder is not None or (root is not None and (root / ".git").exists())
    )
    if hold_state == "behind" or repo.pr.is_behind(pr.number):
        if has_proved_lookup:
            verdict = _check_verdict_for(
                repo,
                pr.head_sha,
                required_context=required_context,
                base_branch=pr.base_branch,
            )
            if verdict.state == "green":
                fast = _try_serial_proved_tree_merge(
                    repo,
                    pr,
                    label=label,
                    urgent_label=urgent_label,
                    required_context=required_context,
                    forge_kind=forge_kind,
                    root=root,
                    flaky_lookup=flaky_lookup,
                    builder=builder,
                    tree_proved=tree_proved,
                    hold_state=hold_state,
                    hold_raw=hold_raw,
                    verdict=verdict,
                )
                if fast is not None:
                    return fast
        entry = _update_or_evict(repo, pr, label=label, urgent_label=urgent_label)
        return entry, entry.action == "evicted-conflict"

    verdict = _check_verdict_for(
        repo,
        pr.head_sha,
        required_context=required_context,
        base_branch=pr.base_branch,
    )
    if verdict.state == "red":
        retried = _flaky_retry_entry(
            repo,
            pr,
            verdict,
            root=root,
            flaky_lookup=flaky_lookup,
        )
        if retried is not None:
            return retried, False
        return (
            _evict_red(
                repo,
                pr,
                label=label,
                urgent_label=urgent_label,
                failing=verdict.detail,
            ),
            True,
        )

    if verdict.state == "unfinished":
        if verdict.unfinished_run is not None and verdict.attempts <= 1:
            try:
                repo.checks.rerun(verdict.unfinished_run.id)
            except ForgeError:
                detail = f"unfinished check ({verdict.detail}); waiting"
            else:
                detail = f"re-running unfinished check ({verdict.detail})"
            return (
                QueueEntry(
                    pr_number=pr.number,
                    action="waiting",
                    detail=detail,
                    head_sha=pr.head_sha,
                ),
                False,
            )
        return (
            QueueEntry(
                pr_number=pr.number,
                action="held",
                detail=f"check unfinished after rerun ({verdict.detail})",
                head_sha=pr.head_sha,
            ),
            False,
        )

    if verdict.state == "pending" or hold_state == "ci-running":
        if has_proved_lookup:
            fast = _try_serial_proved_tree_merge(
                repo,
                pr,
                label=label,
                urgent_label=urgent_label,
                required_context=required_context,
                forge_kind=forge_kind,
                root=root,
                flaky_lookup=flaky_lookup,
                builder=builder,
                tree_proved=tree_proved,
                hold_state=hold_state,
                hold_raw=hold_raw,
                verdict=verdict,
            )
            if fast is not None:
                return fast
        return (
            QueueEntry(
                pr_number=pr.number,
                action="waiting",
                detail=verdict.detail or f"waiting for {required_context}",
                head_sha=pr.head_sha,
            ),
            False,
        )

    hold_reason = _review_hold(repo, pr, hold_state=hold_state, hold_raw=hold_raw)
    if hold_reason:
        return (
            QueueEntry(
                pr_number=pr.number,
                action="held",
                detail=hold_reason,
                head_sha=pr.head_sha,
            ),
            False,
        )

    from livery.extensions.queue._batched import (
        _neutralize_skip_ci,
        _strip_security_warning_banner,
    )

    has_git = root is not None and (root / ".git").exists()
    pre_base = (repo.branch_sha(pr.base_branch) or "") if has_git else ""
    try:
        repo.pr.merge_now(
            pr.number,
            title=_neutralize_skip_ci(pr.title),
            message=_neutralize_skip_ci(_strip_security_warning_banner(pr.body)),
            expected_head=pr.head_sha,
        )
    except ForgeError as exc:
        outcome = _handle_merge_refusal(
            repo,
            pr,
            exc,
            label=label,
            urgent_label=urgent_label,
            required_context=required_context,
            forge_kind=forge_kind,
            root=root,
            flaky_lookup=flaky_lookup,
        )
        return outcome, outcome.action in ("merged", "evicted-conflict", "evicted-red")

    if has_git:
        post_base = repo.branch_sha(pr.base_branch) or ""
        post_land_housekeeping(
            repo,
            root,
            base_branch=pr.base_branch,
            pre_batch_base=pre_base,
            landed_shas=(post_base,) if post_base else (),
        )
    merged_detail = f"merged into {pr.base_branch}"
    if verdict.note:
        merged_detail = f"{merged_detail} ({verdict.note})"
    return (
        QueueEntry(
            pr_number=pr.number,
            action="merged",
            detail=merged_detail,
            head_sha=pr.head_sha,
        ),
        True,
    )


def queue_tick(
    repo: Repository,
    *,
    label: str = DEFAULT_LABEL,
    urgent_label: str = DEFAULT_URGENT_LABEL,
    required_context: str = DEFAULT_REQUIRED_CONTEXT,
    base_branch: str = "main",
    forge_kind: str = "",
    root: Path | None = None,
    flaky_lookup: Callable[[str, str], Sequence[str]] | None = None,
    mode: str = DEFAULT_MODE,
    max_batch_size: int = DEFAULT_MAX_BATCH_SIZE,
    max_speculative: int = DEFAULT_MAX_SPECULATIVE,
    batch_window_seconds: int = DEFAULT_BATCH_WINDOW_SECONDS,
    batch_startup_timeout_seconds: int = DEFAULT_BATCH_STARTUP_TIMEOUT_SECONDS,
    builder: BatchBuilder | None = None,
    state_store: BatchStateStore | None = None,
    sleep: Callable[[float], None] | None = None,
    batch_flaky_lookup: BatchFlakyLookup | None = None,
    tree_proved: Callable[[str], bool] | None = None,
    check_releases: bool = True,
) -> QueueTickResult:
    """Advance the merge queue by one deterministic tick.

    Lists open pull requests carrying *urgent_label* or *label* targeting
    *base_branch* — urgent tier ahead of normal tier, ordered by label-applied
    time ascending within each tier (falling back to PR creation time and PR
    number) — and evaluates from the head:

    - **Conflict** -> comments explaining the conflict, removes queue labels,
      records ``evicted-conflict``, and continues to the next queued PR.
    - **Behind base** -> calls ``repo.pr.update_branch``, records ``updated``,
      and stops so CI can run on the new head. If the update itself reports a
      conflict, evicts the PR as ``evicted-conflict`` and continues.
    - **CI pending / running** -> records ``waiting`` and stops.
    - **CI failed / red** -> when every failing unit for ``head_sha`` is
      already flagged flaky in the proved store and the run has not yet been
      retried, triggers one bounded rerun via ``repo.checks.rerun`` and
      records ``waiting`` naming the flaky unit(s). Otherwise comments naming
      the failing context or job, removes queue labels, records
      ``evicted-red``, and continues to the next PR.
    - **Review or governance hold** -> records ``held`` and stops without
      removing the label.
    - **Up-to-date and green** -> calls ``repo.pr.merge_now``, records
      ``merged``, and continues to evaluate (and typically update) the next
      queued PR in the same tick.

    Args:
        repo: Forge repository handle.
        label: Label marking normal queue membership.
        urgent_label: Label marking urgent queue membership ahead of normal FIFO.
        required_context: Required CI check context name.
        base_branch: Target base branch to filter queued PRs by.
        forge_kind: Forge kind (``"github"``, ``"gitea"``, ``"gitlab"``, or ``""``).
        root: Optional workspace root for reading proved-store flaky records and
            persisted batch slot state.
        flaky_lookup: Optional ``(head_sha, branch) -> units`` override returning
            the failing flaky unit ids when every failing unit is flagged flaky.
        mode: Execution mode (``"serial"``, ``"batched"``, or ``"speculative"``).
        max_batch_size: Maximum PRs combined in one batch (batched/speculative).
        max_speculative: Maximum concurrent speculative trains (speculative mode).
        batch_window_seconds: In-runner settle window in seconds (``0..60``).
        batch_startup_timeout_seconds: Maximum seconds to wait for a newly pushed
            batch branch's CI workflow run to appear before expiring it.
        builder: Optional [livery.extensions.queue.BatchBuilder][] override.
        state_store: Optional [livery.extensions.queue.BatchStateStore][] override.
        sleep: Optional sleep callable for the settle window.
        batch_flaky_lookup: Optional ``(tip_sha, branch, extra_bases) -> units``
            override for batched red flaky checks.
        tree_proved: Optional ``(tree_id) -> bool`` override returning True
            when a synthesized git tree already has a green non-degraded
            ``proved/trees`` stamp across all required legs.
        check_releases: When True and *root* is provided, run the start-of-tick
            check for landed release squashes with uncut receipt tags.

    Returns:
        A [livery.extensions.queue.QueueTickResult][] describing every action
        taken and the remaining queued pull request numbers.
    """
    with _protection_cache(repo):
        if check_releases and root is not None:
            for line in check_uncut_releases(repo, root, base_branch=base_branch):
                print(line)
        if mode in ("batched", "speculative"):
            return batched_queue_tick(
                repo,
                label=label,
                urgent_label=urgent_label,
                required_context=required_context,
                base_branch=base_branch,
                forge_kind=forge_kind,
                root=root,
                max_batch_size=max_batch_size,
                max_speculative=max_speculative,
                speculative=(mode == "speculative"),
                batch_window_seconds=batch_window_seconds,
                batch_startup_timeout_seconds=batch_startup_timeout_seconds,
                builder=builder,
                state_store=state_store,
                sleep=sleep,
                flaky_lookup=flaky_lookup,
                batch_flaky_lookup=batch_flaky_lookup,
                tree_proved=tree_proved,
            )

        queued = _queued_prs(
            repo, label=label, urgent_label=urgent_label, base_branch=base_branch
        )
        if not queued:
            return QueueTickResult(actions=(), remaining=())
        for line in backfill_security_sensitive_prs(
            repo, root, queued, base_branch=base_branch
        ):
            print(line)

        check_tree_proved = (
            _make_tree_proved(root, tree_proved)
            if (tree_proved is not None or root is not None)
            else None
        )
        actions: list[QueueEntry] = []
        for index, pr in enumerate(queued):
            entry, keep_going = _evaluate_serial_pr(
                repo,
                pr,
                label=label,
                urgent_label=urgent_label,
                required_context=required_context,
                forge_kind=forge_kind,
                root=root,
                flaky_lookup=flaky_lookup,
                builder=builder,
                tree_proved=check_tree_proved,
            )
            actions.append(entry)
            if not keep_going:
                return QueueTickResult(
                    actions=tuple(actions),
                    remaining=tuple(item.number for item in queued[index:]),
                )

        return QueueTickResult(actions=tuple(actions), remaining=())


def _handle_merge_refusal(
    repo: Repository,
    pr: PullRequest,
    exc: ForgeError,
    *,
    label: str,
    urgent_label: str = DEFAULT_URGENT_LABEL,
    required_context: str,
    forge_kind: str,
    root: Path | None = None,
    flaky_lookup: Callable[[str, str], Sequence[str]] | None = None,
) -> QueueEntry:
    """Classify a ``merge_now`` refusal into its deterministic queue transition."""
    if exc.status == 409:
        refreshed = repo.pr.get(pr.number)
        if refreshed is not None and refreshed.head_sha != pr.head_sha:
            short = refreshed.head_sha[:10] if refreshed.head_sha else "unknown"
            return QueueEntry(
                pr_number=pr.number,
                action="waiting",
                detail=f"head moved to {short}; waiting for CI",
                head_sha=refreshed.head_sha,
            )
        return _evict_conflict(
            repo, pr, label=label, urgent_label=urgent_label, reason=str(exc)
        )
    if _is_conflict_error(exc):
        return _evict_conflict(
            repo, pr, label=label, urgent_label=urgent_label, reason=str(exc)
        )
    combined = repo.checks.status(pr.head_sha)
    current = repo.pr.get(pr.number) or pr
    hold = repo.pr.merge_hold(pr.number)
    classified = classify_merge_refusal(
        forge_kind,
        str(exc),
        combined=combined,
        item_state=current.state,
        merged=current.merged,
        hold=hold,
    )
    if classified.state == "merged":
        return QueueEntry(
            pr_number=pr.number,
            action="merged",
            detail=f"merged into {pr.base_branch}",
            head_sha=pr.head_sha,
        )
    if classified.state == "conflict":
        return _evict_conflict(
            repo, pr, label=label, urgent_label=urgent_label, reason=classified.message
        )
    if classified.state == "behind":
        return _update_or_evict(repo, pr, label=label, urgent_label=urgent_label)
    if classified.state == "checks-red":
        verdict = _check_verdict_for(
            repo,
            pr.head_sha,
            required_context=required_context,
            base_branch=pr.base_branch,
        )
        if verdict.state == "unfinished":
            return QueueEntry(
                pr_number=pr.number,
                action="waiting",
                detail=verdict.detail,
                head_sha=pr.head_sha,
            )
        if verdict.state == "red":
            retried = _flaky_retry_entry(
                repo,
                pr,
                verdict,
                root=root,
                flaky_lookup=flaky_lookup,
            )
            if retried is not None:
                return retried
        return _evict_red(
            repo,
            pr,
            label=label,
            urgent_label=urgent_label,
            failing=verdict.detail or classified.message,
        )
    if classified.category == "in-progress":
        return QueueEntry(
            pr_number=pr.number,
            action="waiting",
            detail=classified.message,
            head_sha=pr.head_sha,
        )
    if classified.state in _HOLD_STATES:
        return QueueEntry(
            pr_number=pr.number,
            action="held",
            detail=classified.message,
            head_sha=pr.head_sha,
        )
    raise exc


def queue_status(
    repo: Repository,
    *,
    label: str = DEFAULT_LABEL,
    urgent_label: str = DEFAULT_URGENT_LABEL,
    required_context: str = DEFAULT_REQUIRED_CONTEXT,
    base_branch: str = "main",
    forge_kind: str = "",
    root: Path | None = None,
    state_store: BatchStateStore | None = None,
    mode: str = "",
    pr_number: int | None = None,
) -> tuple[QueueStatusEntry, ...]:
    """Read-only view of queued pull requests in priority/FIFO order and their states.

    Args:
        repo: Forge repository handle.
        label: Label marking normal queue membership.
        urgent_label: Label marking urgent queue membership ahead of normal FIFO.
        required_context: Required CI check context name.
        base_branch: Target base branch to filter queued PRs by.
        forge_kind: Forge kind (``"github"``, ``"gitea"``, ``"gitlab"``, or ``""``).
        root: Optional workspace root for reading persisted batch slot state.
        state_store: Optional [livery.extensions.queue.BatchStateStore][] override.
        mode: Optional queue mode (``"speculative"`` formats slots as trains).
        pr_number: Optional single pull request number to evaluate; when given,
            computes its exact FIFO position while skipping forge checks on all
            other queued pull requests.

    Returns:
        Tuple of [livery.extensions.queue.QueueStatusEntry][] records, urgent
        tier first and oldest label-time first within each tier.
    """
    with _protection_cache(repo):
        queued = _queued_prs(
            repo, label=label, urgent_label=urgent_label, base_branch=base_branch
        )
        if pr_number is not None:
            targets = [
                (pos, pr)
                for pos, pr in enumerate(queued, start=1)
                if pr.number == pr_number
            ]
            if not targets:
                return ()
        else:
            targets = list(enumerate(queued, start=1))
        active_batches = active_batch_lookup(root=root, state_store=state_store)
        total_slots = max((idx for idx, _ in active_batches.values()), default=0)
        speculative_mode = mode == "speculative"
        slot_failures: dict[str, tuple[str, ...]] = {}
        entries: list[QueueStatusEntry] = []
        for position, pr in targets:
            hold_raw = repo.pr.merge_hold(pr.number)
            hold_state = _classify_hold(hold_raw, forge_kind=forge_kind)
            state: QueueState
            detail: str
            if hold_state == "conflict":
                state = "conflict"
                detail = (
                    f"merge conflict ({hold_raw})" if hold_raw else "merge conflict"
                )
            elif hold_state in _COMPUTING_STATES:
                state = "waiting"
                detail = f"forge computing mergeability ({hold_raw})"
            elif hold_state == "behind" or repo.pr.is_behind(pr.number):
                state = "behind"
                detail = f"behind {pr.base_branch}"
            else:
                verdict = _check_verdict_for(
                    repo,
                    pr.head_sha,
                    required_context=required_context,
                    base_branch=pr.base_branch,
                )
                if verdict.state == "red":
                    state = "red"
                    detail = verdict.detail
                elif verdict.state == "unfinished":
                    if verdict.attempts <= 1:
                        state = "waiting"
                        detail = f"unfinished check ({verdict.detail}); pending rerun"
                    else:
                        state = "held"
                        detail = f"check unfinished after rerun ({verdict.detail})"
                elif verdict.state == "pending" or hold_state == "ci-running":
                    state = "waiting"
                    detail = verdict.detail or f"waiting for {required_context}"
                else:
                    hold_reason = _review_hold(
                        repo, pr, hold_state=hold_state, hold_raw=hold_raw
                    )
                    if hold_reason:
                        state = "held"
                        detail = hold_reason
                    else:
                        state = "ready"
                        detail = f"green and up to date with {pr.base_branch}"
                        if verdict.note:
                            detail = f"{detail} ({verdict.note})"
            batch_info = active_batches.get(pr.number)
            batch_id = ""
            batch_role = ""
            watch_sha = ""
            slot_num = 0
            if batch_info is not None:
                slot_idx, slot = batch_info
                slot_num = slot_idx
                batch_id = slot.batch_id
                failing_jobs: tuple[str, ...] = ()
                if slot.status != "landing" and slot.pushed and slot.tip_sha:
                    if slot.tip_sha not in slot_failures:
                        live = _active_failing_jobs(
                            repo, slot.tip_sha, required_context=required_context
                        )
                        slot_failures[slot.tip_sha] = (
                            live.job_names if live is not None else ()
                        )
                    failing_jobs = slot_failures[slot.tip_sha]
                batch_role = _format_batch_role(
                    slot_idx,
                    slot,
                    total_slots=total_slots,
                    speculative_mode=speculative_mode,
                    failing_jobs=failing_jobs,
                )
                watch_sha = slot.tip_sha if slot.pushed else ""
                if state in ("behind", "ready"):
                    state = "waiting"
                detail = f"{batch_role} ({batch_id}) — {detail}"
            entries.append(
                QueueStatusEntry(
                    position=position,
                    pr_number=pr.number,
                    title=pr.title,
                    head_sha=pr.head_sha,
                    state=state,
                    detail=detail,
                    urgent=_is_urgent(pr, urgent_label),
                    batch_id=batch_id,
                    batch_role=batch_role,
                    watch_sha=watch_sha,
                    slot=slot_num,
                )
            )
        return tuple(entries)
