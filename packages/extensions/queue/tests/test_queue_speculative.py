"""Tests for speculative parallel trains (Phase 5, ``mode = "speculative"``).

Refusal, cascade-cancel, preemption, conflict, and staleness tests come first,
followed by overlap promotion/landing, provenance, cap, and status tests.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest

from livery import git
from livery.extensions import queue as queue_pkg
from livery.extensions.queue import (
    DEFAULT_LABEL,
    DEFAULT_URGENT_LABEL,
    BatchMember,
    BatchQueueState,
    ConflictResult,
    FakeBatchBuilder,
    GitBatchBuilder,
    GitBatchStateStore,
    MemoryBatchStateStore,
    SynthesizedBatch,
    queue_status,
    queue_tick,
)
from livery.extensions.queue import _tasks as queue_tasks
from livery.extensions.queue._engine import parse_queue_config
from livery.extensions.queue._hooks import _queue_verdict
from livery.forge import (
    Label,
    Protection,
    PullRequest,
    RepoConfig,
    Repository,
)
from livery.forge.testing import FakeForge
from livery.git.testing import seeded
from livery.workshop._governance import (
    collect_extension_governance,
    resolve_governance_rules,
)


def _patch(obj: object, name: str, value: object) -> None:
    """Dynamically patch a fake method cleanly under strict typecheckers."""
    setattr(obj, name, value)


def _pr(repo: Repository, number: int) -> PullRequest:
    """Fetch PR *number* from *repo*, asserting it exists."""
    found = repo.pr.get(number)
    assert found is not None
    return found


def _setup_repo(*, strict: bool = False) -> tuple[FakeForge, Repository]:
    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")
    repo.configure(
        RepoConfig(
            labels=(
                Label(name=DEFAULT_LABEL, color="0e8a16", description="queued"),
                Label(name=DEFAULT_URGENT_LABEL, color="d93f0b", description="urgent"),
            ),
        )
    )
    fake.set_protection(
        "acme",
        "demo",
        "main",
        Protection(required_contexts=("gate",), block_on_outdated=strict),
    )
    return fake, repo


def _open_pr(
    fake: FakeForge,
    repo: Repository,
    branch: str,
    *,
    title: str = "",
    body: str = "",
    base: str = "main",
    outcome: Literal["success", "failure", "hang"] = "success",
    settle: bool = True,
    queued: bool = True,
    label: str = DEFAULT_LABEL,
    head_repo: str = "",
) -> PullRequest:
    if head_repo:
        if (head_repo, "demo") not in fake._repos:
            fake.fork_repo("acme", "demo", into=head_repo)
        sha = fake.push(head_repo, "demo", branch, outcome=outcome)
        if settle:
            fake.settle(head_repo, "demo", sha)
            fake._start_run(
                fake._require_repo("acme", "demo"),
                sha,
                workflow="ci.yml",
                event="pull_request",
                outcome=outcome,
                ref=branch,
            )
            fake.settle("acme", "demo", sha)
    else:
        sha = fake.push("acme", "demo", branch, outcome=outcome)
        if settle:
            fake.settle("acme", "demo", sha)
    pr = repo.pr.open(
        branch, base, title or f"feat: {branch}", body, head_repo=head_repo
    )
    if head_repo and settle:
        fake.settle("acme", "demo", pr.head_sha)
    if queued:
        repo.pr.add_labels(pr.number, (label,))
    return _pr(repo, pr.number)


def _push_batch_to_fake(
    fake: FakeForge,
    *,
    outcome_for: Callable[[tuple[int, ...]], Literal["success", "failure", "hang"]],
    settle_for: Callable[[tuple[int, ...]], bool] | None = None,
    settle: bool = False,
) -> Callable[[str, str, tuple[BatchMember, ...]], str]:
    def _on_push(branch: str, _tip: str, members: tuple[BatchMember, ...]) -> str:
        ids = tuple(m.number for m in members)
        outcome = outcome_for(ids)
        sha = fake.push("acme", "demo", branch, outcome=outcome)
        should_settle = settle if settle_for is None else settle_for(ids)
        if should_settle:
            fake.settle("acme", "demo", sha)
        return sha

    return _on_push


def _build_git_repo_with_remote(base: Path) -> None:
    base.mkdir(parents=True, exist_ok=True)
    bare = base / "origin.git"
    work = base / "work"
    git.run(base, "init", "--bare", "--initial-branch=main", str(bare))
    git.run(base, "clone", str(bare), str(work))
    git.run(work, "config", "user.name", "Test Bot")
    git.run(work, "config", "user.email", "test@livery.invalid")
    git.run(work, "config", "commit.gpgsign", "false")
    (work / "README.md").write_text("seed\n", encoding="utf-8")
    git.run(work, "add", "README.md")
    git.run(work, "commit", "-m", "chore: seed")
    git.run(work, "push", "-u", "origin", "main")


def _init_git_repo_with_remote(tmp_path: Path) -> tuple[Path, Path]:
    """Create a bare origin repository and local clone seeded with main."""
    seeded(_build_git_repo_with_remote, tmp_path)
    bare = tmp_path / "origin.git"
    work = tmp_path / "work"
    return bare, work


def _commit_branch(work: Path, branch: str, files: dict[str, str]) -> str:
    """Create *branch* off ``main``, commit *files*, push to origin, return SHA."""
    git.run(work, "checkout", "-B", branch, "origin/main")
    for rel, content in files.items():
        path = work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        git.run(work, "add", rel)
    git.run(work, "commit", "-m", f"feat: {branch}")
    sha = git.head_sha(work)
    git.run(work, "push", "-u", "origin", branch)
    git.run(work, "checkout", "main")
    return sha


# --- 1. Refusal, cascade-cancel, preemption & failure-mode tests FIRST ----


def test_speculative_slot1_red_cancels_slot2_and_deletes_branch() -> None:
    """When slot 1 fails red, slot 2's CI run is cancelled and its branch deleted."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/a")
    pr2 = _open_pr(fake, repo, "feat/b")
    pr3 = _open_pr(fake, repo, "feat/c")
    pr4 = _open_pr(fake, repo, "feat/d")

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(
            fake,
            outcome_for=lambda ids: "failure" if ids == (1, 2) else "hang",
            settle_for=lambda ids: ids == (1, 2),
        ),
    )
    store = MemoryBatchStateStore()

    # Tick 1 launches both train #1 [1, 2] and speculative train #2 [3, 4].
    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert len(store.state.slots) == 2
    slot1, slot2 = store.state.slots
    assert [m.number for m in slot1.members] == [pr1.number, pr2.number]
    assert [m.number for m in slot2.members] == [pr3.number, pr4.number]
    assert slot2.base_sha == slot1.tip_sha

    slot2_runs = repo.checks.runs(head_sha=slot2.tip_sha)
    assert slot2_runs and slot2_runs[0].status != "completed"
    cancelled: list[int] = []
    orig_cancel = repo.checks.cancel_run

    def _record_cancel(run_id: int) -> None:
        cancelled.append(run_id)
        orig_cancel(run_id)

    _patch(repo.checks, "cancel_run", _record_cancel)

    # Tick 2 sees slot 1 red: cancels slot 2's run, deletes slot 2's branch,
    # and bisects slot 1 into [pr1] without opening speculative slots during bisect.
    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert slot2_runs[0].id in cancelled
    assert slot2.branch in builder.deleted_branches
    assert slot1.branch in builder.deleted_branches
    after_slots = store.read().slots
    assert len(after_slots) == 1
    assert [m.number for m in after_slots[0].members] == [pr1.number]
    assert after_slots[0].parent_batch == slot1.branch
    # PR #3 and PR #4 stay queued untouched for rebuild after bisect resolves.
    assert DEFAULT_LABEL in _pr(repo, pr3.number).labels
    assert DEFAULT_LABEL in _pr(repo, pr4.number).labels


def test_speculative_urgent_preempts_and_cancels_all_normal_trains() -> None:
    """An arriving urgent PR cancels ALL running normal trains (slots 1..N)."""
    fake, repo = _setup_repo()
    _open_pr(fake, repo, "feat/n1")
    _open_pr(fake, repo, "feat/n2")
    _open_pr(fake, repo, "feat/n3")
    _open_pr(fake, repo, "feat/n4")

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "hang", settle=False),
    )
    store = MemoryBatchStateStore()

    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert len(store.state.slots) == 2
    slot1, slot2 = store.state.slots
    run1 = repo.checks.runs(head_sha=slot1.tip_sha)[0]
    run2 = repo.checks.runs(head_sha=slot2.tip_sha)[0]

    cancelled: list[int] = []
    orig_cancel = repo.checks.cancel_run

    def _record_cancel(run_id: int) -> None:
        cancelled.append(run_id)
        orig_cancel(run_id)

    _patch(repo.checks, "cancel_run", _record_cancel)

    # Urgent PR arrives (behind main so it launches as an urgent train).
    urgent_pr = _open_pr(fake, repo, "fix/hotfix", label=DEFAULT_URGENT_LABEL)
    builder.behind_prs.add(urgent_pr.number)

    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert run1.id in cancelled
    assert run2.id in cancelled
    assert slot1.branch in builder.deleted_branches
    assert slot2.branch in builder.deleted_branches
    # Only the urgent train runs — normal PRs do NOT attach as a speculative slot 2!
    after_slots = store.read().slots
    assert len(after_slots) == 1
    assert after_slots[0].priority == "urgent"
    assert [m.number for m in after_slots[0].members] == [urgent_pr.number]


def test_speculative_slot1_landing_not_interrupted_by_urgent() -> None:
    """Urgent PR does not interrupt landing slot 1, then cancels normal slot 2."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/n1")
    pr2 = _open_pr(fake, repo, "feat/n2")
    pr3 = _open_pr(fake, repo, "feat/n3")
    pr4 = _open_pr(fake, repo, "feat/n4")

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "hang", settle=False),
    )
    store = MemoryBatchStateStore()

    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert len(store.state.slots) == 2
    slot1, slot2 = store.state.slots
    slot2_run = repo.checks.runs(head_sha=slot2.tip_sha)[0]

    # Transition slot 1 into "landing" (simulating an in-progress landing resume)
    # and queue an urgent PR mid-landing!
    store.write(BatchQueueState(slots=(replace(slot1, status="landing"), slot2)))
    urgent_pr = _open_pr(fake, repo, "fix/hotfix", label=DEFAULT_URGENT_LABEL)
    builder.behind_prs.add(urgent_pr.number)

    cancelled: list[int] = []
    orig_cancel = repo.checks.cancel_run

    def _record_cancel(run_id: int) -> None:
        cancelled.append(run_id)
        orig_cancel(run_id)

    _patch(repo.checks, "cancel_run", _record_cancel)

    res = queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    # Slot 1 finished landing both PRs undisturbed!
    assert _pr(repo, pr1.number).merged is True
    assert _pr(repo, pr2.number).merged is True
    assert [a.pr_number for a in res.actions if a.action == "merged"] == [
        pr1.number,
        pr2.number,
    ]
    # Normal slot 2 was cancelled after slot 1 finished landing (not merged ahead
    # of urgent), and urgent PR immediately took over slot 1!
    assert _pr(repo, pr3.number).merged is False
    assert _pr(repo, pr4.number).merged is False
    assert slot2_run.id in cancelled
    assert slot2.branch in builder.deleted_branches
    after_slots = store.read().slots
    assert len(after_slots) == 1
    assert after_slots[0].priority == "urgent"
    assert [m.number for m in after_slots[0].members] == [urgent_pr.number]


def test_speculative_mid_landing_abort_cancels_downstream_slots() -> None:
    """Out-of-band main move mid-landing cancels & deletes slot 2 + dispatches CI."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/one")
    pr2 = _open_pr(fake, repo, "feat/two")
    pr3 = _open_pr(fake, repo, "feat/three")
    pr4 = _open_pr(fake, repo, "feat/four")

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(
            fake,
            outcome_for=lambda ids: "success" if ids == (1, 2) else "hang",
            settle_for=lambda ids: ids == (1, 2),
        ),
    )
    store = MemoryBatchStateStore()

    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert len(store.state.slots) == 2
    slot1, slot2 = store.state.slots
    slot2_run = repo.checks.runs(head_sha=slot2.tip_sha)[0]

    dispatches: list[tuple[str, str]] = []
    cancelled: list[int] = []
    orig_dispatch = repo.checks.dispatch
    orig_cancel = repo.checks.cancel_run
    orig_branch_sha = repo.branch_sha
    sha_calls = 0

    def _recording_dispatch(
        workflow: str, *, ref: str, inputs: object = None
    ) -> int | None:
        dispatches.append((workflow, ref))
        return orig_dispatch(workflow, ref=ref, inputs=None)

    def _recording_cancel(run_id: int) -> None:
        cancelled.append(run_id)
        orig_cancel(run_id)

    def _moving_branch_sha(branch: str) -> str | None:
        nonlocal sha_calls
        sha_calls += 1
        # Call 1: stale check; 2: pre-PR#1; 3: post-PR#1; 4: pre-PR#2 -> move main!
        if branch == "main" and sha_calls == 4:
            fake.push("acme", "demo", "main", outcome="success")
        return orig_branch_sha(branch)

    _patch(repo, "branch_sha", _moving_branch_sha)
    _patch(repo.checks, "dispatch", _recording_dispatch)
    _patch(repo.checks, "cancel_run", _recording_cancel)

    res = queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert any(a.pr_number == pr1.number and a.action == "merged" for a in res.actions)
    assert any(a.pr_number == pr2.number and a.action == "waiting" for a in res.actions)
    assert ("ci.yml", "main") in dispatches
    assert slot2_run.id in cancelled
    assert slot1.branch in builder.deleted_branches
    assert slot2.branch in builder.deleted_branches
    assert store.read().slots == ()
    assert not _pr(repo, pr2.number).merged
    assert not _pr(repo, pr3.number).merged
    assert not _pr(repo, pr4.number).merged


def test_speculative_stale_slot1_cancels_all_and_stale_slot2_preserves_slot1() -> None:
    """Stale slot 2 only cancels slot 2; stale slot 1 cancels all slots."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/a")
    pr2 = _open_pr(fake, repo, "feat/b")
    pr3 = _open_pr(fake, repo, "feat/c")
    pr4 = _open_pr(fake, repo, "feat/d")

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "hang", settle=False),
    )
    store = MemoryBatchStateStore()

    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert len(store.state.slots) == 2
    slot1, slot2 = store.state.slots
    slot2_run = repo.checks.runs(head_sha=slot2.tip_sha)[0]

    # Remove label from pr3 (inside slot 2): slot 1 MUST survive untouched,
    # slot 2 is cancelled and rebuilt with [pr4]!
    repo.pr.remove_label(pr3.number, DEFAULT_LABEL)
    cancelled: list[int] = []
    orig_cancel = repo.checks.cancel_run

    def _record_cancel(run_id: int) -> None:
        cancelled.append(run_id)
        orig_cancel(run_id)

    _patch(repo.checks, "cancel_run", _record_cancel)

    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert slot2_run.id in cancelled
    assert slot2.branch in builder.deleted_branches
    assert slot1.branch not in builder.deleted_branches
    assert len(store.state.slots) == 2
    assert store.state.slots[0].batch_id == slot1.batch_id
    assert [m.number for m in store.state.slots[1].members] == [pr4.number]

    # Now push out-of-band to main -> slot 1 is stale -> BOTH slots cancel & rebuild!
    slot2_new = store.state.slots[1]
    new_main = fake.push("acme", "demo", "main", outcome="success")
    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert slot1.branch in builder.deleted_branches
    assert slot2_new.branch in builder.deleted_branches
    assert store.state.slots[0].base_sha == new_main
    assert [m.number for m in store.state.slots[0].members] == [pr1.number, pr2.number]
    assert [m.number for m in store.state.slots[1].members] == [pr4.number]


def test_speculative_cross_pr_conflict_with_upstream_slot_does_not_evict(
    tmp_path: Path,
) -> None:
    """PR conflicting with slot 1 skips only that PR without eviction."""
    # Part A: FakeBatchBuilder cross-conflict between slot 1 (#1) and slot 2 (#3).
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/one")
    pr2 = _open_pr(fake, repo, "feat/two")
    pr3 = _open_pr(fake, repo, "feat/three")
    pr4 = _open_pr(fake, repo, "feat/four")

    builder = FakeBatchBuilder(
        cross_conflicts=((pr1.number, pr3.number),),
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "hang", settle=False),
    )
    store = MemoryBatchStateStore()

    res = queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    # Slot 1 has [1, 2]; PR #3 conflicts with #1 so only PR #3 is skipped (not
    # evicted, stays queued) while disjoint PR #4 opens slot 2.
    assert len(store.state.slots) == 2
    assert [m.number for m in store.state.slots[0].members] == [pr1.number, pr2.number]
    assert [m.number for m in store.state.slots[1].members] == [pr4.number]
    assert all(a.action != "evicted-conflict" for a in res.actions)
    assert DEFAULT_LABEL in _pr(repo, pr3.number).labels
    assert DEFAULT_LABEL in _pr(repo, pr4.number).labels

    # Part A2: When the only remaining downstream candidate conflicts with slot 1,
    # slot 2 stays unopened and the conflicting PR remains queued without eviction.
    fake2, repo2 = _setup_repo()
    s_pr1 = _open_pr(fake2, repo2, "feat/one")
    s_pr2 = _open_pr(fake2, repo2, "feat/two")
    s_pr3 = _open_pr(fake2, repo2, "feat/three")
    builder2 = FakeBatchBuilder(
        cross_conflicts=((s_pr1.number, s_pr3.number),),
        on_push=_push_batch_to_fake(fake2, outcome_for=lambda _: "hang", settle=False),
    )
    store2 = MemoryBatchStateStore()
    res2 = queue_tick(
        repo2,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder2,
        state_store=store2,
    )
    assert len(store2.state.slots) == 1
    assert [m.number for m in store2.state.slots[0].members] == [
        s_pr1.number,
        s_pr2.number,
    ]
    assert all(a.action != "evicted-conflict" for a in res2.actions)
    assert DEFAULT_LABEL in _pr(repo2, s_pr3.number).labels

    # Part B: Real GitBatchBuilder — verify cross-PR conflict against slot 1's tip
    # is classified as cross-pr-conflict (NOT base-conflict!), while a real conflict
    # against main IS classified as base-conflict!
    _bare, work = _init_git_repo_with_remote(tmp_path / "git-spec-conflict")
    main_sha = git.head_sha(work)
    sha_a = _commit_branch(work, "feat/a", {"shared.txt": "from A\n"})
    sha_b = _commit_branch(work, "feat/b", {"shared.txt": "from B\n"})
    # Advance main on conflict_base.txt so feat/stale conflicts against main itself.
    sha_stale = _commit_branch(work, "feat/stale", {"base.txt": "stale version\n"})
    git.run(work, "checkout", "main")
    (work / "base.txt").write_text("main version\n", encoding="utf-8")
    git.run(work, "add", "base.txt")
    git.run(work, "commit", "-m", "chore: advance main base.txt")
    git.run(work, "push", "origin", "main")
    new_main = git.head_sha(work)

    git_builder = GitBatchBuilder(work)
    slot1_synth = git_builder.synthesize(
        new_main,
        (BatchMember(1, sha_a, "feat/a", "feat: a"),),
    )
    assert isinstance(slot1_synth, SynthesizedBatch)

    # feat/b conflicts with slot1_synth.tip_sha, NOT with new_main -> cross-pr-conflict!
    cross = git_builder.synthesize(
        slot1_synth.tip_sha,
        (BatchMember(2, sha_b, "feat/b", "feat: b"),),
        base_branch=slot1_synth.branch,
        main_sha=new_main,
        main_branch="main",
    )
    assert isinstance(cross, ConflictResult)
    assert cross.kind == "cross-pr-conflict"
    assert cross.pr_number == 2

    # feat/stale conflicts with new_main itself -> base-conflict!
    base_conf = git_builder.synthesize(
        slot1_synth.tip_sha,
        (BatchMember(3, sha_stale, "feat/stale", "feat: stale"),),
        base_branch=slot1_synth.branch,
        main_sha=new_main,
        main_branch="main",
    )
    assert isinstance(base_conf, ConflictResult)
    assert base_conf.kind == "base-conflict"
    assert base_conf.pr_number == 3
    del main_sha


def test_speculative_fork_pr_stays_serial_and_never_joins_speculative_slot() -> None:
    """Fork PR stays serial-only and blocks speculative slots from skipping it."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/a")
    pr2 = _open_pr(fake, repo, "feat/b")
    fork_pr = _open_pr(fake, repo, "feat/fork", head_repo="external-user")
    _open_pr(fake, repo, "feat/after-fork")

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "hang", settle=False),
    )
    store = MemoryBatchStateStore()

    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    # Slot 1 takes [pr1, pr2]; slot 2 MUST NOT launch because fork_pr is next!
    assert len(store.state.slots) == 1
    assert [m.number for m in store.state.slots[0].members] == [pr1.number, pr2.number]
    assert all(m.number != fork_pr.number for s in store.state.slots for m in s.members)


def test_speculative_flaky_rerun_preserves_slot2_then_second_red_cancels() -> None:
    """Flaky 1x rerun on slot 1 keeps slot 2 alive; second red cancels slot 2."""
    fake, repo = _setup_repo()
    _open_pr(fake, repo, "feat/a")
    _open_pr(fake, repo, "feat/b")
    _open_pr(fake, repo, "feat/c")

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(
            fake,
            outcome_for=lambda ids: "failure" if ids == (1, 2) else "hang",
            settle_for=lambda ids: ids == (1, 2),
        ),
    )
    store = MemoryBatchStateStore()

    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert len(store.state.slots) == 2
    slot1, slot2 = store.state.slots

    reruns: list[int] = []
    orig_rerun = repo.checks.rerun

    def _record_rerun(run_id: int, *, failed_only: bool = True) -> None:
        reruns.append(run_id)
        orig_rerun(run_id, failed_only=failed_only)

    _patch(repo.checks, "rerun", _record_rerun)

    # First red tick with flaky unit -> triggers 1x rerun and keeps slot 2 alive!
    res1 = queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
        batch_flaky_lookup=lambda _sha, _br, _bases: ("test.pytest@pkg:test_flake.py",),
    )
    assert len(reruns) == 1
    assert res1.actions[0].action == "waiting"
    assert len(store.state.slots) == 2
    assert store.state.slots[0].flaky_retried is True
    assert store.state.slots[1].batch_id == slot2.batch_id
    assert slot2.branch not in builder.deleted_branches

    # Settle the rerun as failure again -> now flaky_retried is True, so slot 2
    # MUST cancel and slot 1 bisects!
    fake.settle("acme", "demo", slot1.tip_sha)
    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
        batch_flaky_lookup=lambda _sha, _br, _bases: ("test.pytest@pkg:test_flake.py",),
    )
    assert slot2.branch in builder.deleted_branches
    after_slots = store.read().slots
    assert len(after_slots) == 1
    assert after_slots[0].parent_batch == slot1.branch


# --- 2. Happy-path speculative pipelining, promotion, provenance & status ---


def test_speculative_slot1_green_promotes_and_immediately_lands_already_green_slot2() -> (  # noqa: E501
    None
):
    """When slot 1 lands green and slot 2 is already green, BOTH land in one tick."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/p1", body="p1")
    pr2 = _open_pr(fake, repo, "feat/p2", body="p2")
    pr3 = _open_pr(fake, repo, "feat/p3", body="p3")
    pr4 = _open_pr(fake, repo, "feat/p4", body="p4")
    pr5 = _open_pr(fake, repo, "feat/p5", body="p5")

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(
            fake, outcome_for=lambda _: "success", settle=False
        ),
    )
    store = MemoryBatchStateStore()

    # Tick 1: launches train #1 [1, 2] and train #2 [3, 4] (PR #5 waits for cap=2).
    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert len(store.state.slots) == 2
    slot1, slot2 = store.state.slots
    assert [m.number for m in slot1.members] == [pr1.number, pr2.number]
    assert [m.number for m in slot2.members] == [pr3.number, pr4.number]

    # Settle BOTH train #1 AND train #2 green!
    fake.settle("acme", "demo", slot1.tip_sha)
    fake.settle("acme", "demo", slot2.tip_sha)

    # Tick 2: lands train #1, promotes train #2, sees train #2 already green,
    # lands train #2 in the SAME tick, and launches/fast-paths PR #5!
    builder.behind_prs.add(pr5.number)
    res = queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    merged_ids = [a.pr_number for a in res.actions if a.action == "merged"]
    assert merged_ids == [pr1.number, pr2.number, pr3.number, pr4.number]
    assert slot1.branch in builder.deleted_branches
    assert slot2.branch in builder.deleted_branches
    assert all(_pr(repo, n).merged for n in (1, 2, 3, 4))
    # PR #5 is now running in the new slot 1!
    after_slots = store.read().slots
    assert len(after_slots) == 1
    assert [m.number for m in after_slots[0].members] == [pr5.number]


def test_speculative_slot1_green_promotes_pending_slot2_and_opens_slot3() -> None:
    """Slot 1 lands while slot 2 runs -> slot 2 promotes and slot 3 opens."""
    fake, repo = _setup_repo()
    for i in range(1, 7):
        _open_pr(fake, repo, f"feat/p{i}")

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(
            fake, outcome_for=lambda _: "success", settle=False
        ),
    )
    store = MemoryBatchStateStore()

    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    slot1, slot2 = store.state.slots
    # Only slot 1 finishes green; slot 2 stays pending!
    fake.settle("acme", "demo", slot1.tip_sha)

    res = queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert [a.pr_number for a in res.actions if a.action == "merged"] == [1, 2]
    new_main = repo.branch_sha("main") or ""
    # Promoted slot 2 is now slot 1 anchored on new_main, and [5, 6] opened as slot 2!
    assert len(store.state.slots) == 2
    promoted, tail = store.state.slots
    assert promoted.batch_id == slot2.batch_id
    assert promoted.tip_sha == slot2.tip_sha
    assert promoted.base_sha == new_main
    assert [m.number for m in tail.members] == [5, 6]
    assert tail.base_sha == promoted.tip_sha


def test_speculative_max_speculative_cap_enforced() -> None:
    """``max_speculative`` caps concurrent trains; ``batched`` stays capped at 1."""
    fake, repo = _setup_repo()
    for i in range(1, 8):
        _open_pr(fake, repo, f"feat/p{i}")

    # Default max_speculative=2 -> exactly 2 trains for 7 PRs (batch size 2).
    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "hang", settle=False),
    )
    store = MemoryBatchStateStore()
    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert len(store.state.slots) == 2
    assert [m.number for m in store.state.slots[0].members] == [1, 2]
    assert [m.number for m in store.state.slots[1].members] == [3, 4]

    # Idempotent second tick does not push extra slots beyond cap.
    pushed_before = len(builder.pushed_branches)
    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert len(builder.pushed_branches) == pushed_before
    assert len(store.state.slots) == 2

    # Raising max_speculative=3 fills the 3rd slot on the next tick!
    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=3,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    three_slots = store.read().slots
    assert len(three_slots) == 3
    assert [m.number for m in three_slots[2].members] == [5, 6]
    assert three_slots[2].base_sha == three_slots[1].tip_sha

    # Batched mode ignores max_speculative and stays strictly single-slot!
    store_batched = MemoryBatchStateStore()
    queue_tick(
        repo,
        mode="batched",
        max_batch_size=2,
        max_speculative=3,
        batch_window_seconds=0,
        builder=FakeBatchBuilder(
            on_push=_push_batch_to_fake(
                fake, outcome_for=lambda _: "hang", settle=False
            ),
        ),
        state_store=store_batched,
    )
    assert len(store_batched.state.slots) == 1

    # Config parsing bounds: default 2, valid int honoured, invalid falls back to 2.
    cfg_default = parse_queue_config({"queue": {"mode": "speculative"}})
    assert cfg_default.mode == "speculative"
    assert cfg_default.max_speculative == queue_pkg.DEFAULT_MAX_SPECULATIVE == 2
    cfg_custom = parse_queue_config(
        {"queue": {"mode": "speculative", "max-speculative": 4}}
    )
    assert cfg_custom.max_speculative == 4
    cfg_invalid = parse_queue_config(
        {"queue": {"mode": "speculative", "max-speculative": 0}}
    )
    assert cfg_invalid.max_speculative == 2


def test_speculative_slot2_provenance_includes_slot1_branch_in_extra_bases() -> None:
    """Slot 2's ``BatchProvenance.extra_bases`` includes slot 1's branch & members."""
    fake, repo = _setup_repo()
    _open_pr(fake, repo, "feat/one")
    _open_pr(fake, repo, "feat/two")
    _open_pr(fake, repo, "feat/three")
    _open_pr(fake, repo, "feat/four")

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "hang", settle=False),
    )
    store = MemoryBatchStateStore()

    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert len(store.state.slots) == 2
    slot1, slot2 = store.state.slots
    assert len(store.provenances) == 2
    prov1, prov2 = store.provenances
    assert prov1.batch_id == slot1.batch_id
    assert prov1.extra_bases == ()
    assert prov2.batch_id == slot2.batch_id
    assert slot1.branch in prov2.extra_bases
    lookup2 = prov2.lookup_bases()
    assert git.slug(slot1.branch) in lookup2
    assert git.slug("feat/one") in lookup2
    assert git.slug("feat/two") in lookup2
    assert git.slug("feat/three") in lookup2
    assert git.slug("feat/four") in lookup2

    # Round-trip BatchState serialization preserves extra_bases cleanly.
    reloaded = BatchQueueState.from_dict(store.state.to_dict())
    assert reloaded.slots[1].extra_bases == slot2.extra_bases


def test_speculative_status_verdict_and_governance_strict_false(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``queue_status``, ``fm queue.status``, ``_queue_verdict``, and governance."""
    # 1. Data-only strict-when governance resolves strict=False for speculative!
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["queue"]\n\n'
        '[queue]\nmode = "speculative"\nmax-speculative = 2\n',
        encoding="utf-8",
    )
    gov = resolve_governance_rules(tmp_path, collect_extension_governance(tmp_path))
    assert gov.protection.strict is False

    # 2. Multi-slot status shows train #1 [running] and train #2 [speculative].
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/t1-a")
    _open_pr(fake, repo, "feat/t1-b")
    _open_pr(fake, repo, "feat/t1-c")
    pr4 = _open_pr(fake, repo, "feat/t2-a")
    _open_pr(fake, repo, "feat/t2-b")

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "hang", settle=False),
    )
    store = MemoryBatchStateStore()
    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=3,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert len(store.state.slots) == 2
    slot1, slot2 = store.state.slots

    entries = queue_status(repo, mode="speculative", state_store=store)
    assert len(entries) == 5
    assert entries[0].slot == 1
    assert entries[0].batch_role == "train #1 [3 PRs, running]"
    assert entries[0].watch_sha == slot1.tip_sha
    assert entries[3].slot == 2
    assert entries[3].batch_role == "train #2 [2 PRs, speculative]"
    assert entries[3].watch_sha == slot2.tip_sha

    # 3. _queue_verdict and `fm queue.status` surface train numbers & watch_sha.
    _bare, work = _init_git_repo_with_remote(tmp_path / "spec-status-repo")
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["queue"]\n\n'
        '[queue]\nmode = "speculative"\nmax-speculative = 2\n',
        encoding="utf-8",
    )
    GitBatchStateStore(work).write(store.state)

    v1 = _queue_verdict(repo, work, pr1)
    assert v1 is not None
    assert "train #1 [3 PRs, running]" in v1.state
    assert v1.watch_sha == slot1.tip_sha

    v4 = _queue_verdict(repo, work, pr4)
    assert v4 is not None
    assert "train #2 [2 PRs, speculative]" in v4.state
    assert v4.watch_sha == slot2.tip_sha

    monkeypatch.setattr(
        queue_tasks,
        "_context",
        lambda: (
            work,
            repo,
            parse_queue_config({"queue": {"mode": "speculative"}}),
            "main",
        ),
    )
    queue_tasks.status()
    out = capsys.readouterr().out
    assert "train #1 [3 PRs, running]" in out
    assert "train #2 [2 PRs, speculative]" in out


def test_speculative_size1_red_evicts_cancels_slot2_and_rebuilds_cleanly() -> None:
    """Size-1 red slot 1 cancels slot 2, evicts culprit, and immediately rebuilds."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/bad-solo")
    pr2 = _open_pr(fake, repo, "feat/good-a")
    pr3 = _open_pr(fake, repo, "feat/good-b")

    builder = FakeBatchBuilder(
        behind_prs=(pr1.number, pr2.number, pr3.number),
        on_push=_push_batch_to_fake(
            fake,
            outcome_for=lambda ids: "failure" if ids == (1,) else "hang",
            settle_for=lambda ids: ids == (1,),
        ),
    )
    store = MemoryBatchStateStore()

    # Launch max_batch_size=1 so slot 1 is [pr1] and slot 2 is [pr2].
    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=1,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert len(store.state.slots) == 2
    slot1, slot2 = store.state.slots
    assert [m.number for m in slot1.members] == [pr1.number]
    assert [m.number for m in slot2.members] == [pr2.number]

    res = queue_tick(
        repo,
        mode="speculative",
        max_batch_size=1,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert any(
        a.pr_number == pr1.number and a.action == "evicted-red" for a in res.actions
    )
    assert slot2.branch in builder.deleted_branches
    # Immediately rebuilt slot 1=[pr2], slot 2=[pr3] on main!
    assert len(store.state.slots) == 2
    assert [m.number for m in store.state.slots[0].members] == [pr2.number]
    assert [m.number for m in store.state.slots[1].members] == [pr3.number]


def test_speculative_fill_stops_cleanly_on_non_ready_tail_and_cascades_3_slots() -> (
    None
):
    """Non-ready tail PRs pause fill-up without noise; 3 green trains land in 1 tick."""
    # Part A: non-ready tail PRs (pending, conflict, red) stop speculative fill-up
    # cleanly without falsely evicting or emitting noise while slot 1 runs.
    fake, repo = _setup_repo()
    _open_pr(fake, repo, "feat/r1")
    _open_pr(fake, repo, "feat/r2")
    pr_conflict = _open_pr(fake, repo, "feat/tail-conflict")
    fake.set_conflict("acme", "demo", pr_conflict.number, True)

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "hang", settle=False),
    )
    store = MemoryBatchStateStore()
    res = queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert len(store.state.slots) == 1
    assert all(a.action != "evicted-conflict" for a in res.actions)
    assert DEFAULT_LABEL in _pr(repo, pr_conflict.number).labels

    # Red tail PR also stops fill-up without premature eviction while slot 1 runs.
    fake.set_conflict("acme", "demo", pr_conflict.number, False)
    red_sha = fake.push("acme", "demo", "feat/tail-conflict", outcome="failure")
    fake.settle("acme", "demo", red_sha)
    res_red = queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert len(store.state.slots) == 1
    assert all(a.action != "evicted-red" for a in res_red.actions)
    assert DEFAULT_LABEL in _pr(repo, pr_conflict.number).labels

    # Part B: 3 green speculative trains all cascade-land in ONE tick!
    fake3, repo3 = _setup_repo()
    for i in range(1, 7):
        _open_pr(fake3, repo3, f"feat/c{i}")
    b3 = FakeBatchBuilder(
        on_push=_push_batch_to_fake(
            fake3, outcome_for=lambda _: "success", settle=False
        ),
    )
    s3 = MemoryBatchStateStore()
    queue_tick(
        repo3,
        mode="speculative",
        max_batch_size=2,
        max_speculative=3,
        batch_window_seconds=0,
        builder=b3,
        state_store=s3,
    )
    assert len(s3.state.slots) == 3
    for slot in s3.state.slots:
        fake3.settle("acme", "demo", slot.tip_sha)
    res3 = queue_tick(
        repo3,
        mode="speculative",
        max_batch_size=2,
        max_speculative=3,
        batch_window_seconds=0,
        builder=b3,
        state_store=s3,
    )
    assert [a.pr_number for a in res3.actions if a.action == "merged"] == [
        1,
        2,
        3,
        4,
        5,
        6,
    ]
    assert s3.read().slots == ()
    assert len(b3.deleted_branches) == 3

    # Part C: Urgent tier allows urgent-only speculative slots but excludes normal PRs.
    fake_u, repo_u = _setup_repo()
    _open_pr(fake_u, repo_u, "fix/u1", label=DEFAULT_URGENT_LABEL)
    _open_pr(fake_u, repo_u, "fix/u2", label=DEFAULT_URGENT_LABEL)
    _open_pr(fake_u, repo_u, "fix/u3", label=DEFAULT_URGENT_LABEL)
    _open_pr(fake_u, repo_u, "feat/n1", label=DEFAULT_LABEL)
    b_u = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake_u, outcome_for=lambda _: "hang", settle=False),
    )
    s_u = MemoryBatchStateStore()
    queue_tick(
        repo_u,
        mode="speculative",
        max_batch_size=2,
        max_speculative=3,
        batch_window_seconds=0,
        builder=b_u,
        state_store=s_u,
    )
    assert len(s_u.state.slots) == 2
    assert [m.number for m in s_u.state.slots[0].members] == [1, 2]
    assert [m.number for m in s_u.state.slots[1].members] == [3]
    assert all(slot.priority == "urgent" for slot in s_u.state.slots)
