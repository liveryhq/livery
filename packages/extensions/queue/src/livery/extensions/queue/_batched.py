"""Batched and speculative merge queue state machine over ``livery.forge``.

Implements batched and speculative queue landing:

- Strict FIFO admission within priority tier (urgent PRs never mix with normal
  PRs; fork PRs always fall back to serial landing on every forge).
- Always-on pre-check: every PR must be green on its own head before joining a
  batch.
- Single-PR up-to-date fast-path (zero settle wait, zero batch branch) and
  bounded in-runner settle window (``batch_window_seconds``) for partial
  non-urgent fresh batches.
- Pure-git synthesis via [livery.extensions.queue._batch.BatchBuilder][]: base
  conflicts evict the offending PR immediately; cross-PR conflicts skip only
  the conflicting PR while keeping it queued so subsequent disjoint PRs still
  batch cleanly without false eviction.
- Sequential landing via ``repo.pr.merge_now(..., expected_head=...)`` with
  ``[skip ci]`` appended to intermediate commits ``M_1..M_{K-1}`` and omitted
  on tip ``M_K``, verifying ``repo.branch_sha(base_branch)`` before every
  merge and dispatching ``ci.yml`` on ``main`` if landing aborts mid-batch.
- Flaky-first red handling (1 bounded rerun via ``flaky_failing_units`` with
  ``extra_bases=member_bases``) followed by prefix-first binary bisect
  preserving ``parent_batch`` provenance.
- ``ci:urgent`` preemption of ``"running"`` normal batches (never interrupting
  ``"landing"`` batches).
- Speculative parallel trains (``mode = "speculative"``, up to
  ``max_speculative`` concurrent slots): downstream trains anchor on their
  predecessor's tip carrying upstream branches in ``BatchProvenance.extra_bases``,
  promote and immediately land in the same tick when already green, and
  cascade-cancel on upstream red/bisect/eviction/preemption/abort.
"""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from livery import git
from livery.extensions.queue._batch import (
    DEFAULT_BATCH_STARTUP_TIMEOUT_SECONDS,
    DEFAULT_BATCH_WINDOW_SECONDS,
    DEFAULT_MAX_BATCH_SIZE,
    DEFAULT_MAX_SPECULATIVE,
    BatchBuilder,
    BatchMember,
    BatchPriority,
    BatchState,
    BatchStateStore,
    ConflictResult,
    EvictionAction,
    EvictionRecord,
    FakeBatchBuilder,
    GitBatchBuilder,
    GitBatchStateStore,
    RedTreeRecord,
    batch_provenance_for,
    is_prose_only_paths,
)
from livery.extensions.queue._post_merge import (
    backfill_security_sensitive_prs,
    post_land_housekeeping,
)
from livery.forge import (
    ForgeError,
    Job,
    PullRequest,
    Repository,
    Run,
    Unsupported,
    classify_merge_refusal,
)
from livery.workshop import flaky_failing_units

if TYPE_CHECKING:
    from livery.extensions.queue._engine import QueueEntry, QueueTickResult

#: Transient forge recompute states retried when landing sequential batch members.
_TRANSIENT_LAND_STATES: frozenset[str] = frozenset(
    {"computing", "contexts-settling", "approvals-syncing"}
)

#: Maximum bounded retries per batch member when the forge is recomputing
#: mergeability right after the preceding batch member moved ``main``.
_LAND_MERGE_ATTEMPTS = 12

#: Callback checking whether every failing unit of a batch tip is flagged flaky.
BatchFlakyLookup = Callable[[str, str, Sequence[str]], Sequence[str]]

#: Completed job conclusions treated as a live check failure while a run is in flight.
_FAILING_JOB_CONCLUSIONS: frozenset[str] = frozenset(
    {"failure", "timed_out", "cancelled", "action_required"}
)


@dataclass(frozen=True)
class _ActiveFailure:
    """Failing completed check job(s) observed on the newest active run for a tip."""

    job_names: tuple[str, ...]
    detail: str
    run: Run | None = None
    attempts: int = 1


def _format_failing_jobs(jobs: Sequence[str], *, limit: int = 2) -> str:
    """Format failing job names concisely, capping at *limit* named jobs."""
    shown = list(dict.fromkeys(name for name in jobs if name))
    if len(shown) <= limit:
        return ", ".join(shown)
    return f"{', '.join(shown[:limit])} +{len(shown) - limit} more"


def _active_failing_jobs(
    repo: Repository,
    tip_sha: str,
    *,
    required_context: str = "",
) -> _ActiveFailure | None:
    """Return completed failing check jobs on the newest active run for *tip_sha*."""
    from livery.extensions.queue._engine import (
        _context_matches_job,
        _deciding_runs,
        _run_attempts,
    )

    if not tip_sha:
        return None
    try:
        all_runs = repo.checks.runs(head_sha=tip_sha)
    except (ForgeError, Unsupported):
        return None
    deciding = _deciding_runs(all_runs)
    if not deciding:
        return None

    fetched: list[tuple[Run, tuple[Job, ...]]] = []
    for run in deciding:
        if run.status == "completed" and run.conclusion not in _FAILING_JOB_CONCLUSIONS:
            continue
        try:
            jobs = repo.checks.jobs(run.id)
        except (ForgeError, Unsupported):
            continue
        fetched.append((run, jobs))

    if required_context:
        req_runs = [
            (run, jobs)
            for run, jobs in fetched
            if any(_context_matches_job(required_context, run, job) for job in jobs)
        ]
        if req_runs:
            fetched = req_runs

    failing_names: list[str] = []
    details: list[str] = []
    failed_runs: list[Run] = []
    for run, jobs in fetched:
        non_gate = [
            job
            for job in jobs
            if job.status == "completed"
            and job.conclusion in _FAILING_JOB_CONCLUSIONS
            and job.name != required_context
        ]
        gate = [
            job
            for job in jobs
            if job.status == "completed"
            and job.conclusion in _FAILING_JOB_CONCLUSIONS
            and job.name == required_context
        ]
        failing = non_gate or gate
        if not failing:
            continue
        failed_runs.append(run)
        run_labels: list[str] = []
        for job in failing:
            failing_names.append(job.name)
            run_labels.append(f"{job.name} ({job.conclusion})")
        details.append(f"{run.workflow}: {_format_failing_jobs(run_labels)}")

    if not failing_names:
        return None
    target_run = failed_runs[0] if len(failed_runs) == 1 else None
    attempts = _run_attempts(all_runs, target_run) if target_run is not None else 2
    return _ActiveFailure(
        job_names=tuple(dict.fromkeys(failing_names)),
        detail="; ".join(details),
        run=target_run,
        attempts=attempts,
    )


_SECURITY_WARNING_MARKER = "<!-- workshop:security-warning -->"
_SECURITY_WARNING_END = "<!-- /workshop:security-warning -->"
_SECURITY_WARNING_BLOCK_RE = re.compile(
    rf"{re.escape(_SECURITY_WARNING_MARKER)}.*?{re.escape(_SECURITY_WARNING_END)}\s*",
    re.DOTALL,
)


def _strip_security_warning_banner(body: str) -> str:
    """Remove any ``<!-- workshop:security-warning -->`` block from *body*."""
    if not body or _SECURITY_WARNING_MARKER not in body:
        return body
    return _SECURITY_WARNING_BLOCK_RE.sub("", body).lstrip("\n")


_SKIP_CI_RE = re.compile(
    r"\[(skip ci|ci skip|no ci|skip actions|actions skip)\]",
    re.IGNORECASE,
)


def _neutralize_skip_ci(text: str) -> str:
    """Replace forge skip-CI directives so a tip squash commit always runs main CI."""
    return _SKIP_CI_RE.sub(r"(\1)", text)


def _append_footer(body: str, footer: str) -> str:
    """Append *footer* after a blank line when *body* is non-empty."""
    stripped = body.rstrip()
    return f"{stripped}\n\n{footer}" if stripped else footer


def _format_batch_squash_body(
    body: str,
    *,
    batch: BatchState,
    index: int,
) -> str:
    """Format the squash commit body for *batch*'s *index*-th member.

    Single-PR batches keep *body* untouched except for neutralizing manual
    skip-CI directives so ``main`` post-merge CI always runs. Multi-PR
    batches append a one-line provenance note naming position ``x/n``,
    batch ID, PR number, and all batch member PR numbers; intermediate
    commits ``M_1..M_{K-1}`` prefix it with ``[skip ci]`` (unless *body*
    already carries ``[skip ci]``) while tip ``M_K`` neutralizes any manual
    skip-CI directive in *body* and omits ``[skip ci]``.
    """
    cleaned = _strip_security_warning_banner(body)
    total = len(batch.members)
    is_intermediate = index < total - 1
    if total <= 1:
        return _neutralize_skip_ci(cleaned)
    member = batch.members[index]
    position = index + 1
    peers = ", ".join(f"#{m.number}" for m in batch.members)
    if is_intermediate:
        if "[skip ci]" not in cleaned.lower():
            footer = (
                f"[skip ci] ({position}/{total} in batch {batch.batch_id}:"
                f" PR #{member.number}; batch: {peers})"
            )
        else:
            footer = (
                f"Merged as {position}/{total} in batch {batch.batch_id}"
                f" (PR #{member.number}; batch: {peers})"
            )
        return _append_footer(cleaned, footer)
    footer = (
        f"Merged as {position}/{total} in batch {batch.batch_id}"
        f" (PR #{member.number}; batch: {peers})"
    )
    return _append_footer(_neutralize_skip_ci(cleaned), footer)


def _cancel_active_runs(repo: Repository, tip_sha: str) -> None:
    """Cancel any non-completed CI runs on *tip_sha* (best-effort)."""
    if not tip_sha:
        return
    try:
        runs = repo.checks.runs(head_sha=tip_sha)
    except ForgeError:
        return
    for run in runs:
        if run.status != "completed":
            with contextlib.suppress(ForgeError, Unsupported):
                repo.checks.cancel_run(run.id)


def _dispatch_main_ci(repo: Repository, base_branch: str) -> None:
    """Dispatch ``ci.yml`` on *base_branch* after a partial landing abort."""
    with contextlib.suppress(ForgeError, Unsupported):
        repo.checks.dispatch("ci.yml", ref=base_branch)


def _is_batch_stale(
    repo: Repository,
    active: BatchState,
    *,
    queued_by_num: dict[int, PullRequest],
    expected_base: str,
    forge_kind: str,
) -> str:
    """Return a non-empty reason if *active* is stale, else ``""``."""
    from livery.extensions.queue._engine import _classify_hold, _review_hold

    if active.base_sha and expected_base and expected_base != active.base_sha:
        return f"base moved to {expected_base[:10]}"
    for member in active.members:
        pr = queued_by_num.get(member.number)
        if pr is None:
            return f"PR #{member.number} left the queue"
        if pr.state != "open" or pr.merged:
            return f"PR #{member.number} is no longer open"
        if pr.head_sha != member.head_sha:
            return f"PR #{member.number} head moved to {pr.head_sha[:10]}"
        hold_raw = repo.pr.merge_hold(pr.number)
        hold_state = _classify_hold(hold_raw, forge_kind=forge_kind)
        if hold_state == "conflict":
            return f"PR #{member.number} now conflicts with base"
        hold_reason = _review_hold(repo, pr, hold_state=hold_state, hold_raw=hold_raw)
        if hold_reason:
            return f"PR #{member.number} held ({hold_reason})"
    return ""


def _is_batch_startup_expired(
    repo: Repository,
    active: BatchState,
    *,
    startup_timeout_seconds: int = DEFAULT_BATCH_STARTUP_TIMEOUT_SECONDS,
    now: datetime | None = None,
) -> str:
    """Return a non-empty expiry reason if *active*'s CI run never started in time."""
    if not active.pushed or not active.created_at or startup_timeout_seconds <= 0:
        return ""
    try:
        created = datetime.fromisoformat(active.created_at.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    current_time = datetime.now(UTC) if now is None else now
    elapsed = (current_time - created).total_seconds()
    if elapsed < startup_timeout_seconds:
        return ""
    try:
        status = repo.checks.status(active.tip_sha)
        runs = repo.checks.runs(head_sha=active.tip_sha)
    except (ForgeError, Unsupported):
        return ""
    if runs or status.contexts > 0 or status.state not in ("none", "pending"):
        return ""
    return (
        f"CI workflow run never started within {int(elapsed)}s"
        f" (limit {startup_timeout_seconds}s)"
    )


def _pr_batch_lane(
    repo: Repository,
    pr: PullRequest,
    *,
    base_sha: str,
    builder: BatchBuilder | None,
    root: Path | None,
) -> Literal["prose", "code"]:
    """Classify *pr* into the ``"prose"`` fast lane or ``"code"`` standard lane."""
    paths: frozenset[str] | None = None
    head_ref = repo.pr.head_ref(pr.number)
    if isinstance(builder, (FakeBatchBuilder, GitBatchBuilder)):
        paths = builder.changed_paths(base_sha, pr, head_ref=head_ref)
    elif root is not None and (root / ".git").exists() and base_sha:
        paths = GitBatchBuilder(root).changed_paths(base_sha, pr, head_ref=head_ref)
    if paths and is_prose_only_paths(paths):
        return "prose"
    return "code"


def _cancel_slots(
    repo: Repository,
    to_cancel: Sequence[BatchState],
    *,
    builder: BatchBuilder,
    cancel_runs: bool = True,
) -> None:
    """Cancel active CI runs and delete remote branches for *to_cancel*."""
    for slot in to_cancel:
        if not slot.pushed:
            continue
        if cancel_runs:
            _cancel_active_runs(repo, slot.tip_sha)
        builder.delete_branch(slot.branch)


def _write_slots(
    state_store: BatchStateStore,
    slots: Sequence[BatchState],
    *,
    message: str,
) -> None:
    """Persist *slots* while preserving recorded recent evictions and red trees."""
    with state_store.listed():
        state_store.write(state_store.read().with_slots(slots), message=message)


def _record_eviction(state_store: BatchStateStore, entry: QueueEntry) -> None:
    """Persist an `EvictionRecord` for an evicted PR into ``state_store``."""
    if entry.action not in ("evicted-conflict", "evicted-red") or not entry.head_sha:
        return
    action: EvictionAction = (
        "evicted-conflict" if entry.action == "evicted-conflict" else "evicted-red"
    )
    record = EvictionRecord(
        pr_number=entry.pr_number,
        head_sha=entry.head_sha,
        action=action,
        reason=entry.detail,
        evicted_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    with state_store.listed():
        state_store.write(
            state_store.read().with_eviction(record),
            message=f"queue: recorded {action} for PR #{entry.pr_number}",
        )


def _record_red_tree(
    state_store: BatchStateStore,
    active: BatchState,
    *,
    detail: str,
) -> None:
    """Persist *active*'s synthesized tip tree as known red in ``state_store``."""
    tip_tree = active.expected_trees[-1] if active.expected_trees else ""
    if not tip_tree:
        return
    record = RedTreeRecord(
        tree=tip_tree,
        batch_branch=active.branch,
        parent_batch=active.parent_batch,
        extra_bases=active.extra_bases,
        detail=detail,
        recorded_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    with state_store.listed():
        state_store.write(
            state_store.read().with_red_tree(record),
            message=f"queue: recorded red tree {tip_tree[:12]} ({active.batch_id})",
        )


def _prune_queued(
    queued: Sequence[PullRequest],
    actions: Sequence[QueueEntry],
    *,
    extra_removed: Sequence[int] = (),
) -> list[PullRequest]:
    """Drop PRs already merged or evicted in *actions* or *extra_removed*."""
    removed = set(extra_removed)
    for entry in actions:
        if entry.action in ("merged", "evicted-conflict", "evicted-red"):
            removed.add(entry.pr_number)
    if not removed:
        return list(queued)
    return [pr for pr in queued if pr.number not in removed]


def _has_ready_urgent_pr(
    repo: Repository,
    queued: Sequence[PullRequest],
    *,
    urgent_label: str,
    required_context: str,
    forge_kind: str,
) -> bool:
    """Return True only when the FIFO head urgent PR is merge-ready.

    An urgent PR preempts a running normal batch only when it is open, free of
    merge conflicts and forge recompute states, green on required CI checks,
    and free of review or governance holds.
    """
    from livery.extensions.queue._engine import (
        _COMPUTING_STATES,
        _HOLD_STATES,
        _check_verdict_for,
        _classify_hold,
        _is_urgent,
        _review_hold,
    )

    if not queued or not _is_urgent(queued[0], urgent_label):
        return False
    pr = queued[0]
    if pr.state != "open" or pr.merged:
        return False
    hold_raw = repo.pr.merge_hold(pr.number)
    hold_state = _classify_hold(hold_raw, forge_kind=forge_kind)
    if (
        hold_state in ("conflict", "ci-running")
        or hold_state in _COMPUTING_STATES
        or hold_state in _HOLD_STATES
    ):
        return False
    verdict = _check_verdict_for(
        repo,
        pr.head_sha,
        required_context=required_context,
        base_branch=pr.base_branch,
    )
    if verdict.state != "green":
        return False
    return not _review_hold(repo, pr, hold_state=hold_state, hold_raw=hold_raw)


def _retire_slots(
    repo: Repository,
    active: BatchState,
    downstream: Sequence[BatchState],
    *,
    builder: BatchBuilder,
    state_store: BatchStateStore,
    cancel_runs: bool,
    reason: str,
) -> None:
    """Retire *active* and cascade-cancel any *downstream* speculative slots."""
    if active.pushed:
        if cancel_runs:
            _cancel_active_runs(repo, active.tip_sha)
        builder.delete_branch(active.branch)
    if downstream:
        _cancel_slots(repo, downstream, builder=builder, cancel_runs=True)
    with state_store.listed():
        if state_store.read().slots:
            _write_slots(
                state_store,
                (),
                message=f"queue: cleared batch {active.batch_id} ({reason})",
            )


def _format_batch_role(
    slot_index: int,
    batch: BatchState,
    *,
    total_slots: int = 1,
    speculative_mode: bool = False,
    failing_jobs: Sequence[str] = (),
) -> str:
    """Human-readable badge for a PR inside an active batch or train slot."""
    count = len(batch.members)
    noun = "PR" if count == 1 else "PRs"
    use_train = speculative_mode or total_slots > 1 or slot_index > 1
    kind = "train" if use_train else "batch"
    phase: str
    if batch.status == "landing":
        phase = "landing"
    elif failing_jobs:
        summary = _format_failing_jobs(failing_jobs)
        if slot_index > 1:
            phase = f"speculative, failing: {summary}"
        elif batch.parent_batch:
            phase = f"bisecting, failing: {summary}"
        else:
            phase = f"failing: {summary}"
    elif slot_index > 1:
        phase = "speculative"
    elif batch.parent_batch:
        phase = "bisecting"
    else:
        phase = "running"
    return f"{kind} #{slot_index} [{count} {noun}, {phase}]"


def _serial_step_for_fork(
    repo: Repository,
    pr: PullRequest,
    *,
    label: str,
    urgent_label: str,
    required_context: str,
    forge_kind: str,
    root: Path | None,
    flaky_lookup: Callable[[str, str], Sequence[str]] | None,
) -> tuple[QueueEntry, bool]:
    """Run one serial step for a fork PR (never pushed onto ``livery-queue/*``)."""
    from livery.extensions.queue._engine import _evaluate_serial_pr

    return _evaluate_serial_pr(
        repo,
        pr,
        label=label,
        urgent_label=urgent_label,
        required_context=required_context,
        forge_kind=forge_kind,
        root=root,
        flaky_lookup=flaky_lookup,
    )


def _merge_member_with_settle(
    repo: Repository,
    member: BatchMember,
    *,
    base_branch: str,
    expected_main: str,
    title: str,
    message: str,
    forge_kind: str,
    sleep: Callable[[float], None],
) -> None:
    """Call ``merge_now`` for *member*, retrying transient forge recomputes.

    After landing member ``i`` moves *base_branch*, Gitea, GitLab, and GitHub
    briefly mark open PR ``i + 1`` as recomputing mergeability (answering 405
    "Please try again later" on Gitea, 422 ``checking`` on GitLab, or 405
    ``unknown`` on GitHub) for ~0.2-3s. Retries briefly while the classified
    refusal is an in-progress settle state, *base_branch* has not moved
    out-of-band, and *member*'s head SHA has not changed.
    """
    for attempt in range(1, _LAND_MERGE_ATTEMPTS + 1):
        try:
            repo.pr.merge_now(
                member.number,
                title=title,
                message=message,
                expected_head=member.head_sha,
            )
            return
        except ForgeError as exc:
            refreshed = repo.pr.get(member.number)
            if refreshed is not None and refreshed.merged:
                return
            if (
                attempt >= _LAND_MERGE_ATTEMPTS
                or refreshed is None
                or refreshed.head_sha != member.head_sha
            ):
                raise
            current_main = repo.branch_sha(base_branch) or ""
            if expected_main and current_main and current_main != expected_main:
                raise
            try:
                hold = repo.pr.merge_hold(member.number)
                combined = repo.checks.status(member.head_sha)
                classified = classify_merge_refusal(
                    forge_kind,
                    str(exc),
                    combined=combined,
                    item_state=refreshed.state,
                    merged=refreshed.merged,
                    hold=hold,
                )
            except ForgeError:
                raise exc from None
            if classified.state not in _TRANSIENT_LAND_STATES:
                raise
            sleep(min(0.5 * attempt, 2.0))


def _land_batch(
    repo: Repository,
    active: BatchState,
    *,
    base_branch: str,
    builder: BatchBuilder,
    state_store: BatchStateStore,
    label: str,
    urgent_label: str,
    forge_kind: str = "",
    sleep: Callable[[float], None] = time.sleep,
    downstream_slots: Sequence[BatchState] = (),
    note: str = "",
    root: Path | None = None,
) -> tuple[list[QueueEntry], bool]:
    """Land each member of green *active* in order via ``merge_now``.

    Appends ``[skip ci]`` to intermediate squash bodies ``M_1..M_{K-1}`` and
    omits it on tip ``M_K``. Verifies ``repo.branch_sha(base_branch)`` before
    every merge; if ``main`` moved out-of-band or a PR head raced mid-landing,
    dispatches ``ci.yml`` on *base_branch* when >= 1 intermediate commit
    already landed, cancels any *downstream_slots*, clears state, and returns
    ``aborted=True``.
    """
    from livery.extensions.queue._engine import QueueEntry, _evict_conflict

    actions: list[QueueEntry] = []
    resumed = active.status == "landing"
    if not resumed:
        landing = replace(active, status="landing")
        _write_slots(
            state_store,
            (landing, *downstream_slots),
            message=f"queue: landing batch {active.batch_id}",
        )
    else:
        landing = active

    pre_batch_base = landing.base_sha
    expected_main = landing.base_sha
    landed_count = 0
    landed_shas: list[str] = []
    checked_resumed_stale = False
    for index, member in enumerate(landing.members):
        live_pr = repo.pr.get(member.number)
        if live_pr is not None and live_pr.merged:
            landed_count += 1
            current_after = repo.branch_sha(base_branch) or ""
            if current_after:
                expected_main = current_after
                if not landed_shas or landed_shas[-1] != current_after:
                    landed_shas.append(current_after)
            continue

        current_main = repo.branch_sha(base_branch) or ""
        if expected_main and current_main and current_main != expected_main:
            if landed_count > 0:
                _dispatch_main_ci(repo, base_branch)
            _retire_slots(
                repo,
                landing,
                downstream_slots,
                builder=builder,
                state_store=state_store,
                cancel_runs=False,
                reason="base moved mid-landing",
            )
            actions.append(
                QueueEntry(
                    pr_number=member.number,
                    action="waiting",
                    detail=(
                        f"{base_branch} moved mid-landing ({current_main[:10]});"
                        " re-batching remaining PRs"
                    ),
                    head_sha=member.head_sha,
                )
            )
            return actions, True

        if resumed and not checked_resumed_stale:
            checked_resumed_stale = True
            remaining_members = landing.members[index:]
            live_queued: dict[int, PullRequest] = {}
            for rem in remaining_members:
                rem_pr = (
                    live_pr if rem.number == member.number else repo.pr.get(rem.number)
                )
                if rem_pr is None:
                    continue
                has_queue_label = (bool(label) and label in rem_pr.labels) or (
                    bool(urgent_label) and urgent_label in rem_pr.labels
                )
                if has_queue_label:
                    live_queued[rem.number] = rem_pr
            remaining_sub = replace(
                landing,
                base_sha=expected_main,
                members=remaining_members,
            )
            stale_reason = _is_batch_stale(
                repo,
                remaining_sub,
                queued_by_num=live_queued,
                expected_base=current_main if expected_main else "",
                forge_kind=forge_kind,
            )
            if stale_reason:
                if landed_count > 0:
                    _dispatch_main_ci(repo, base_branch)
                _retire_slots(
                    repo,
                    landing,
                    downstream_slots,
                    builder=builder,
                    state_store=state_store,
                    cancel_runs=False,
                    reason=stale_reason,
                )
                if (
                    stale_reason == f"PR #{member.number} now conflicts with base"
                    and live_pr is not None
                ):
                    evicted = _evict_conflict(
                        repo,
                        live_pr,
                        label=label,
                        urgent_label=urgent_label,
                        reason=stale_reason,
                    )
                    _record_eviction(state_store, evicted)
                    actions.append(evicted)
                else:
                    actions.append(
                        QueueEntry(
                            pr_number=member.number,
                            action="waiting",
                            detail=(
                                f"{stale_reason} mid-landing; re-batching remaining PRs"
                            ),
                            head_sha=(
                                live_pr.head_sha
                                if live_pr is not None
                                else member.head_sha
                            ),
                        )
                    )
                return actions, True

        is_intermediate = index < len(landing.members) - 1
        squash_title = (
            member.title if is_intermediate else _neutralize_skip_ci(member.title)
        )
        squash_body = _format_batch_squash_body(member.body, batch=landing, index=index)
        try:
            _merge_member_with_settle(
                repo,
                member,
                base_branch=base_branch,
                expected_main=expected_main,
                title=squash_title,
                message=squash_body,
                forge_kind=forge_kind,
                sleep=sleep,
            )
        except ForgeError as exc:
            if landed_count > 0:
                _dispatch_main_ci(repo, base_branch)
            _retire_slots(
                repo,
                landing,
                downstream_slots,
                builder=builder,
                state_store=state_store,
                cancel_runs=False,
                reason="merge refused mid-landing",
            )
            refreshed = repo.pr.get(member.number)
            if (
                exc.status == 409
                and refreshed is not None
                and refreshed.head_sha != member.head_sha
            ):
                actions.append(
                    QueueEntry(
                        pr_number=member.number,
                        action="waiting",
                        detail=(
                            f"head moved to {refreshed.head_sha[:10]} mid-landing;"
                            " re-batching"
                        ),
                        head_sha=refreshed.head_sha,
                    )
                )
            elif exc.status == 409 and live_pr is not None:
                evicted = _evict_conflict(
                    repo,
                    live_pr,
                    label=label,
                    urgent_label=urgent_label,
                    reason=str(exc),
                )
                _record_eviction(state_store, evicted)
                actions.append(evicted)
            else:
                actions.append(
                    QueueEntry(
                        pr_number=member.number,
                        action="waiting",
                        detail=f"landing paused on PR #{member.number}: {exc}",
                        head_sha=member.head_sha,
                    )
                )
            return actions, True

        landed_count += 1
        expected_main = repo.branch_sha(base_branch) or ""
        if expected_main:
            landed_shas.append(expected_main)
        landed_detail = f"merged into {base_branch} (batch {landing.batch_id})"
        if note:
            landed_detail = f"{landed_detail} ({note})"
        actions.append(
            QueueEntry(
                pr_number=member.number,
                action="merged",
                detail=landed_detail,
                head_sha=member.head_sha,
            )
        )

    if landing.pushed:
        builder.delete_branch(landing.branch)
    if not downstream_slots:
        landed = f"landed {landed_count} PR(s)"
        with state_store.listed():
            if state_store.read().slots:
                _write_slots(
                    state_store,
                    (),
                    message=f"queue: cleared batch {landing.batch_id} ({landed})",
                )
    if landed_count > 0:
        post_land_housekeeping(
            repo,
            root,
            base_branch=base_branch,
            pre_batch_base=pre_batch_base,
            landed_shas=tuple(landed_shas),
            batch_branch=landing.branch,
            batch_tip_sha=landing.tip_sha,
            batch_pushed=landing.pushed,
        )
    return actions, False


def _launch_batch_outcome(
    repo: Repository,
    *,
    base_sha: str,
    base_branch: str,
    candidates: Sequence[PullRequest],
    priority: BatchPriority,
    parent_batch: str,
    builder: BatchBuilder,
    state_store: BatchStateStore,
    label: str,
    urgent_label: str,
    actions: list[QueueEntry],
    existing_slots: Sequence[BatchState] = (),
    extra_bases: tuple[str, ...] = (),
    main_sha: str = "",
    main_branch: str = "",
    upstream_members: Sequence[int] = (),
    speculative_mode: bool = False,
    tree_proved: Callable[[str], bool] | None = None,
    forge_kind: str = "",
    sleep: Callable[[float], None] = time.sleep,
    root: Path | None = None,
) -> tuple[BatchState | None, bool]:
    """Synthesize a candidate batch, applying known-red and proved-tree fast-paths.

    Returns ``(launched_slot, aborted)``. When a leading slot's synthesized
    tree is already proved in ``proved/trees``, lands it immediately without
    pushing a ``livery-queue/*`` branch and returns ``(None, aborted)``. When a
    synthesized tree is already recorded red in ``state_store``, avoids
    re-testing it by bisecting immediately (or evicting a size-1 culprit on a
    leading slot).
    """
    from livery.extensions.queue._engine import (
        QueueEntry,
        _evict_conflict,
        _evict_red,
    )

    pr_by_num = {pr.number: pr for pr in candidates}
    members = [
        BatchMember(
            number=pr.number,
            head_sha=pr.head_sha,
            branch=pr.head_branch,
            title=pr.title,
            body=pr.body,
        )
        for pr in candidates
    ]
    cur_parent = parent_batch
    cur_extra = extra_bases

    while members:
        try:
            synthesized = builder.synthesize(
                base_sha,
                members,
                base_branch=base_branch,
                head_ref=repo.pr.head_ref,
                main_sha=main_sha,
                main_branch=main_branch or base_branch,
                upstream_members=upstream_members,
            )
        except (git.GitError, OSError) as exc:
            if not existing_slots:
                actions.append(
                    QueueEntry(
                        pr_number=members[0].number,
                        action="waiting",
                        detail=(
                            "transient git fetch error while"
                            f" synthesizing batch ({exc})"
                        ),
                        head_sha=members[0].head_sha,
                    )
                )
            return None, True
        if isinstance(synthesized, ConflictResult):
            if synthesized.kind == "base-conflict":
                offending = pr_by_num.get(synthesized.pr_number)
                if offending is not None:
                    evicted = _evict_conflict(
                        repo,
                        offending,
                        label=label,
                        urgent_label=urgent_label,
                        reason=synthesized.reason,
                    )
                    _record_eviction(state_store, evicted)
                    actions.append(evicted)
            next_members = [m for m in members if m.number != synthesized.pr_number]
            if len(next_members) == len(members):
                break
            members = next_members
            continue

        tip_tree = synthesized.members[-1].expected_tree if synthesized.members else ""
        # Skip re-testing synthesized trees already recorded red.
        red_rec = state_store.read().red_tree_for(tip_tree) if tip_tree else None
        if red_rec is not None:
            if len(members) > 1:
                mid = (len(members) + 1) // 2
                merged_extra: list[str] = []
                if (
                    red_rec.batch_branch
                    and cur_parent
                    and cur_parent != red_rec.batch_branch
                ):
                    merged_extra.append(cur_parent)
                if red_rec.parent_batch:
                    merged_extra.append(red_rec.parent_batch)
                merged_extra.extend(red_rec.extra_bases)
                merged_extra.extend(cur_extra)
                cur_parent = red_rec.batch_branch or cur_parent
                cur_extra = tuple(
                    dict.fromkeys(b for b in merged_extra if b and b != cur_parent)
                )
                members = members[:mid]
                continue
            if not existing_slots:
                culprit = pr_by_num[members[0].number]
                reason = (
                    red_rec.detail
                    or f"synthesized tree {tip_tree[:12]} already recorded red"
                )
                evicted_red = _evict_red(
                    repo,
                    culprit,
                    label=label,
                    urgent_label=urgent_label,
                    failing=reason,
                )
                _record_eviction(state_store, evicted_red)
                actions.append(evicted_red)
            return None, False

        is_proved = tree_proved is not None and bool(tip_tree) and tree_proved(tip_tree)
        if is_proved and not existing_slots:
            fast_batch = BatchState(
                batch_id=synthesized.batch_id,
                branch=synthesized.branch,
                base_sha=synthesized.base_sha,
                tip_sha=synthesized.tip_sha,
                status="landing",
                members=synthesized.members,
                priority=priority,
                parent_batch=cur_parent,
                extra_bases=cur_extra,
                flaky_retried=False,
                created_at=datetime.now(UTC).isoformat(timespec="seconds"),
                pushed=False,
            )
            landed_actions, aborted = _land_batch(
                repo,
                fast_batch,
                base_branch=base_branch,
                builder=builder,
                state_store=state_store,
                label=label,
                urgent_label=urgent_label,
                forge_kind=forge_kind,
                sleep=sleep,
                downstream_slots=(),
                note="proved-tree fast-path",
                root=root,
            )
            actions.extend(landed_actions)
            return None, aborted

        batch = BatchState(
            batch_id=synthesized.batch_id,
            branch=synthesized.branch,
            base_sha=synthesized.base_sha,
            tip_sha=synthesized.tip_sha,
            status="running",
            members=synthesized.members,
            priority=priority,
            parent_batch=cur_parent,
            extra_bases=cur_extra,
            flaky_retried=False,
            created_at=datetime.now(UTC).isoformat(timespec="seconds"),
            pushed=not is_proved,
        )
        new_slots = (*existing_slots, batch)
        slot_index = len(new_slots)
        with state_store.listed():
            if batch.pushed:
                state_store.write_provenance(batch_provenance_for(batch))
                builder.push_branch(batch.branch, batch.tip_sha)
            _write_slots(
                state_store,
                new_slots,
                message=(
                    f"queue: started slot {slot_index} batch {batch.batch_id}"
                    f" ({len(batch.members)} PR(s))"
                ),
            )
        role = _format_batch_role(
            slot_index,
            batch,
            total_slots=len(new_slots),
            speculative_mode=speculative_mode,
        )
        suffix = (
            f" (proved tree {tip_tree[:12]}, awaiting upstream)"
            if not batch.pushed
            else f" on {batch.branch} ({batch.batch_id})"
        )
        actions.append(
            QueueEntry(
                pr_number=batch.members[0].number,
                action="waiting",
                detail=f"{role}{suffix}",
                head_sha=batch.tip_sha,
            )
        )
        return batch, False
    return None, False


def _launch_batch(
    repo: Repository,
    *,
    base_sha: str,
    base_branch: str,
    candidates: Sequence[PullRequest],
    priority: BatchPriority,
    parent_batch: str,
    builder: BatchBuilder,
    state_store: BatchStateStore,
    label: str,
    urgent_label: str,
    actions: list[QueueEntry],
    existing_slots: Sequence[BatchState] = (),
    extra_bases: tuple[str, ...] = (),
    main_sha: str = "",
    main_branch: str = "",
    upstream_members: Sequence[int] = (),
    speculative_mode: bool = False,
    tree_proved: Callable[[str], bool] | None = None,
    forge_kind: str = "",
    sleep: Callable[[float], None] = time.sleep,
    root: Path | None = None,
) -> BatchState | None:
    """Synthesize, record provenance, push, and persist a new active batch slot."""
    launched, _aborted = _launch_batch_outcome(
        repo,
        base_sha=base_sha,
        base_branch=base_branch,
        candidates=candidates,
        priority=priority,
        parent_batch=parent_batch,
        builder=builder,
        state_store=state_store,
        label=label,
        urgent_label=urgent_label,
        actions=actions,
        existing_slots=existing_slots,
        extra_bases=extra_bases,
        main_sha=main_sha,
        main_branch=main_branch,
        upstream_members=upstream_members,
        speculative_mode=speculative_mode,
        tree_proved=tree_proved,
        forge_kind=forge_kind,
        sleep=sleep,
        root=root,
    )
    return launched


def _collect_ready_prefix(
    repo: Repository,
    queued: Sequence[PullRequest],
    *,
    max_batch_size: int,
    label: str,
    urgent_label: str,
    required_context: str,
    forge_kind: str,
    root: Path | None,
    flaky_lookup: Callable[[str, str], Sequence[str]] | None,
    actions: list[QueueEntry],
    state_store: BatchStateStore | None = None,
    emit_head_wait: bool = True,
    builder: BatchBuilder | None = None,
    base_sha: str = "",
    lane_boundary: list[bool] | None = None,
) -> tuple[list[PullRequest], bool]:
    """Collect the longest ready same-tier same-lane non-fork FIFO prefix.

    When *emit_head_wait* is True (leading slot), evicts base conflicts and red
    pre-checks along the way (continuing to the next queued PR), and stops
    cleanly at the first pending, held, computing, different-tier,
    different-lane (pure prose/docs vs code/manifest), or fork PR so FIFO order
    is strictly preserved and pure prose/docs PRs are never mixed into heavy
    code batches. When *emit_head_wait* is False (speculative downstream
    fill-up), stops cleanly at any non-ready PR without emitting top-level
    actions or side effects on non-head PRs.

    Returns ``(ready_prs, halted_with_head_entry)``.
    """
    from livery.extensions.queue._engine import (
        _COMPUTING_STATES,
        QueueEntry,
        _check_verdict_for,
        _classify_hold,
        _evict_conflict,
        _evict_red,
        _flaky_retry_entry,
        _is_urgent,
        _review_hold,
    )

    if not queued:
        return [], False
    head_urgent = _is_urgent(queued[0], urgent_label)
    ready: list[PullRequest] = []
    batch_lane: Literal["prose", "code"] | None = None

    for pr in queued:
        if len(ready) >= max_batch_size:
            break
        if _is_urgent(pr, urgent_label) != head_urgent:
            break
        if pr.is_fork:
            break
        if batch_lane is not None:
            cand_lane = _pr_batch_lane(
                repo, pr, base_sha=base_sha, builder=builder, root=root
            )
            if cand_lane != batch_lane:
                if lane_boundary is not None:
                    lane_boundary.append(True)
                break

        hold_raw = repo.pr.merge_hold(pr.number)
        hold_state = _classify_hold(hold_raw, forge_kind=forge_kind)
        if hold_state == "conflict":
            if not emit_head_wait:
                break
            reason = f"merge conflict ({hold_raw})" if hold_raw else "merge conflict"
            evicted = _evict_conflict(
                repo, pr, label=label, urgent_label=urgent_label, reason=reason
            )
            if state_store is not None:
                _record_eviction(state_store, evicted)
            actions.append(evicted)
            continue
        if hold_state in _COMPUTING_STATES:
            if not ready and emit_head_wait:
                actions.append(
                    QueueEntry(
                        pr_number=pr.number,
                        action="waiting",
                        detail=f"forge computing mergeability ({hold_raw})",
                        head_sha=pr.head_sha,
                    )
                )
                return [], True
            break

        verdict = _check_verdict_for(
            repo,
            pr.head_sha,
            required_context=required_context,
            base_branch=pr.base_branch,
        )
        if verdict.state == "red":
            if not emit_head_wait:
                break
            retried = _flaky_retry_entry(
                repo, pr, verdict, root=root, flaky_lookup=flaky_lookup
            )
            if retried is not None:
                if not ready:
                    actions.append(retried)
                    return [], True
                break
            evicted_red = _evict_red(
                repo,
                pr,
                label=label,
                urgent_label=urgent_label,
                failing=verdict.detail,
            )
            if state_store is not None:
                _record_eviction(state_store, evicted_red)
            actions.append(evicted_red)
            continue
        if verdict.state == "unfinished":
            if not ready and emit_head_wait:
                if verdict.unfinished_run is not None and verdict.attempts <= 1:
                    try:
                        repo.checks.rerun(verdict.unfinished_run.id)
                    except ForgeError:
                        detail = f"unfinished check ({verdict.detail}); waiting"
                    else:
                        detail = f"re-running unfinished check ({verdict.detail})"
                    actions.append(
                        QueueEntry(pr.number, "waiting", detail, pr.head_sha)
                    )
                else:
                    actions.append(
                        QueueEntry(
                            pr.number,
                            "held",
                            f"check unfinished after rerun ({verdict.detail})",
                            pr.head_sha,
                        )
                    )
                return [], True
            break
        if verdict.state == "pending" or hold_state == "ci-running":
            if not ready and emit_head_wait:
                actions.append(
                    QueueEntry(
                        pr_number=pr.number,
                        action="waiting",
                        detail=verdict.detail or f"waiting for {required_context}",
                        head_sha=pr.head_sha,
                    )
                )
                return [], True
            break

        # Evaluate review/governance holds AFTER check verdicts are green:
        # GitHub reports mergeable_state="blocked" whenever a required check is
        # pending, cancelled, or red, so checking _review_hold first would hold
        # instead of waiting, auto-rerunning unfinished shards, or evicting red.
        hold_reason = _review_hold(repo, pr, hold_state=hold_state, hold_raw=hold_raw)
        if hold_reason:
            if not ready and emit_head_wait:
                actions.append(
                    QueueEntry(
                        pr_number=pr.number,
                        action="held",
                        detail=hold_reason,
                        head_sha=pr.head_sha,
                    )
                )
                return [], True
            break

        if batch_lane is None:
            batch_lane = _pr_batch_lane(
                repo, pr, base_sha=base_sha, builder=builder, root=root
            )
        ready.append(pr)

    return ready, False


def _lookup_batch_flaky(
    active: BatchState,
    *,
    root: Path | None,
    flaky_lookup: Callable[[str, str], Sequence[str]] | None,
    batch_flaky_lookup: BatchFlakyLookup | None,
) -> tuple[str, ...]:
    """Look up flaky failing units for *active* including member & extra bases."""
    extra = tuple(dict.fromkeys((*active.member_bases, *active.extra_bases)))
    if batch_flaky_lookup is not None:
        return tuple(batch_flaky_lookup(active.tip_sha, active.branch, extra))
    if flaky_lookup is not None:
        return tuple(flaky_lookup(active.tip_sha, active.branch))
    if root is not None:
        return flaky_failing_units(
            root,
            active.tip_sha,
            branch=active.branch,
            extra_bases=extra,
        )
    return ()


def _fill_speculative_slots(
    repo: Repository,
    active_slots: list[BatchState],
    *,
    queued: Sequence[PullRequest],
    max_slots: int,
    max_batch_size: int,
    label: str,
    urgent_label: str,
    required_context: str,
    base_branch: str,
    forge_kind: str,
    root: Path | None,
    builder: BatchBuilder,
    state_store: BatchStateStore,
    flaky_lookup: Callable[[str, str], Sequence[str]] | None,
    actions: list[QueueEntry],
    tree_proved: Callable[[str], bool] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Open downstream speculative trains up to *max_slots* while eligible PRs wait.

    Never opens speculative slots behind a bisecting, landing, or unpushed
    proved-tree lead slot, never mixes urgent and normal tiers across slots,
    never includes or skips past a fork PR, and skips conflicting PRs without
    evicting them when a candidate has a cross-PR conflict against an upstream
    slot (stopping if no non-conflicting candidates remain).
    """
    from livery.extensions.queue._engine import _is_urgent

    if not active_slots or len(active_slots) >= max_slots:
        return
    lead = active_slots[0]
    if lead.status != "running" or lead.parent_batch:
        return

    tier_urgent = lead.priority == "urgent"
    if not tier_urgent and _has_ready_urgent_pr(
        repo,
        queued,
        urgent_label=urgent_label,
        required_context=required_context,
        forge_kind=forge_kind,
    ):
        return
    while len(active_slots) < max_slots:
        prev = active_slots[-1]
        if not prev.pushed:
            break
        assigned = {member.number for slot in active_slots for member in slot.members}
        remaining = [pr for pr in queued if pr.number not in assigned]
        if not remaining:
            break
        if _is_urgent(remaining[0], urgent_label) != tier_urgent:
            break
        if remaining[0].is_fork:
            break

        current_main = repo.branch_sha(base_branch) or lead.base_sha
        ready, _halted = _collect_ready_prefix(
            repo,
            remaining,
            max_batch_size=max_batch_size,
            label=label,
            urgent_label=urgent_label,
            required_context=required_context,
            forge_kind=forge_kind,
            root=root,
            flaky_lookup=flaky_lookup,
            actions=actions,
            emit_head_wait=False,
            builder=builder,
            base_sha=current_main,
        )
        if not ready:
            break

        extra_bases = tuple(
            dict.fromkeys(
                base
                for slot in active_slots
                for base in (slot.branch, *slot.member_bases)
            )
        )
        upstream_members = tuple(
            member.number for slot in active_slots for member in slot.members
        )
        launched, _aborted = _launch_batch_outcome(
            repo,
            base_sha=prev.tip_sha,
            base_branch=prev.branch,
            candidates=ready,
            priority=lead.priority,
            parent_batch="",
            builder=builder,
            state_store=state_store,
            label=label,
            urgent_label=urgent_label,
            actions=actions,
            existing_slots=active_slots,
            extra_bases=extra_bases,
            main_sha=current_main,
            main_branch=base_branch,
            upstream_members=upstream_members,
            speculative_mode=True,
            tree_proved=tree_proved,
            forge_kind=forge_kind,
            sleep=sleep,
            root=root,
        )
        if launched is None:
            break
        active_slots.append(launched)


def batched_queue_tick(
    repo: Repository,
    *,
    label: str,
    urgent_label: str,
    required_context: str,
    base_branch: str,
    forge_kind: str = "",
    root: Path | None = None,
    max_batch_size: int = DEFAULT_MAX_BATCH_SIZE,
    max_speculative: int = DEFAULT_MAX_SPECULATIVE,
    speculative: bool = False,
    batch_window_seconds: int = DEFAULT_BATCH_WINDOW_SECONDS,
    batch_startup_timeout_seconds: int = DEFAULT_BATCH_STARTUP_TIMEOUT_SECONDS,
    builder: BatchBuilder | None = None,
    state_store: BatchStateStore | None = None,
    sleep: Callable[[float], None] | None = None,
    flaky_lookup: Callable[[str, str], Sequence[str]] | None = None,
    batch_flaky_lookup: BatchFlakyLookup | None = None,
    tree_proved: Callable[[str], bool] | None = None,
) -> QueueTickResult:
    """Advance the batched or speculative merge queue by one deterministic tick."""
    from livery.extensions.queue._engine import (
        QueueEntry,
        QueueTickResult,
        _check_verdict_for,
        _evict_red,
        _format_flaky_units,
        _handle_merge_refusal,
        _is_urgent,
        _make_tree_proved,
        _protection_cache,
        _queued_prs,
    )

    if builder is None:
        if root is None:
            raise ValueError("batched mode requires root or an explicit BatchBuilder")
        builder = GitBatchBuilder(root)
    if state_store is None:
        if root is None:
            raise ValueError(
                "batched mode requires root or an explicit BatchStateStore"
            )
        state_store = GitBatchStateStore(root)
    pause = time.sleep if sleep is None else sleep
    max_slots = max(1, max_speculative) if speculative else 1
    check_tree_proved = _make_tree_proved(root, tree_proved)

    actions: list[QueueEntry] = []

    with _protection_cache(repo):
        # 1. Reconcile active slot(s) first (loop handles promotion & cascade).
        state = state_store.read()
        slots: list[BatchState] = list(state.slots)
        queued: list[PullRequest] = list(
            _queued_prs(
                repo, label=label, urgent_label=urgent_label, base_branch=base_branch
            )
        )
        for line in backfill_security_sensitive_prs(
            repo, root, queued, base_branch=base_branch
        ):
            print(line)
        inherited_parent_batch = ""
        inherited_extra_bases: tuple[str, ...] = ()

        def _remaining_ids() -> tuple[int, ...]:
            return tuple(pr.number for pr in queued)

        while slots:
            active = slots[0]
            downstream = slots[1:]
            if active.status == "landing":
                landed_actions, aborted = _land_batch(
                    repo,
                    active,
                    base_branch=base_branch,
                    builder=builder,
                    state_store=state_store,
                    label=label,
                    urgent_label=urgent_label,
                    forge_kind=forge_kind,
                    sleep=pause,
                    downstream_slots=downstream,
                    root=root,
                )
                actions.extend(landed_actions)
                queued = _prune_queued(
                    queued,
                    landed_actions,
                    extra_removed=()
                    if aborted
                    else tuple(m.number for m in active.members),
                )
                if aborted:
                    return QueueTickResult(
                        actions=tuple(actions), remaining=_remaining_ids()
                    )
                if downstream:
                    new_main = repo.branch_sha(base_branch) or ""
                    promoted = replace(
                        downstream[0], base_sha=new_main or downstream[0].base_sha
                    )
                    slots = [promoted, *downstream[1:]]
                    _write_slots(
                        state_store,
                        slots,
                        message=f"queue: promoted train {promoted.batch_id} to slot 1",
                    )
                    continue
                if active.parent_batch:
                    inherited_parent_batch = active.parent_batch
                    inherited_extra_bases = active.extra_bases
                slots = []
                break

            queued_by_num = {pr.number: pr for pr in queued}
            current_main = repo.branch_sha(base_branch) or ""
            if active.priority == "normal" and _has_ready_urgent_pr(
                repo,
                queued,
                urgent_label=urgent_label,
                required_context=required_context,
                forge_kind=forge_kind,
            ):
                _retire_slots(
                    repo,
                    active,
                    downstream,
                    builder=builder,
                    state_store=state_store,
                    cancel_runs=True,
                    reason="preempted by urgent PR",
                )
                slots = []
                break

            stale_reason = _is_batch_stale(
                repo,
                active,
                queued_by_num=queued_by_num,
                expected_base=current_main,
                forge_kind=forge_kind,
            )
            if stale_reason:
                _retire_slots(
                    repo,
                    active,
                    downstream,
                    builder=builder,
                    state_store=state_store,
                    cancel_runs=True,
                    reason=stale_reason,
                )
                slots = []
                break

            # Proved-tree fast-path for active/promoted slots (including
            # unpushed speculative slots promoted after upstream landed).
            active_tip_tree = active.expected_trees[-1] if active.expected_trees else ""
            if active_tip_tree and check_tree_proved(active_tip_tree):
                if active.pushed:
                    _cancel_active_runs(repo, active.tip_sha)
                landed_actions, aborted = _land_batch(
                    repo,
                    active,
                    base_branch=base_branch,
                    builder=builder,
                    state_store=state_store,
                    label=label,
                    urgent_label=urgent_label,
                    forge_kind=forge_kind,
                    sleep=pause,
                    downstream_slots=downstream,
                    note="proved-tree fast-path",
                    root=root,
                )
                actions.extend(landed_actions)
                queued = _prune_queued(
                    queued,
                    landed_actions,
                    extra_removed=()
                    if aborted
                    else tuple(m.number for m in active.members),
                )
                if aborted:
                    return QueueTickResult(
                        actions=tuple(actions), remaining=_remaining_ids()
                    )
                if downstream:
                    new_main = repo.branch_sha(base_branch) or ""
                    promoted = replace(
                        downstream[0], base_sha=new_main or downstream[0].base_sha
                    )
                    slots = [promoted, *downstream[1:]]
                    _write_slots(
                        state_store,
                        slots,
                        message=f"queue: promoted train {promoted.batch_id} to slot 1",
                    )
                    continue
                if active.parent_batch:
                    inherited_parent_batch = active.parent_batch
                    inherited_extra_bases = active.extra_bases
                slots = []
                break
            if not active.pushed:
                _retire_slots(
                    repo,
                    active,
                    downstream,
                    builder=builder,
                    state_store=state_store,
                    cancel_runs=False,
                    reason="proved tree no longer valid; re-synthesizing",
                )
                slots = []
                break

            verdict = _check_verdict_for(
                repo,
                active.tip_sha,
                required_context=required_context,
                base_branch=base_branch,
            )
            if verdict.state == "green":
                landed_actions, aborted = _land_batch(
                    repo,
                    active,
                    base_branch=base_branch,
                    builder=builder,
                    state_store=state_store,
                    label=label,
                    urgent_label=urgent_label,
                    forge_kind=forge_kind,
                    sleep=pause,
                    downstream_slots=downstream,
                    note=verdict.note,
                    root=root,
                )
                actions.extend(landed_actions)
                queued = _prune_queued(
                    queued,
                    landed_actions,
                    extra_removed=()
                    if aborted
                    else tuple(m.number for m in active.members),
                )
                if aborted:
                    return QueueTickResult(
                        actions=tuple(actions), remaining=_remaining_ids()
                    )
                if downstream:
                    new_main = repo.branch_sha(base_branch) or ""
                    promoted = replace(
                        downstream[0], base_sha=new_main or downstream[0].base_sha
                    )
                    slots = [promoted, *downstream[1:]]
                    _write_slots(
                        state_store,
                        slots,
                        message=f"queue: promoted train {promoted.batch_id} to slot 1",
                    )
                    continue
                if active.parent_batch:
                    inherited_parent_batch = active.parent_batch
                    inherited_extra_bases = active.extra_bases
                slots = []
                break

            if verdict.state == "pending":
                expired_reason = _is_batch_startup_expired(
                    repo,
                    active,
                    startup_timeout_seconds=batch_startup_timeout_seconds,
                )
                if expired_reason:
                    _retire_slots(
                        repo,
                        active,
                        downstream,
                        builder=builder,
                        state_store=state_store,
                        cancel_runs=True,
                        reason=expired_reason,
                    )
                    slots = []
                    break

                live_failure = _active_failing_jobs(
                    repo, active.tip_sha, required_context=required_context
                )
                if live_failure is not None and len(active.members) == 1:
                    if (
                        not active.flaky_retried
                        and live_failure.run is not None
                        and live_failure.attempts <= 1
                    ):
                        flaky = _lookup_batch_flaky(
                            active,
                            root=root,
                            flaky_lookup=flaky_lookup,
                            batch_flaky_lookup=batch_flaky_lookup,
                        )
                        if flaky:
                            if live_failure.run.status != "completed":
                                with contextlib.suppress(ForgeError, Unsupported):
                                    repo.checks.cancel_run(live_failure.run.id)
                            names = _format_flaky_units(flaky)
                            try:
                                repo.checks.rerun(live_failure.run.id)
                            except (ForgeError, Unsupported):
                                flaky_detail = (
                                    f"cancelling flagged flaky unit(s)"
                                    f" in batch {active.batch_id} before rerun: {names}"
                                )
                            else:
                                updated_slot = replace(active, flaky_retried=True)
                                _write_slots(
                                    state_store,
                                    (updated_slot, *downstream),
                                    message=(
                                        f"queue: flaky rerun for batch"
                                        f" {active.batch_id}"
                                    ),
                                )
                                flaky_detail = (
                                    f"re-running flagged flaky unit(s)"
                                    f" in batch {active.batch_id}: {names}"
                                )
                            actions.append(
                                QueueEntry(
                                    pr_number=active.members[0].number,
                                    action="waiting",
                                    detail=flaky_detail,
                                    head_sha=active.tip_sha,
                                )
                            )
                            return QueueTickResult(
                                actions=tuple(actions), remaining=_remaining_ids()
                            )

                    _record_red_tree(state_store, active, detail=live_failure.detail)
                    early_culprit = queued_by_num[active.members[0].number]
                    _retire_slots(
                        repo,
                        active,
                        downstream,
                        builder=builder,
                        state_store=state_store,
                        cancel_runs=True,
                        reason=f"evicted PR #{active.members[0].number} (early fail)",
                    )
                    evicted_early = _evict_red(
                        repo,
                        early_culprit,
                        label=label,
                        urgent_label=urgent_label,
                        failing=live_failure.detail,
                    )
                    _record_eviction(state_store, evicted_early)
                    actions.append(evicted_early)
                    queued = _prune_queued(queued, (evicted_early,))
                    if active.parent_batch:
                        inherited_extra_bases = tuple(
                            dict.fromkeys((active.parent_batch, *active.extra_bases))
                        )
                    slots = []
                    break

                # Reconcile downstream speculative slots for staleness or dropped
                # startup triggers without disturbing the healthy lead slot.
                for idx in range(1, len(slots)):
                    ds_stale = _is_batch_stale(
                        repo,
                        slots[idx],
                        queued_by_num=queued_by_num,
                        expected_base=slots[idx - 1].tip_sha,
                        forge_kind=forge_kind,
                    ) or _is_batch_startup_expired(
                        repo,
                        slots[idx],
                        startup_timeout_seconds=batch_startup_timeout_seconds,
                    )
                    if ds_stale:
                        _cancel_slots(
                            repo, slots[idx:], builder=builder, cancel_runs=True
                        )
                        slots = slots[:idx]
                        _write_slots(
                            state_store,
                            slots,
                            message=(
                                f"queue: cancelled stale speculative slot(s)"
                                f" ({ds_stale})"
                            ),
                        )
                        break

                if speculative and len(slots) < max_slots and live_failure is None:
                    _fill_speculative_slots(
                        repo,
                        slots,
                        queued=queued,
                        max_slots=max_slots,
                        max_batch_size=max_batch_size,
                        label=label,
                        urgent_label=urgent_label,
                        required_context=required_context,
                        base_branch=base_branch,
                        forge_kind=forge_kind,
                        root=root,
                        builder=builder,
                        state_store=state_store,
                        flaky_lookup=flaky_lookup,
                        actions=actions,
                        tree_proved=check_tree_proved,
                        sleep=pause,
                    )
                role = _format_batch_role(
                    1,
                    slots[0],
                    total_slots=len(slots),
                    speculative_mode=speculative,
                    failing_jobs=(
                        live_failure.job_names if live_failure is not None else ()
                    ),
                )
                waiting_detail = (
                    f"failing ({live_failure.detail}); waiting for run to finish"
                    if live_failure is not None
                    else (verdict.detail or f"waiting for {required_context}")
                )
                actions.append(
                    QueueEntry(
                        pr_number=active.members[0].number,
                        action="waiting",
                        detail=f"{role} on {active.branch}: {waiting_detail}",
                        head_sha=active.tip_sha,
                    )
                )
                return QueueTickResult(
                    actions=tuple(actions), remaining=_remaining_ids()
                )

            if verdict.state == "unfinished":
                if verdict.unfinished_run is not None and verdict.attempts <= 1:
                    try:
                        repo.checks.rerun(verdict.unfinished_run.id)
                    except ForgeError:
                        detail = f"unfinished batch check ({verdict.detail}); waiting"
                    else:
                        detail = f"re-running unfinished batch check ({verdict.detail})"
                    actions.append(
                        QueueEntry(
                            active.members[0].number,
                            "waiting",
                            detail,
                            active.tip_sha,
                        )
                    )
                else:
                    actions.append(
                        QueueEntry(
                            active.members[0].number,
                            "held",
                            f"batch check unfinished after rerun ({verdict.detail})",
                            active.tip_sha,
                        )
                    )
                return QueueTickResult(
                    actions=tuple(actions), remaining=_remaining_ids()
                )

            # Red verdict: flaky check first (preserving downstream slots across the
            # single retry), then cascade-cancel downstream slots and evict or bisect.
            if (
                not active.flaky_retried
                and verdict.failed_run is not None
                and verdict.attempts <= 1
            ):
                flaky = _lookup_batch_flaky(
                    active,
                    root=root,
                    flaky_lookup=flaky_lookup,
                    batch_flaky_lookup=batch_flaky_lookup,
                )
                if flaky:
                    try:
                        repo.checks.rerun(verdict.failed_run.id)
                    except (ForgeError, Unsupported):
                        pass
                    else:
                        updated_slot = replace(active, flaky_retried=True)
                        _write_slots(
                            state_store,
                            (updated_slot, *downstream),
                            message=f"queue: flaky rerun for batch {active.batch_id}",
                        )
                        names = _format_flaky_units(flaky)
                        actions.append(
                            QueueEntry(
                                pr_number=active.members[0].number,
                                action="waiting",
                                detail=(
                                    f"re-running flagged flaky unit(s)"
                                    f" in batch {active.batch_id}: {names}"
                                ),
                                head_sha=active.tip_sha,
                            )
                        )
                        return QueueTickResult(
                            actions=tuple(actions), remaining=_remaining_ids()
                        )

            _record_red_tree(state_store, active, detail=verdict.detail)
            if len(active.members) == 1:
                culprit = queued_by_num.get(active.members[0].number)
                _retire_slots(
                    repo,
                    active,
                    downstream,
                    builder=builder,
                    state_store=state_store,
                    cancel_runs=False,
                    reason=f"evicted PR #{active.members[0].number}",
                )
                if culprit is not None:
                    evicted_culprit = _evict_red(
                        repo,
                        culprit,
                        label=label,
                        urgent_label=urgent_label,
                        failing=verdict.detail,
                    )
                    _record_eviction(state_store, evicted_culprit)
                    actions.append(evicted_culprit)
                    queued = _prune_queued(queued, (evicted_culprit,))
                if active.parent_batch:
                    inherited_extra_bases = tuple(
                        dict.fromkeys((active.parent_batch, *active.extra_bases))
                    )
                slots = []
                break

            # Prefix-first binary bisect: cascade-cancel downstream and launch
            # ceil(n/2) left prefix (n=2 -> 1, n=3 -> 2, n=4 -> 2, n=5 -> 3;
            # always strictly smaller than n) so an odd batch like [ok1, ok2, bad]
            # lands [ok1, ok2] together in one 2-PR batch before evicting [bad].
            mid = (len(active.members) + 1) // 2
            left_prs = [
                queued_by_num[m.number]
                for m in active.members[:mid]
                if m.number in queued_by_num
            ]
            bisect_extra = tuple(
                dict.fromkeys(
                    b
                    for b in (
                        *([active.parent_batch] if active.parent_batch else ()),
                        *active.extra_bases,
                    )
                    if b and b != active.branch
                )
            )
            _retire_slots(
                repo,
                active,
                downstream,
                builder=builder,
                state_store=state_store,
                cancel_runs=False,
                reason=f"bisecting {len(active.members)} -> {len(left_prs)}",
            )
            if left_prs:
                base_sha = current_main or active.base_sha
                before_len = len(actions)
                launched_left, aborted_left = _launch_batch_outcome(
                    repo,
                    base_sha=base_sha,
                    base_branch=base_branch,
                    candidates=left_prs,
                    priority=active.priority,
                    parent_batch=active.branch,
                    extra_bases=bisect_extra,
                    builder=builder,
                    state_store=state_store,
                    label=label,
                    urgent_label=urgent_label,
                    actions=actions,
                    speculative_mode=speculative,
                    tree_proved=check_tree_proved,
                    forge_kind=forge_kind,
                    sleep=pause,
                    root=root,
                )
                queued = _prune_queued(queued, actions[before_len:])
                if launched_left is not None or aborted_left:
                    return QueueTickResult(
                        actions=tuple(actions), remaining=_remaining_ids()
                    )
                # Left half landed via proved/trees or evicted via red_trees:
                # preserve bisect provenance and continue in this tick.
                if any(a.action == "evicted-red" for a in actions[before_len:]):
                    inherited_extra_bases = tuple(
                        dict.fromkeys((active.branch, *bisect_extra))
                    )
                else:
                    inherited_parent_batch = active.branch
                    inherited_extra_bases = bisect_extra
            slots = []
            break

        # 2. No active batch: fork fallback, fast-path, settle window, or batch launch.
        settled_once = False
        while queued:
            if queued[0].is_fork:
                entry, keep_going = _serial_step_for_fork(
                    repo,
                    queued[0],
                    label=label,
                    urgent_label=urgent_label,
                    required_context=required_context,
                    forge_kind=forge_kind,
                    root=root,
                    flaky_lookup=flaky_lookup,
                )
                actions.append(entry)
                queued = _prune_queued(queued, (entry,))
                if not keep_going:
                    return QueueTickResult(
                        actions=tuple(actions), remaining=_remaining_ids()
                    )
                continue

            base_sha = repo.branch_sha(base_branch) or ""
            before_collect = len(actions)
            lane_stop: list[bool] = []
            ready, halted = _collect_ready_prefix(
                repo,
                queued,
                max_batch_size=max_batch_size,
                label=label,
                urgent_label=urgent_label,
                required_context=required_context,
                forge_kind=forge_kind,
                root=root,
                flaky_lookup=flaky_lookup,
                actions=actions,
                state_store=state_store,
                builder=builder,
                base_sha=base_sha,
                lane_boundary=lane_stop,
            )
            queued = _prune_queued(queued, actions[before_collect:])
            if halted:
                return QueueTickResult(
                    actions=tuple(actions), remaining=_remaining_ids()
                )
            if not ready:
                continue

            urgent_tier = _is_urgent(ready[0], urgent_label)

            # Single-PR up-to-date fast-path: zero settle sleep, zero batch branch.
            if (
                len(ready) == 1
                and builder.is_up_to_date(base_sha, ready[0])
                and not repo.pr.is_behind(ready[0].number)
            ):
                pr = ready[0]
                try:
                    repo.pr.merge_now(
                        pr.number,
                        title=_neutralize_skip_ci(pr.title),
                        message=_neutralize_skip_ci(
                            _strip_security_warning_banner(pr.body)
                        ),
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
                    _record_eviction(state_store, outcome)
                    actions.append(outcome)
                    queued = _prune_queued(queued, (outcome,))
                    if outcome.action not in (
                        "merged",
                        "evicted-conflict",
                        "evicted-red",
                    ):
                        return QueueTickResult(
                            actions=tuple(actions), remaining=_remaining_ids()
                        )
                else:
                    if root is not None and (root / ".git").exists():
                        post_base = repo.branch_sha(base_branch) or ""
                        post_land_housekeeping(
                            repo,
                            root,
                            base_branch=base_branch,
                            pre_batch_base=base_sha,
                            landed_shas=(post_base,) if post_base else (),
                        )
                    merged_entry = QueueEntry(
                        pr_number=pr.number,
                        action="merged",
                        detail=f"merged into {pr.base_branch} (fast-path)",
                        head_sha=pr.head_sha,
                    )
                    actions.append(merged_entry)
                    queued = _prune_queued(queued, (merged_entry,))
                continue

            # In-runner settle window for partial non-urgent fresh batches.
            # Skip waiting when another queued PR already sits behind the prefix
            # across a fast-lane/code-lane boundary, since no later arrival can
            # bypass that FIFO boundary anyway.
            if (
                not settled_once
                and not urgent_tier
                and not lane_stop
                and len(ready) < max_batch_size
                and batch_window_seconds > 0
            ):
                settled_once = True
                pause(batch_window_seconds)
                queued = list(
                    _queued_prs(
                        repo,
                        label=label,
                        urgent_label=urgent_label,
                        base_branch=base_branch,
                    )
                )
                continue

            priority: BatchPriority = "urgent" if urgent_tier else "normal"
            launch_parent = inherited_parent_batch
            launch_extra = inherited_extra_bases
            inherited_parent_batch = ""
            inherited_extra_bases = ()
            before_launch = len(actions)
            launched, aborted = _launch_batch_outcome(
                repo,
                base_sha=base_sha,
                base_branch=base_branch,
                candidates=ready,
                priority=priority,
                parent_batch=launch_parent,
                extra_bases=launch_extra,
                builder=builder,
                state_store=state_store,
                label=label,
                urgent_label=urgent_label,
                actions=actions,
                speculative_mode=speculative,
                tree_proved=check_tree_proved,
                forge_kind=forge_kind,
                sleep=pause,
                root=root,
            )
            queued = _prune_queued(queued, actions[before_launch:])
            if aborted:
                return QueueTickResult(
                    actions=tuple(actions), remaining=_remaining_ids()
                )
            if launched is not None:
                active_slots = [launched]
                if speculative and max_slots > 1:
                    _fill_speculative_slots(
                        repo,
                        active_slots,
                        queued=queued,
                        max_slots=max_slots,
                        max_batch_size=max_batch_size,
                        label=label,
                        urgent_label=urgent_label,
                        required_context=required_context,
                        base_branch=base_branch,
                        forge_kind=forge_kind,
                        root=root,
                        builder=builder,
                        state_store=state_store,
                        flaky_lookup=flaky_lookup,
                        actions=actions,
                        tree_proved=check_tree_proved,
                        sleep=pause,
                    )
                return QueueTickResult(
                    actions=tuple(actions), remaining=_remaining_ids()
                )

        return QueueTickResult(actions=tuple(actions), remaining=_remaining_ids())


def active_batch_lookup(
    *,
    root: Path | None = None,
    state_store: BatchStateStore | None = None,
) -> dict[int, tuple[int, BatchState]]:
    """Map each PR number inside an active batch to ``(slot_num, BatchState)``."""
    store = state_store
    if store is None and root is not None:
        store = GitBatchStateStore(root)
    if store is None:
        return {}
    state = store.read()
    mapping: dict[int, tuple[int, BatchState]] = {}
    for slot_index, slot in enumerate(state.slots, start=1):
        for member in slot.members:
            mapping[member.number] = (slot_index, slot)
    return mapping
