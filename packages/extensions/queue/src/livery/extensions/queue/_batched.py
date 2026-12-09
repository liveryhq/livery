"""Deterministic batched merge queue state machine over ``livery.forge``.

Implements Phase 3 of ``notes/20261208-batched-merge-queue-plan.md``:

- Strict FIFO admission within priority tier (urgent PRs never mix with normal
  PRs; fork PRs always fall back to serial landing on every forge).
- Always-on pre-check: every PR must be green on its own head before joining a
  batch.
- Single-PR up-to-date fast-path (zero settle wait, zero batch branch) and
  bounded in-runner settle window (``batch_window_seconds``) for partial
  non-urgent fresh batches.
- Pure-git synthesis via [livery.extensions.queue._batch.BatchBuilder][]: base
  conflicts evict the offending PR immediately; cross-PR conflicts cut the
  batch cleanly without falsely evicting the second PR.
- Sequential landing via ``repo.pr.merge_now(..., expected_head=...)`` with
  ``[skip ci]`` appended to intermediate commits ``M_1..M_{K-1}`` and omitted
  on tip ``M_K``, verifying ``repo.branch_sha(base_branch)`` before every
  merge and dispatching ``ci.yml`` on ``main`` if landing aborts mid-batch.
- Flaky-first red handling (1 bounded rerun via ``flaky_failing_units`` with
  ``extra_bases=member_bases``) followed by prefix-first binary bisect
  preserving ``parent_batch`` provenance.
- ``ci:urgent`` preemption of ``"running"`` normal batches (never interrupting
  ``"landing"`` batches).
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from livery.extensions.queue._batch import (
    DEFAULT_BATCH_WINDOW_SECONDS,
    DEFAULT_MAX_BATCH_SIZE,
    BatchBuilder,
    BatchMember,
    BatchPriority,
    BatchQueueState,
    BatchState,
    BatchStateStore,
    ConflictResult,
    GitBatchBuilder,
    GitBatchStateStore,
    batch_provenance_for,
)
from livery.forge import ForgeError, PullRequest, Repository, Unsupported
from livery.workshop import flaky_failing_units

if TYPE_CHECKING:
    from livery.extensions.queue._engine import QueueEntry, QueueTickResult

#: Callback checking whether every failing unit of a batch tip is flagged flaky.
BatchFlakyLookup = Callable[[str, str, Sequence[str]], Sequence[str]]


def _append_skip_ci(body: str) -> str:
    """Append ``[skip ci]`` to an intermediate batch squash commit body."""
    if "[skip ci]" in body.lower():
        return body
    stripped = body.rstrip()
    if not stripped:
        return "[skip ci]"
    return f"{stripped}\n\n[skip ci]"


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
    current_main: str,
    forge_kind: str,
) -> str:
    """Return a non-empty reason if *active* is stale, else ``""``."""
    from livery.extensions.queue._engine import _classify_hold, _review_hold

    if active.base_sha and current_main and current_main != active.base_sha:
        return f"base moved to {current_main[:10]}"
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


def _retire_batch(
    repo: Repository,
    active: BatchState,
    *,
    builder: BatchBuilder,
    state_store: BatchStateStore,
    cancel_runs: bool,
    reason: str,
) -> None:
    """Cancel runs (if requested), delete remote batch branch, and clear slot."""
    if cancel_runs:
        _cancel_active_runs(repo, active.tip_sha)
    builder.delete_branch(active.branch)
    state_store.write(
        BatchQueueState(),
        message=f"queue: cleared batch {active.batch_id} ({reason})",
    )


def _format_batch_role(slot_index: int, batch: BatchState) -> str:
    """Human-readable badge for a PR inside an active batch slot."""
    count = len(batch.members)
    noun = "PR" if count == 1 else "PRs"
    phase: str
    if batch.status == "landing":
        phase = "landing"
    elif batch.parent_batch:
        phase = "bisecting"
    else:
        phase = "running"
    return f"batch #{slot_index} [{count} {noun}, {phase}]"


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


def _land_batch(
    repo: Repository,
    active: BatchState,
    *,
    base_branch: str,
    builder: BatchBuilder,
    state_store: BatchStateStore,
    label: str,
    urgent_label: str,
) -> tuple[list[QueueEntry], bool]:
    """Land each member of green *active* in order via ``merge_now``.

    Appends ``[skip ci]`` to intermediate squash bodies ``M_1..M_{K-1}`` and
    omits it on tip ``M_K``. Verifies ``repo.branch_sha(base_branch)`` before
    every merge; if ``main`` moved out-of-band or a PR head raced mid-landing,
    dispatches ``ci.yml`` on *base_branch* when >= 1 intermediate commit
    already landed, clears the batch, and returns ``aborted=True``.
    """
    from livery.extensions.queue._engine import QueueEntry, _evict_conflict

    actions: list[QueueEntry] = []
    if active.status != "landing":
        landing = replace(active, status="landing")
        state_store.write(
            BatchQueueState(slots=(landing,)),
            message=f"queue: landing batch {active.batch_id}",
        )
    else:
        landing = active

    expected_main = landing.base_sha
    landed_count = 0
    total = len(landing.members)
    for index, member in enumerate(landing.members):
        live_pr = repo.pr.get(member.number)
        if live_pr is not None and live_pr.merged:
            landed_count += 1
            current_after = repo.branch_sha(base_branch) or ""
            if current_after:
                expected_main = current_after
            continue

        current_main = repo.branch_sha(base_branch) or ""
        if expected_main and current_main and current_main != expected_main:
            if landed_count > 0:
                _dispatch_main_ci(repo, base_branch)
            _retire_batch(
                repo,
                landing,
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

        is_intermediate = index < total - 1
        squash_body = _append_skip_ci(member.body) if is_intermediate else member.body
        try:
            repo.pr.merge_now(
                member.number,
                title=member.title,
                message=squash_body,
                expected_head=member.head_sha,
            )
        except ForgeError as exc:
            if landed_count > 0:
                _dispatch_main_ci(repo, base_branch)
            _retire_batch(
                repo,
                landing,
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
                actions.append(
                    _evict_conflict(
                        repo,
                        live_pr,
                        label=label,
                        urgent_label=urgent_label,
                        reason=str(exc),
                    )
                )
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
        actions.append(
            QueueEntry(
                pr_number=member.number,
                action="merged",
                detail=f"merged into {base_branch} (batch {landing.batch_id})",
                head_sha=member.head_sha,
            )
        )

    _retire_batch(
        repo,
        landing,
        builder=builder,
        state_store=state_store,
        cancel_runs=False,
        reason=f"landed {landed_count} PR(s)",
    )
    return actions, False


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
) -> BatchState | None:
    """Synthesize, record provenance, push, and persist a new active batch."""
    from livery.extensions.queue._engine import QueueEntry, _evict_conflict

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

    while members:
        synthesized = builder.synthesize(
            base_sha,
            members,
            base_branch=base_branch,
            head_ref=repo.pr.head_ref,
        )
        if isinstance(synthesized, ConflictResult):
            if synthesized.kind == "base-conflict":
                offending = pr_by_num.get(synthesized.pr_number)
                if offending is not None:
                    actions.append(
                        _evict_conflict(
                            repo,
                            offending,
                            label=label,
                            urgent_label=urgent_label,
                            reason=synthesized.reason,
                        )
                    )
                members = [m for m in members if m.number != synthesized.pr_number]
                continue
            cut = next(
                (i for i, m in enumerate(members) if m.number == synthesized.pr_number),
                0,
            )
            members = members[:cut]
            continue

        batch = BatchState(
            batch_id=synthesized.batch_id,
            branch=synthesized.branch,
            base_sha=synthesized.base_sha,
            tip_sha=synthesized.tip_sha,
            status="running",
            members=synthesized.members,
            priority=priority,
            parent_batch=parent_batch,
            flaky_retried=False,
            created_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        state_store.write_provenance(batch_provenance_for(batch))
        builder.push_branch(batch.branch, batch.tip_sha)
        state_store.write(
            BatchQueueState(slots=(batch,)),
            message=(
                f"queue: started batch {batch.batch_id} ({len(batch.members)} PR(s))"
            ),
        )
        role = _format_batch_role(1, batch)
        actions.append(
            QueueEntry(
                pr_number=batch.members[0].number,
                action="waiting",
                detail=f"{role} on {batch.branch} ({batch.batch_id})",
                head_sha=batch.tip_sha,
            )
        )
        return batch
    return None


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
) -> tuple[list[PullRequest], bool]:
    """Collect the longest ready same-tier non-fork FIFO prefix up to *max_batch_size*.

    Evicts base conflicts and red pre-checks along the way (continuing to the
    next queued PR), and stops cleanly at the first pending, held, computing,
    different-tier, or fork PR so FIFO order is strictly preserved.

    Returns ``(ready_prs, halted_with_head_entry)``.
    """
    from livery.extensions.queue._engine import (
        _COMPUTING_STATES,
        QueueEntry,
        _check_verdict,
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

    for pr in queued:
        if len(ready) >= max_batch_size:
            break
        if _is_urgent(pr, urgent_label) != head_urgent:
            break
        if pr.is_fork:
            break

        hold_raw = repo.pr.merge_hold(pr.number)
        hold_state = _classify_hold(hold_raw, forge_kind=forge_kind)
        if hold_state == "conflict":
            reason = f"merge conflict ({hold_raw})" if hold_raw else "merge conflict"
            actions.append(
                _evict_conflict(
                    repo, pr, label=label, urgent_label=urgent_label, reason=reason
                )
            )
            continue
        if hold_state in _COMPUTING_STATES:
            if not ready:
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

        verdict = _check_verdict(repo, pr.head_sha, required_context=required_context)
        if verdict.state == "red":
            retried = _flaky_retry_entry(
                repo, pr, verdict, root=root, flaky_lookup=flaky_lookup
            )
            if retried is not None:
                if not ready:
                    actions.append(retried)
                    return [], True
                break
            actions.append(
                _evict_red(
                    repo,
                    pr,
                    label=label,
                    urgent_label=urgent_label,
                    failing=verdict.detail,
                )
            )
            continue
        if verdict.state == "unfinished":
            if not ready:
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
            if not ready:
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
            if not ready:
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

        ready.append(pr)

    return ready, False


def _lookup_batch_flaky(
    active: BatchState,
    *,
    root: Path | None,
    flaky_lookup: Callable[[str, str], Sequence[str]] | None,
    batch_flaky_lookup: BatchFlakyLookup | None,
) -> tuple[str, ...]:
    """Look up flaky failing units for *active* including ``member_bases``."""
    if batch_flaky_lookup is not None:
        return tuple(
            batch_flaky_lookup(active.tip_sha, active.branch, active.member_bases)
        )
    if flaky_lookup is not None:
        return tuple(flaky_lookup(active.tip_sha, active.branch))
    if root is not None:
        return flaky_failing_units(
            root,
            active.tip_sha,
            branch=active.branch,
            extra_bases=active.member_bases,
        )
    return ()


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
    batch_window_seconds: int = DEFAULT_BATCH_WINDOW_SECONDS,
    builder: BatchBuilder | None = None,
    state_store: BatchStateStore | None = None,
    sleep: Callable[[float], None] | None = None,
    flaky_lookup: Callable[[str, str], Sequence[str]] | None = None,
    batch_flaky_lookup: BatchFlakyLookup | None = None,
) -> QueueTickResult:
    """Advance the batched merge queue by one deterministic tick."""
    from livery.extensions.queue._engine import (
        QueueEntry,
        QueueTickResult,
        _check_verdict,
        _evict_red,
        _format_flaky_units,
        _handle_merge_refusal,
        _is_urgent,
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

    actions: list[QueueEntry] = []

    def _remaining_ids() -> tuple[int, ...]:
        return tuple(
            pr.number
            for pr in _queued_prs(
                repo,
                label=label,
                urgent_label=urgent_label,
                base_branch=base_branch,
            )
        )

    # 1. Reconcile any active batch slot first.
    state = state_store.read()
    queued = _queued_prs(
        repo, label=label, urgent_label=urgent_label, base_branch=base_branch
    )
    if state.slots:
        active = state.slots[0]
        if active.status == "landing":
            landed_actions, aborted = _land_batch(
                repo,
                active,
                base_branch=base_branch,
                builder=builder,
                state_store=state_store,
                label=label,
                urgent_label=urgent_label,
            )
            actions.extend(landed_actions)
            if aborted:
                return QueueTickResult(
                    actions=tuple(actions), remaining=_remaining_ids()
                )
            # Fall through to start next batch if more PRs remain queued.
            queued = _queued_prs(
                repo,
                label=label,
                urgent_label=urgent_label,
                base_branch=base_branch,
            )
        else:
            queued_by_num = {pr.number: pr for pr in queued}
            current_main = repo.branch_sha(base_branch) or ""
            has_urgent = any(_is_urgent(pr, urgent_label) for pr in queued)
            if active.priority == "normal" and has_urgent:
                _retire_batch(
                    repo,
                    active,
                    builder=builder,
                    state_store=state_store,
                    cancel_runs=True,
                    reason="preempted by urgent PR",
                )
            else:
                stale_reason = _is_batch_stale(
                    repo,
                    active,
                    queued_by_num=queued_by_num,
                    current_main=current_main,
                    forge_kind=forge_kind,
                )
                if stale_reason:
                    _retire_batch(
                        repo,
                        active,
                        builder=builder,
                        state_store=state_store,
                        cancel_runs=True,
                        reason=stale_reason,
                    )
                else:
                    verdict = _check_verdict(
                        repo, active.tip_sha, required_context=required_context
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
                        )
                        actions.extend(landed_actions)
                        if aborted:
                            return QueueTickResult(
                                actions=tuple(actions), remaining=_remaining_ids()
                            )
                        queued = _queued_prs(
                            repo,
                            label=label,
                            urgent_label=urgent_label,
                            base_branch=base_branch,
                        )
                    elif verdict.state == "pending":
                        role = _format_batch_role(1, active)
                        waiting_detail = (
                            verdict.detail or f"waiting for {required_context}"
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
                    elif verdict.state == "unfinished":
                        if verdict.unfinished_run is not None and verdict.attempts <= 1:
                            try:
                                repo.checks.rerun(verdict.unfinished_run.id)
                            except ForgeError:
                                detail = (
                                    f"unfinished batch check ({verdict.detail});"
                                    " waiting"
                                )
                            else:
                                detail = (
                                    f"re-running unfinished batch check"
                                    f" ({verdict.detail})"
                                )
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
                                    "batch check unfinished after rerun"
                                    f" ({verdict.detail})",
                                    active.tip_sha,
                                )
                            )
                        return QueueTickResult(
                            actions=tuple(actions), remaining=_remaining_ids()
                        )
                    else:
                        # Red verdict: flaky check first, then evict or bisect.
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
                                    state_store.write(
                                        BatchQueueState(slots=(updated_slot,)),
                                        message=(
                                            f"queue: flaky rerun for batch"
                                            f" {active.batch_id}"
                                        ),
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
                                        actions=tuple(actions),
                                        remaining=_remaining_ids(),
                                    )

                        if len(active.members) == 1:
                            culprit = queued_by_num.get(active.members[0].number)
                            _retire_batch(
                                repo,
                                active,
                                builder=builder,
                                state_store=state_store,
                                cancel_runs=False,
                                reason=f"evicted PR #{active.members[0].number}",
                            )
                            if culprit is not None:
                                actions.append(
                                    _evict_red(
                                        repo,
                                        culprit,
                                        label=label,
                                        urgent_label=urgent_label,
                                        failing=verdict.detail,
                                    )
                                )
                            queued = _queued_prs(
                                repo,
                                label=label,
                                urgent_label=urgent_label,
                                base_branch=base_branch,
                            )
                        else:
                            # Prefix-first binary bisect: launch ceil(n/2) left
                            # prefix immediately (n=2 -> 1, n=3 -> 2, n=4 -> 2,
                            # n=5 -> 3; always strictly smaller than n) so an
                            # odd batch like [ok1, ok2, bad] lands [ok1, ok2]
                            # together in one 2-PR batch before evicting [bad].
                            mid = (len(active.members) + 1) // 2
                            left_prs = [
                                queued_by_num[m.number]
                                for m in active.members[:mid]
                                if m.number in queued_by_num
                            ]
                            _retire_batch(
                                repo,
                                active,
                                builder=builder,
                                state_store=state_store,
                                cancel_runs=False,
                                reason=(
                                    f"bisecting {len(active.members)}"
                                    f" -> {len(left_prs)}"
                                ),
                            )
                            if left_prs:
                                base_sha = current_main or active.base_sha
                                _launch_batch(
                                    repo,
                                    base_sha=base_sha,
                                    base_branch=base_branch,
                                    candidates=left_prs,
                                    priority=active.priority,
                                    parent_batch=active.branch,
                                    builder=builder,
                                    state_store=state_store,
                                    label=label,
                                    urgent_label=urgent_label,
                                    actions=actions,
                                )
                                return QueueTickResult(
                                    actions=tuple(actions),
                                    remaining=_remaining_ids(),
                                )
                            queued = _queued_prs(
                                repo,
                                label=label,
                                urgent_label=urgent_label,
                                base_branch=base_branch,
                            )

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
            if not keep_going:
                return QueueTickResult(
                    actions=tuple(actions), remaining=_remaining_ids()
                )
            queued = _queued_prs(
                repo, label=label, urgent_label=urgent_label, base_branch=base_branch
            )
            continue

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
        )
        if halted:
            return QueueTickResult(actions=tuple(actions), remaining=_remaining_ids())
        if not ready:
            queued = _queued_prs(
                repo, label=label, urgent_label=urgent_label, base_branch=base_branch
            )
            continue

        base_sha = repo.branch_sha(base_branch) or ""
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
                    title=pr.title,
                    message=pr.body,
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
                actions.append(outcome)
                if outcome.action not in ("merged", "evicted-conflict", "evicted-red"):
                    return QueueTickResult(
                        actions=tuple(actions), remaining=_remaining_ids()
                    )
            else:
                actions.append(
                    QueueEntry(
                        pr_number=pr.number,
                        action="merged",
                        detail=f"merged into {pr.base_branch} (fast-path)",
                        head_sha=pr.head_sha,
                    )
                )
            queued = _queued_prs(
                repo, label=label, urgent_label=urgent_label, base_branch=base_branch
            )
            continue

        # In-runner settle window for partial non-urgent fresh batches.
        if (
            not settled_once
            and not urgent_tier
            and len(ready) < max_batch_size
            and batch_window_seconds > 0
        ):
            settled_once = True
            pause(batch_window_seconds)
            queued = _queued_prs(
                repo, label=label, urgent_label=urgent_label, base_branch=base_branch
            )
            continue

        priority: BatchPriority = "urgent" if urgent_tier else "normal"
        launched = _launch_batch(
            repo,
            base_sha=base_sha,
            base_branch=base_branch,
            candidates=ready,
            priority=priority,
            parent_batch="",
            builder=builder,
            state_store=state_store,
            label=label,
            urgent_label=urgent_label,
            actions=actions,
        )
        if launched is not None:
            return QueueTickResult(actions=tuple(actions), remaining=_remaining_ids())
        queued = _queued_prs(
            repo, label=label, urgent_label=urgent_label, base_branch=base_branch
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
