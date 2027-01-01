"""Tests for batched merge queue (Phase 3): synthesis, landing, bisect, preemption."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest

from livery import git
from livery.extensions import queue as queue_pkg
from livery.extensions.queue import (
    DEFAULT_BATCH_WINDOW_SECONDS,
    DEFAULT_LABEL,
    DEFAULT_MAX_BATCH_SIZE,
    DEFAULT_URGENT_LABEL,
    QUEUE_STATE,
    BatchMember,
    BatchQueueState,
    BatchState,
    ConflictResult,
    FakeBatchBuilder,
    GitBatchBuilder,
    GitBatchStateStore,
    MemoryBatchStateStore,
    SynthesizedBatch,
    queue_status,
    queue_tick,
)
from livery.extensions.queue._batch import (
    _extract_conflict_paths,
    _three_way_merge_json_map,
    batch_branch_name,
    compute_batch_id,
    store_series,
)
from livery.extensions.queue._batched import (
    _format_batch_squash_body,
    _launch_batch,
    _neutralize_skip_ci,
    _strip_security_warning_banner,
)
from livery.extensions.queue._engine import parse_queue_config
from livery.extensions.queue._hooks import _queue_verdict
from livery.forge import (
    ForgeError,
    Label,
    Protection,
    PullRequest,
    RepoConfig,
    Repository,
)
from livery.forge.testing import FakeForge
from livery.git.testing import counting_spawns, seeded
from livery.workshop import Verdict, read_batch_provenance
from livery.workshop._governance import (
    collect_extension_governance,
    resolve_governance_rules,
)


def _patch(obj: object, name: str, value: object) -> None:
    """Dynamically patch a forge fake method cleanly under strict typecheckers."""
    setattr(obj, name, value)


def _pr(repo: Repository, number: int) -> PullRequest:
    """Fetch PR *number* from *repo*, asserting it exists."""
    found = repo.pr.get(number)
    assert found is not None
    return found


def _setup_batched_repo(*, strict: bool = False) -> tuple[FakeForge, Repository]:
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
    refreshed = repo.pr.get(pr.number)
    assert refreshed is not None
    return refreshed


def _push_batch_to_fake(
    fake: FakeForge,
    *,
    outcome_for: Callable[[tuple[int, ...]], Literal["success", "failure", "hang"]],
    settle: bool = True,
) -> Callable[[str, str, tuple[BatchMember, ...]], str]:
    def _on_push(branch: str, _tip: str, members: tuple[BatchMember, ...]) -> str:
        ids = tuple(m.number for m in members)
        outcome = outcome_for(ids)
        sha = fake.push("acme", "demo", branch, outcome=outcome)
        if settle:
            fake.settle("acme", "demo", sha)
        return sha

    return _on_push


# --- 1. Required refusal & fallback tests (written first) -----------------


def test_batched_cross_pr_conflict_skips_conflicting_pr_without_evicting() -> None:
    """Queued [A, B, C] where B conflicts with A batches [A, C] and keeps B queued."""
    fake, repo = _setup_batched_repo()
    pr1 = _open_pr(fake, repo, "feat/one")
    pr2 = _open_pr(fake, repo, "feat/two")
    pr3 = _open_pr(fake, repo, "feat/three")

    builder = FakeBatchBuilder(
        cross_conflicts=((pr1.number, pr2.number),),
        on_push=_push_batch_to_fake(
            fake, outcome_for=lambda _: "success", settle=False
        ),
    )
    store = MemoryBatchStateStore()

    result = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )

    assert len(store.state.slots) == 1
    assert [m.number for m in store.state.slots[0].members] == [pr1.number, pr3.number]
    # PR #2 remains queued untouched (zero evictions!) and FIFO order [A, C] holds.
    refreshed2 = repo.pr.get(pr2.number)
    refreshed3 = repo.pr.get(pr3.number)
    assert refreshed2 is not None and DEFAULT_LABEL in refreshed2.labels
    assert refreshed3 is not None and DEFAULT_LABEL in refreshed3.labels
    assert all(a.action != "evicted-conflict" for a in result.actions)
    assert result.remaining == (pr1.number, pr2.number, pr3.number)


def test_batched_cross_pr_conflict_two_prs_launches_first_and_keeps_second_queued() -> (
    None
):
    """Queued [A, B] with B conflicting against A launches [A] and keeps B queued."""
    fake, repo = _setup_batched_repo()
    pr1 = _open_pr(fake, repo, "feat/one")
    pr2 = _open_pr(fake, repo, "feat/two")

    builder = FakeBatchBuilder(
        cross_conflicts=((pr1.number, pr2.number),),
        on_push=_push_batch_to_fake(
            fake, outcome_for=lambda _: "success", settle=False
        ),
    )
    store = MemoryBatchStateStore()

    result = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )

    assert len(store.state.slots) == 1
    assert [m.number for m in store.state.slots[0].members] == [pr1.number]
    refreshed2 = repo.pr.get(pr2.number)
    assert refreshed2 is not None and DEFAULT_LABEL in refreshed2.labels
    assert all(a.action != "evicted-conflict" for a in result.actions)
    assert result.remaining == (pr1.number, pr2.number)


def test_launch_batch_breaks_when_conflict_pr_not_in_members() -> None:
    """Loop guard breaks cleanly if a builder reports a conflict PR outside members."""
    fake, repo = _setup_batched_repo()
    pr1 = _open_pr(fake, repo, "feat/one")
    pr2 = _open_pr(fake, repo, "feat/two")

    class _UnknownConflictBuilder(FakeBatchBuilder):
        def synthesize(
            self,
            base_sha: str,
            members: Sequence[BatchMember],
            *,
            base_branch: str = "main",
            head_ref: Callable[[int], str] | None = None,
            main_sha: str = "",
            main_branch: str = "main",
            upstream_members: Sequence[int] = (),
        ) -> SynthesizedBatch | ConflictResult:
            del base_branch, head_ref, main_sha, main_branch, upstream_members
            self.synthesize_calls.append((base_sha, tuple(m.number for m in members)))
            return ConflictResult(
                kind="cross-pr-conflict",
                pr_number=9999,
                reason="unknown PR conflict",
            )

    builder = _UnknownConflictBuilder()
    store = MemoryBatchStateStore()
    launched = _launch_batch(
        repo,
        base_sha=repo.branch_sha("main") or "",
        base_branch="main",
        candidates=(pr1, pr2),
        priority="normal",
        parent_batch="",
        builder=builder,
        state_store=store,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        actions=[],
    )

    assert launched is None
    assert len(builder.synthesize_calls) == 1
    assert not builder.pushed_branches
    assert not store.state.slots


def test_batched_base_conflict_evicts_conflicting_pr_and_continues() -> None:
    """A PR conflicting against main alone is evicted; remaining PRs batch cleanly."""
    fake, repo = _setup_batched_repo()
    pr1 = _open_pr(fake, repo, "feat/good-a")
    pr2 = _open_pr(fake, repo, "feat/bad-base")
    pr3 = _open_pr(fake, repo, "feat/good-b")

    builder = FakeBatchBuilder(
        base_conflicts=(pr2.number,),
        on_push=_push_batch_to_fake(
            fake, outcome_for=lambda _: "success", settle=False
        ),
    )
    store = MemoryBatchStateStore()

    result = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )

    assert any(
        a.pr_number == pr2.number and a.action == "evicted-conflict"
        for a in result.actions
    )
    refreshed2 = repo.pr.get(pr2.number)
    assert refreshed2 is not None and DEFAULT_LABEL not in refreshed2.labels
    assert len(store.state.slots) == 1
    assert [m.number for m in store.state.slots[0].members] == [pr1.number, pr3.number]


def test_batched_mid_landing_main_move_stops_dispatches_main_ci_and_rebatches() -> None:
    """If main moves mid-landing after PR #1, abort, dispatch ci.yml, and re-batch."""
    fake, repo = _setup_batched_repo()
    pr1 = _open_pr(fake, repo, "feat/one", body="body one")
    pr2 = _open_pr(fake, repo, "feat/two", body="body two")
    pr3 = _open_pr(fake, repo, "feat/three", body="body three")

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "success", settle=True),
    )
    store = MemoryBatchStateStore()

    # Tick 1 launches the 3-PR batch (already settled green on FakeForge).
    queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert len(store.state.slots) == 1
    batch = store.state.slots[0]

    # Intercept branch_sha so right after PR #1's post-merge SHA is recorded,
    # an out-of-band push moves main before PR #2 lands.
    dispatches: list[tuple[str, str]] = []
    original_dispatch = repo.checks.dispatch
    original_branch_sha = repo.branch_sha
    branch_sha_calls = 0

    def _recording_dispatch(
        workflow: str, *, ref: str, inputs: object = None
    ) -> int | None:
        dispatches.append((workflow, ref))
        return original_dispatch(workflow, ref=ref, inputs=None)

    def _moving_branch_sha(branch: str) -> str | None:
        nonlocal branch_sha_calls
        branch_sha_calls += 1
        # Calls inside tick 2:
        # 1: stale check before landing; 2: pre-PR#1 check; 3: post-PR#1 expected_main;
        # 4: pre-PR#2 check -> out-of-band push happens right here!
        if branch == "main" and branch_sha_calls == 4:
            fake.push("acme", "demo", "main", outcome="success")
        return original_branch_sha(branch)

    _patch(repo, "branch_sha", _moving_branch_sha)
    _patch(repo.checks, "dispatch", _recording_dispatch)

    # Tick 2: land PR #1, detect main moved before PR #2, abort & dispatch ci.yml.
    res = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert any(a.pr_number == pr1.number and a.action == "merged" for a in res.actions)
    assert any(a.pr_number == pr2.number and a.action == "waiting" for a in res.actions)
    assert ("ci.yml", "main") in dispatches
    assert batch.branch in builder.deleted_branches
    assert store.read().slots == ()
    assert not _pr(repo, pr2.number).merged
    assert not _pr(repo, pr3.number).merged

    # Tick 3 re-batches the remaining [PR #2, PR #3] on the new main!
    _patch(repo, "branch_sha", original_branch_sha)
    queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert len(store.state.slots) == 1
    assert [m.number for m in store.state.slots[0].members] == [pr2.number, pr3.number]


def test_batched_landing_appends_skip_ci_to_intermediates_only() -> None:
    """Intermediate squash commits M_1..M_{K-1} carry [skip ci]; tip M_K omits it."""
    fake, repo = _setup_batched_repo()
    pr1 = _open_pr(fake, repo, "feat/one", title="feat: one", body="first change")
    pr2 = _open_pr(fake, repo, "feat/two", title="feat: two", body="")
    pr3 = _open_pr(fake, repo, "feat/three", title="feat: three", body="final change")

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "success", settle=True),
    )
    store = MemoryBatchStateStore()

    # Tick 1 launches batch; tick 2 lands all 3 members.
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    captured: list[tuple[int, str, str, str]] = []
    original_merge = repo.pr.merge_now

    def _record_merge(
        number: int,
        *,
        title: str,
        message: str = "",
        expected_head: str = "",
    ) -> None:
        captured.append((number, title, message, expected_head))
        original_merge(
            number, title=title, message=message, expected_head=expected_head
        )

    _patch(repo.pr, "merge_now", _record_merge)
    res = queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )

    assert [a.pr_number for a in res.actions if a.action == "merged"] == [
        pr1.number,
        pr2.number,
        pr3.number,
    ]
    assert len(builder.deleted_branches) == 1
    batch_id = builder.deleted_branches[0].removeprefix("livery-queue/batch-")
    peers = f"#{pr1.number}, #{pr2.number}, #{pr3.number}"
    assert captured == [
        (
            pr1.number,
            "feat: one",
            f"first change\n\n[skip ci] (1/3 in batch {batch_id}:"
            f" PR #{pr1.number}; batch: {peers})",
            pr1.head_sha,
        ),
        (
            pr2.number,
            "feat: two",
            f"[skip ci] (2/3 in batch {batch_id}: PR #{pr2.number}; batch: {peers})",
            pr2.head_sha,
        ),
        (
            pr3.number,
            "feat: three",
            f"final change\n\nMerged as 3/3 in batch {batch_id}"
            f" (PR #{pr3.number}; batch: {peers})",
            pr3.head_sha,
        ),
    ]
    assert not store.state.slots

    # Already-present [skip ci] is not duplicated, and single-PR batches keep body.
    multi = BatchState(
        batch_id="abc123",
        branch="livery-queue/batch-abc123",
        base_sha="0" * 40,
        tip_sha="1" * 40,
        status="landing",
        members=(
            BatchMember(10, "a", "h1", "t1", "already has [skip ci]"),
            BatchMember(11, "b", "h2", "t2", ""),
        ),
    )
    assert (
        _format_batch_squash_body("already has [skip ci]", batch=multi, index=0)
        == "already has [skip ci]\n\n"
        "Merged as 1/2 in batch abc123 (PR #10; batch: #10, #11)"
    )
    assert (
        _format_batch_squash_body("", batch=multi, index=1)
        == "Merged as 2/2 in batch abc123 (PR #11; batch: #10, #11)"
    )
    solo = BatchState(
        batch_id="solo1",
        branch="livery-queue/batch-solo1",
        base_sha="0" * 40,
        tip_sha="1" * 40,
        status="landing",
        members=(BatchMember(12, "c", "h3", "t3", "solo body"),),
    )
    assert _format_batch_squash_body("solo body", batch=solo, index=0) == "solo body"

    # Manual skip-CI directives on a tip commit (multi-PR, solo, or fast-path)
    # are neutralized so main's post-merge push workflow still runs.
    assert (
        _format_batch_squash_body(
            "mentions [skip ci] and [CI SKIP]", batch=multi, index=1
        )
        == "mentions (skip ci) and (CI SKIP)\n\n"
        "Merged as 2/2 in batch abc123 (PR #11; batch: #10, #11)"
    )
    assert (
        _format_batch_squash_body("solo [no ci] note", batch=solo, index=0)
        == "solo (no ci) note"
    )
    assert (
        _neutralize_skip_ci("docs: explain [skip ci] and [skip actions]")
        == "docs: explain (skip ci) and (skip actions)"
    )

    # Security warning banners are stripped from squash commit bodies while
    # keeping normal body text and batch trailers intact.
    banner = (
        "<!-- workshop:security-warning -->\n"
        "> [!CAUTION]\n"
        "> **Security-sensitive changes detected**\n"
        "> - `setup.sh`: CI bootstrap script modified ([skip ci] note)\n"
        "<!-- /workshop:security-warning -->"
    )
    assert _strip_security_warning_banner("") == ""
    assert _strip_security_warning_banner("Plain body") == "Plain body"
    assert _strip_security_warning_banner(f"{banner}\n") == ""
    assert _strip_security_warning_banner(f"{banner}\n\nUser body.\n") == "User body.\n"
    assert (
        _format_batch_squash_body(f"{banner}\n\nFirst body.", batch=multi, index=0)
        == "First body.\n\n[skip ci] (1/2 in batch abc123: PR #10; batch: #10, #11)"
    )
    assert (
        _format_batch_squash_body(f"{banner}\n\nTip body.", batch=multi, index=1)
        == "Tip body.\n\nMerged as 2/2 in batch abc123 (PR #11; batch: #10, #11)"
    )
    assert (
        _format_batch_squash_body(f"{banner}\n", batch=multi, index=1)
        == "Merged as 2/2 in batch abc123 (PR #11; batch: #10, #11)"
    )
    assert (
        _format_batch_squash_body(f"{banner}\n\nSolo body.", batch=solo, index=0)
        == "Solo body."
    )


def test_squash_merge_paths_strip_security_warning_banner() -> None:
    """Batched, fast-path, and serial queue merges strip the warning banner."""
    banner = (
        "<!-- workshop:security-warning -->\n"
        "> [!CAUTION]\n"
        "> **Security-sensitive changes detected**\n"
        "> - `setup.sh`: CI bootstrap script modified\n"
        "<!-- /workshop:security-warning -->"
    )

    # 1. Batched multi-PR landing (intermediate + tip).
    fake, repo = _setup_batched_repo()
    pr1 = _open_pr(
        fake,
        repo,
        "chore/one",
        title="chore: one",
        body=f"{banner}\n\nFirst PR summary.",
    )
    pr2 = _open_pr(
        fake,
        repo,
        "chore/two",
        title="chore: two",
        body=f"{banner}\n\nSecond PR summary.",
    )
    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "success", settle=True),
    )
    store = MemoryBatchStateStore()
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    captured: list[tuple[int, str]] = []
    original_merge = repo.pr.merge_now

    def _record_merge(
        number: int,
        *,
        title: str,
        message: str = "",
        expected_head: str = "",
    ) -> None:
        captured.append((number, message))
        original_merge(
            number, title=title, message=message, expected_head=expected_head
        )

    _patch(repo.pr, "merge_now", _record_merge)
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert [n for n, _ in captured] == [pr1.number, pr2.number]
    assert "workshop:security-warning" not in captured[0][1]
    assert "First PR summary." in captured[0][1]
    assert "[skip ci]" in captured[0][1]
    assert "workshop:security-warning" not in captured[1][1]
    assert "Second PR summary." in captured[1][1]
    assert "Merged as 2/2 in batch" in captured[1][1]
    # Forge PR bodies retain their warning banners for human reviewers.
    pr1_after = repo.pr.get(pr1.number)
    pr2_after = repo.pr.get(pr2.number)
    assert pr1_after is not None and "workshop:security-warning" in pr1_after.body
    assert pr2_after is not None and "workshop:security-warning" in pr2_after.body

    # 2. Single-PR up-to-date fast-path.
    fake_fp, repo_fp = _setup_batched_repo()
    pr_fp = _open_pr(
        fake_fp,
        repo_fp,
        "chore/fp",
        title="chore: fp",
        body=f"{banner}\n\nFast-path summary.",
    )
    captured_fp: list[tuple[int, str]] = []
    orig_fp = repo_fp.pr.merge_now

    def _record_fp(
        number: int,
        *,
        title: str,
        message: str = "",
        expected_head: str = "",
    ) -> None:
        captured_fp.append((number, message))
        orig_fp(number, title=title, message=message, expected_head=expected_head)

    _patch(repo_fp.pr, "merge_now", _record_fp)
    res_fp = queue_tick(
        repo_fp,
        mode="batched",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(),
    )
    assert [(a.pr_number, a.action) for a in res_fp.actions] == [
        (pr_fp.number, "merged")
    ]
    assert captured_fp == [(pr_fp.number, "Fast-path summary.")]

    # 3. Serial queue mode.
    fake_s, repo_s = _setup_batched_repo()
    pr_s = _open_pr(
        fake_s,
        repo_s,
        "chore/serial",
        title="chore: serial",
        body=f"{banner}\n\nSerial summary.",
    )
    captured_s: list[tuple[int, str]] = []
    orig_s = repo_s.pr.merge_now

    def _record_s(
        number: int,
        *,
        title: str,
        message: str = "",
        expected_head: str = "",
    ) -> None:
        captured_s.append((number, message))
        orig_s(number, title=title, message=message, expected_head=expected_head)

    _patch(repo_s.pr, "merge_now", _record_s)
    res_s = queue_tick(repo_s, mode="serial")
    assert [(a.pr_number, a.action) for a in res_s.actions] == [(pr_s.number, "merged")]
    assert captured_s == [(pr_s.number, "Serial summary.")]


def test_batched_landing_neutralizes_manual_skip_ci_on_tip() -> None:
    """Manual [skip ci] in the tip PR's title/body is neutralized so main CI runs."""
    fake, repo = _setup_batched_repo()
    pr1 = _open_pr(fake, repo, "feat/first", title="feat: first", body="one")
    pr2 = _open_pr(
        fake,
        repo,
        "docs/skip-note",
        title="docs: explain [skip ci] behavior",
        body="details about [skip ci]",
    )
    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "success", settle=True),
    )
    store = MemoryBatchStateStore()
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    captured: list[tuple[int, str, str]] = []
    original_merge = repo.pr.merge_now

    def _record_merge(
        number: int,
        *,
        title: str,
        message: str = "",
        expected_head: str = "",
    ) -> None:
        captured.append((number, title, message))
        original_merge(
            number, title=title, message=message, expected_head=expected_head
        )

    _patch(repo.pr, "merge_now", _record_merge)
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert len(captured) == 2
    assert captured[0][0] == pr1.number
    assert "[skip ci]" in captured[0][2].lower()
    assert captured[1][0] == pr2.number
    assert captured[1][1] == "docs: explain (skip ci) behavior"
    assert "[skip ci]" not in captured[1][2].lower()
    assert "(skip ci)" in captured[1][2]
    assert "Merged as 2/2 in batch" in captured[1][2]


def test_batched_settle_window_coalesces_burst_and_skips_on_fast_path_or_urgent() -> (
    None
):
    """Partial normal batch sleeps once; fast-path & urgent skip sleeping."""
    # Case A: Single up-to-date PR -> fast-path merge, zero sleep, zero batch branch.
    fake, repo = _setup_batched_repo()
    pr1 = _open_pr(fake, repo, "feat/solo")
    slept: list[float] = []
    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(
            fake, outcome_for=lambda _: "success", settle=False
        ),
    )
    store = MemoryBatchStateStore()

    res = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=10,
        builder=builder,
        state_store=store,
        sleep=slept.append,
    )
    assert slept == []
    assert builder.pushed_branches == []
    assert [a.action for a in res.actions] == ["merged"]
    assert res.actions[0].pr_number == pr1.number

    # Case B: Partial normal batch (2 < max_batch_size=5) sleeps and coalesces #3.
    fake2, repo2 = _setup_batched_repo()
    p1 = _open_pr(fake2, repo2, "feat/burst-1")
    p2 = _open_pr(fake2, repo2, "feat/burst-2")
    slept2: list[float] = []

    def _sleep_and_add_pr3(secs: float) -> None:
        slept2.append(secs)
        _open_pr(fake2, repo2, "feat/burst-3")

    builder2 = FakeBatchBuilder(
        on_push=_push_batch_to_fake(
            fake2, outcome_for=lambda _: "success", settle=False
        ),
    )
    store2 = MemoryBatchStateStore()
    queue_tick(
        repo2,
        mode="batched",
        max_batch_size=5,
        batch_window_seconds=10,
        builder=builder2,
        state_store=store2,
        sleep=_sleep_and_add_pr3,
    )
    assert slept2 == [10]
    assert [m.number for m in store2.state.slots[0].members] == [
        p1.number,
        p2.number,
        3,
    ]

    # Case C: Urgent PRs skip the settle window even when partial & behind!
    fake3, repo3 = _setup_batched_repo()
    u1 = _open_pr(fake3, repo3, "fix/urgent-1", label=DEFAULT_URGENT_LABEL)
    u2 = _open_pr(fake3, repo3, "fix/urgent-2", label=DEFAULT_URGENT_LABEL)
    slept3: list[float] = []
    builder3 = FakeBatchBuilder(
        behind_prs=(u1.number, u2.number),
        on_push=_push_batch_to_fake(
            fake3, outcome_for=lambda _: "success", settle=False
        ),
    )
    store3 = MemoryBatchStateStore()
    queue_tick(
        repo3,
        mode="batched",
        max_batch_size=5,
        batch_window_seconds=10,
        builder=builder3,
        state_store=store3,
        sleep=slept3.append,
    )
    assert slept3 == []
    assert [m.number for m in store3.state.slots[0].members] == [u1.number, u2.number]
    assert store3.state.slots[0].priority == "urgent"


def test_batched_red_checks_flaky_units_once_before_bisecting() -> None:
    """Red batch checks flaky_failing_units(extra_bases=member_bases) once."""
    fake, repo = _setup_batched_repo()
    pr1 = _open_pr(fake, repo, "feat/alpha")
    _open_pr(fake, repo, "feat/beta")

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "failure", settle=True),
    )
    store = MemoryBatchStateStore()

    # Tick 1 launches [pr1, pr2] which fails CI.
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    active = store.state.slots[0]

    observed_bases: list[tuple[str, str, tuple[str, ...]]] = []

    def _flaky(tip: str, branch: str, extra_bases: Sequence[str]) -> tuple[str, ...]:
        observed_bases.append((tip, branch, tuple(extra_bases)))
        return ("test.pytest@packages/workshop:test_flaky.py",)

    reruns: list[int] = []
    orig_rerun = repo.checks.rerun

    def _record_rerun(run: int, *, failed_only: bool = True) -> None:
        reruns.append(run)
        orig_rerun(run, failed_only=failed_only)

    _patch(repo.checks, "rerun", _record_rerun)

    # Tick 2 triggers bounded 1x flaky rerun (passing member_bases) before bisect.
    res2 = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
        batch_flaky_lookup=_flaky,
    )
    assert len(reruns) == 1
    assert len(observed_bases) == 1
    assert observed_bases[0][2] == ("feat-alpha", "feat-beta")
    assert store.state.slots[0].flaky_retried is True
    assert res2.actions[0].action == "waiting"
    assert "test_flaky.py" in res2.actions[0].detail

    # Settle rerun as failure again: tick 3 must NOT rerun a second time; it bisects.
    fake.settle("acme", "demo", active.tip_sha)
    res3 = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
        batch_flaky_lookup=_flaky,
    )
    assert len(reruns) == 1
    assert len(store.state.slots) == 1
    assert [m.number for m in store.state.slots[0].members] == [pr1.number]
    assert store.state.slots[0].parent_batch == active.branch
    assert res3.actions[0].action == "waiting"


def test_batched_prefix_first_bisect_isolates_single_and_mutual_culprits() -> None:
    """Prefix-first binary bisect isolates single and mutual interaction culprits."""
    # Part A: 4-PR batch where PR #3 fails semantically when combined with main.
    fake, repo = _setup_batched_repo()
    p1 = _open_pr(fake, repo, "feat/p1")
    p2 = _open_pr(fake, repo, "feat/p2")
    p3 = _open_pr(fake, repo, "feat/p3-bad")
    p4 = _open_pr(fake, repo, "feat/p4")

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(
            fake,
            outcome_for=lambda ids: "failure" if p3.number in ids else "success",
            settle=True,
        )
    )
    store = MemoryBatchStateStore()

    # Tick 1: launches [1, 2, 3, 4] -> fails.
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    parent_branch = store.state.slots[0].branch
    # Tick 2: bisects to left=[1, 2] with parent_batch=parent_branch -> green!
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert [m.number for m in store.state.slots[0].members] == [p1.number, p2.number]
    assert store.state.slots[0].parent_batch == parent_branch
    assert store.provenances[-1].parent_batch == parent_branch

    # Tick 3: lands [1, 2], immediately starts [3, 4] on new main -> fails.
    res3 = queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert [a.pr_number for a in res3.actions if a.action == "merged"] == [
        p1.number,
        p2.number,
    ]
    assert [m.number for m in store.state.slots[0].members] == [p3.number, p4.number]

    # Tick 4: bisects [3, 4] -> left=[3] -> fails.
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert [m.number for m in store.state.slots[0].members] == [p3.number]

    # Tick 5: size-1 [3] fails -> evicts PR #3, then PR #4 runs / lands!
    res5 = queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert any(
        a.pr_number == p3.number and a.action == "evicted-red" for a in res5.actions
    )
    # Finish landing PR #4 (if behind, tick 6 lands it; if fast-path, already merged).
    if not _pr(repo, p4.number).merged:
        queue_tick(
            repo,
            mode="batched",
            batch_window_seconds=0,
            builder=builder,
            state_store=store,
        )
    assert _pr(repo, p1.number).merged
    assert _pr(repo, p2.number).merged
    assert not _pr(repo, p3.number).merged
    assert DEFAULT_LABEL not in _pr(repo, p3.number).labels
    assert _pr(repo, p4.number).merged

    # Part B: Mutual interaction failure (A green alone, B green alone, A+B red).
    # FIFO fairness: A lands first, then B fails on main+A and is evicted.
    fake2, repo2 = _setup_batched_repo()
    a = _open_pr(fake2, repo2, "feat/mutual-a")
    b = _open_pr(fake2, repo2, "feat/mutual-b")
    a_landed = False

    def _mutual_outcome(ids: tuple[int, ...]) -> Literal["success", "failure"]:
        if a.number in ids and b.number in ids:
            return "failure"
        if b.number in ids and a_landed:
            return "failure"
        return "success"

    builder2 = FakeBatchBuilder(
        behind_prs=(b.number,),
        on_push=_push_batch_to_fake(fake2, outcome_for=_mutual_outcome, settle=True),
    )
    store2 = MemoryBatchStateStore()

    # Tick 1: [A, B] -> fails.
    queue_tick(
        repo2,
        mode="batched",
        batch_window_seconds=0,
        builder=builder2,
        state_store=store2,
    )
    # Tick 2: bisect -> [A] -> green!
    queue_tick(
        repo2,
        mode="batched",
        batch_window_seconds=0,
        builder=builder2,
        state_store=store2,
    )
    assert [m.number for m in store2.state.slots[0].members] == [a.number]
    # Tick 3: lands A, then launches [B] on main+A -> fails!
    a_landed = True
    queue_tick(
        repo2,
        mode="batched",
        batch_window_seconds=0,
        builder=builder2,
        state_store=store2,
    )
    assert _pr(repo2, a.number).merged
    assert [m.number for m in store2.state.slots[0].members] == [b.number]
    # Tick 4: size-1 [B] fails -> evicts B!
    res_b = queue_tick(
        repo2,
        mode="batched",
        batch_window_seconds=0,
        builder=builder2,
        state_store=store2,
    )
    assert any(
        entry.pr_number == b.number and entry.action == "evicted-red"
        for entry in res_b.actions
    )
    assert not _pr(repo2, b.number).merged

    # Part C: 3-PR odd batch [ok1, ok2, culprit] where culprit fails with ok1 ->
    # bisect launches ceil(3/2)=2 prefix [ok1, ok2] together so both innocent PRs
    # land in one 2-PR batch before isolating and evicting [culprit].
    fake3, repo3 = _setup_batched_repo()
    ok1 = _open_pr(fake3, repo3, "feat/ok1")
    ok2 = _open_pr(fake3, repo3, "feat/ok2")
    culprit = _open_pr(fake3, repo3, "feat/culprit")
    ok1_landed = False

    def _odd_outcome(ids: tuple[int, ...]) -> Literal["success", "failure"]:
        if culprit.number in ids and (ok1.number in ids or ok1_landed):
            return "failure"
        return "success"

    builder3 = FakeBatchBuilder(
        behind_prs=(culprit.number,),
        on_push=_push_batch_to_fake(fake3, outcome_for=_odd_outcome, settle=True),
    )
    store3 = MemoryBatchStateStore()
    queue_tick(
        repo3,
        mode="batched",
        batch_window_seconds=0,
        builder=builder3,
        state_store=store3,
    )
    assert [m.number for m in store3.state.slots[0].members] == [
        ok1.number,
        ok2.number,
        culprit.number,
    ]
    queue_tick(
        repo3,
        mode="batched",
        batch_window_seconds=0,
        builder=builder3,
        state_store=store3,
    )
    assert [m.number for m in store3.state.slots[0].members] == [ok1.number, ok2.number]
    ok1_landed = True
    res_ok = queue_tick(
        repo3,
        mode="batched",
        batch_window_seconds=0,
        builder=builder3,
        state_store=store3,
    )
    assert [a.pr_number for a in res_ok.actions if a.action == "merged"] == [
        ok1.number,
        ok2.number,
    ]
    assert [m.number for m in store3.state.slots[0].members] == [culprit.number]
    res_ev = queue_tick(
        repo3,
        mode="batched",
        batch_window_seconds=0,
        builder=builder3,
        state_store=store3,
    )
    assert any(
        a.pr_number == culprit.number and a.action == "evicted-red"
        for a in res_ev.actions
    )
    assert not _pr(repo3, culprit.number).merged


def test_batched_urgent_preempts_running_batch_but_not_landing_batch() -> None:
    """Urgent PR cancels & preempts a running normal batch, never a landing batch."""
    # Part A: Running normal batch -> preempted!
    fake, repo = _setup_batched_repo()
    n1 = _open_pr(fake, repo, "feat/normal-1")
    n2 = _open_pr(fake, repo, "feat/normal-2")

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "hang", settle=False),
    )
    store = MemoryBatchStateStore()
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    normal_batch = store.state.slots[0]
    assert normal_batch.priority == "normal"

    cancelled: list[int] = []
    orig_cancel = repo.checks.cancel_run

    def _record_cancel(run: int, *, force: bool = False) -> None:
        cancelled.append(run)
        orig_cancel(run, force=force)

    _patch(repo.checks, "cancel_run", _record_cancel)

    # Urgent PR arrives behind main -> urgent-only 1-PR batch, never mixed with normal.
    u1 = _open_pr(fake, repo, "fix/urgent", label=DEFAULT_URGENT_LABEL)
    builder.behind_prs.add(u1.number)

    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert len(cancelled) >= 1
    assert normal_batch.branch in builder.deleted_branches
    assert len(store.state.slots) == 1
    assert store.state.slots[0].priority == "urgent"
    assert [m.number for m in store.state.slots[0].members] == [u1.number]
    # Normal PRs remain queued for right after urgent lands.
    assert DEFAULT_LABEL in _pr(repo, n1.number).labels
    assert DEFAULT_LABEL in _pr(repo, n2.number).labels

    # Part B: Landing normal batch -> urgent does NOT interrupt landing!
    fake2, repo2 = _setup_batched_repo()
    m1 = _open_pr(fake2, repo2, "feat/land-1")
    m2 = _open_pr(fake2, repo2, "feat/land-2")
    u2 = _open_pr(fake2, repo2, "fix/urgent-late", label=DEFAULT_URGENT_LABEL)
    base_sha = repo2.branch_sha("main") or ""
    landing_slot = BatchState(
        batch_id="aabbccddeeff",
        branch=batch_branch_name("aabbccddeeff"),
        base_sha=base_sha,
        tip_sha="1" * 40,
        status="landing",
        members=(
            BatchMember(m1.number, m1.head_sha, m1.head_branch, m1.title, m1.body),
            BatchMember(m2.number, m2.head_sha, m2.head_branch, m2.title, m2.body),
        ),
        priority="normal",
    )
    store2 = MemoryBatchStateStore(BatchQueueState(slots=(landing_slot,)))
    builder2 = FakeBatchBuilder(
        behind_prs=(u2.number,),
        on_push=_push_batch_to_fake(
            fake2, outcome_for=lambda _: "success", settle=False
        ),
    )
    res_land = queue_tick(
        repo2,
        mode="batched",
        batch_window_seconds=0,
        builder=builder2,
        state_store=store2,
    )
    assert [a.pr_number for a in res_land.actions if a.action == "merged"] == [
        m1.number,
        m2.number,
    ]
    assert _pr(repo2, m1.number).merged
    assert _pr(repo2, m2.number).merged
    # And then urgent u2 immediately starts in the next slot!
    assert [m.number for m in store2.state.slots[0].members] == [u2.number]


def test_batched_fork_pr_always_falls_back_to_serial_on_all_forges() -> None:
    """Fork PRs NEVER touch livery-queue/* on any forge (GitHub, GitLab, Gitea)."""
    for forge_kind, hold_token in (
        ("github", "clean"),
        ("gitlab", "mergeable"),
        ("gitea", ""),
    ):
        fake, repo = _setup_batched_repo()
        fork_pr = _open_pr(
            fake,
            repo,
            "feat/from-fork",
            head_repo="contributor",
        )
        assert fork_pr.is_fork is True
        same_repo_pr = _open_pr(fake, repo, "feat/same-repo")

        def _hold_fn(_n: int, _tok: str = hold_token) -> str:
            return _tok

        _patch(repo.pr, "merge_hold", _hold_fn)

        builder = FakeBatchBuilder(
            behind_prs=(fork_pr.number, same_repo_pr.number),
            on_push=_push_batch_to_fake(
                fake, outcome_for=lambda _: "success", settle=False
            ),
        )
        store = MemoryBatchStateStore()

        res = queue_tick(
            repo,
            mode="batched",
            forge_kind=forge_kind,
            batch_window_seconds=0,
            builder=builder,
            state_store=store,
        )
        # Fork PR landed directly via serial fallback (never pushed to livery-queue/*)!
        assert any(
            a.pr_number == fork_pr.number and a.action == "merged" for a in res.actions
        )
        assert all(fork_pr.number not in call[1] for call in builder.synthesize_calls)
        # Same-repo PR behind it can now batch normally!
        assert len(store.state.slots) == 1
        assert [m.number for m in store.state.slots[0].members] == [same_repo_pr.number]


def test_batched_tick_is_idempotent_across_restarts() -> None:
    """Re-running queue_tick twice with no external change is an exact no-op."""
    fake, repo = _setup_batched_repo()
    pr1 = _open_pr(fake, repo, "feat/one")
    pr2 = _open_pr(fake, repo, "feat/two")

    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "hang", settle=False),
    )
    store = MemoryBatchStateStore()

    # Tick 1 launches the batch.
    res1 = queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert len(builder.pushed_branches) == 1
    writes_after_1 = len(store.writes)

    # Simulate fresh process reading the exact persisted state dict.
    reloaded = MemoryBatchStateStore(BatchQueueState.from_dict(store.state.to_dict()))
    res2 = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=reloaded,
    )
    assert res1.remaining == res2.remaining == (pr1.number, pr2.number)
    assert res2.actions[0].action == "waiting"
    assert len(builder.pushed_branches) == 1
    assert builder.deleted_branches == []
    assert reloaded.writes == []
    assert writes_after_1 == 1


# --- 2. Pure-git GitBatchBuilder, consumer-repo .workshop-rendered healing ---


def _build_git_repo_with_remote(base: Path) -> None:
    bare = base / "origin.git"
    bare.mkdir(parents=True)
    git.run(bare, "init", "--bare", "-b", "main")
    work = base / "work"
    git.run(base, "clone", str(bare), str(work))
    git.run(work, "config", "user.name", "Test")
    git.run(work, "config", "user.email", "test@example.com")
    (work / "base.txt").write_text("base\n", encoding="utf-8")
    (work / ".workshop-rendered").write_text(
        json.dumps({"$answers": {"a": "1"}, "f1.txt": "h1"}, indent=2, sort_keys=True)
        + "\n",
        encoding="utf-8",
    )
    git.run(work, "add", "-A")
    git.run(work, "commit", "-m", "init")
    git.run(work, "push", "-u", "origin", "main")


def _init_git_repo_with_remote(tmp_path: Path) -> tuple[Path, Path]:
    seeded(_build_git_repo_with_remote, tmp_path)
    bare = tmp_path / "origin.git"
    work = tmp_path / "work"
    return bare, work


def _commit_branch(
    work: Path, branch: str, files: dict[str, str], *, base: str = "main"
) -> str:
    git.run(work, "checkout", "-B", branch, base)
    for rel, content in files.items():
        path = work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    git.run(work, "add", "-A")
    git.run(work, "commit", "-m", f"feat: {branch}")
    sha = git.head_sha(work)
    git.run(work, "push", "-u", "origin", branch)
    git.run(work, "checkout", "main")
    return sha


def test_git_batch_builder_pure_synthesis_conflicts_and_state_store(
    tmp_path: Path,
) -> None:
    """GitBatchBuilder synthesizes purely in objects and classifies conflicts."""
    _bare, work = _init_git_repo_with_remote(tmp_path)
    base_sha = git.head_sha(work)

    sha_a = _commit_branch(work, "feat/a", {"a.txt": "alpha\n"})
    sha_b = _commit_branch(work, "feat/b", {"b.txt": "beta\n"})
    sha_cross = _commit_branch(work, "feat/a-conflict", {"a.txt": "conflicting\n"})

    # Dirty untracked & index snapshot check before synthesis.
    (work / "untracked.txt").write_text("untouched\n", encoding="utf-8")
    index_before = (work / ".git" / "index").read_bytes()

    builder = GitBatchBuilder(work)
    with counting_spawns() as spawned:
        synth = builder.synthesize(
            base_sha,
            (
                BatchMember(1, sha_a, "feat/a", "feat: a"),
                BatchMember(2, sha_b, "feat/b", "feat: b"),
            ),
        )
    # Every commit is here already, which takes no process to see.
    assert spawned["git cat-file"] == spawned["git fetch"] == 0
    assert isinstance(synth, SynthesizedBatch)
    assert len(synth.members) == 2
    assert all(len(m.expected_tree) == 40 for m in synth.members)
    assert git.file_at(work, synth.tip_sha, "a.txt") == "alpha\n"
    assert git.file_at(work, synth.tip_sha, "b.txt") == "beta\n"
    assert (work / ".git" / "index").read_bytes() == index_before
    assert git.head_sha(work) == base_sha
    assert (work / "untracked.txt").read_text(encoding="utf-8") == "untouched\n"

    # Cross-PR conflict: PR #3 merges onto main alone, conflicts with PR #1.
    cross = builder.synthesize(
        base_sha,
        (
            BatchMember(1, sha_a, "feat/a", "feat: a"),
            BatchMember(3, sha_cross, "feat/a-conflict", "feat: clash"),
        ),
    )
    assert isinstance(cross, ConflictResult)
    assert cross.kind == "cross-pr-conflict"
    assert cross.pr_number == 3
    assert "a.txt" in cross.conflicting_paths

    # Advance main on a.txt -> PR #1 now produces a base-conflict.
    new_main = _commit_branch(work, "main", {"a.txt": "main-version\n"})
    base_conf = builder.synthesize(
        new_main, (BatchMember(1, sha_a, "feat/a", "feat: a"),)
    )
    assert isinstance(base_conf, ConflictResult)
    assert base_conf.kind == "base-conflict"
    assert base_conf.pr_number == 1

    # Push & delete branch on origin + GitBatchStateStore round-trip!
    builder.push_branch(synth.branch, synth.tip_sha)
    assert synth.branch in git.remote_branches(work, "livery-queue/")
    builder.delete_branch(synth.branch)
    assert synth.branch not in git.remote_branches(work, "livery-queue/")

    git_store = GitBatchStateStore(work)
    assert git_store.read() == BatchQueueState()
    slot = BatchState(
        batch_id=synth.batch_id,
        branch=synth.branch,
        base_sha=synth.base_sha,
        tip_sha=synth.tip_sha,
        status="running",
        members=synth.members,
    )
    git_store.write(BatchQueueState(slots=(slot,)))
    assert git_store.read() == BatchQueueState(slots=(slot,))
    from livery.extensions.queue._batch import batch_provenance_for

    git_store.write_provenance(batch_provenance_for(slot))
    prov, why = read_batch_provenance(work, synth.branch)
    assert why == "" and prov is not None and prov.batch_id == synth.batch_id


def test_git_batch_builder_consumer_workshop_rendered_healing_and_refusals(
    tmp_path: Path,
) -> None:
    """Consumer repos heal disjoint .workshop-rendered; editable repos refuse."""
    _bare, work = _init_git_repo_with_remote(tmp_path)
    base_sha = git.head_sha(work)

    # Both PRs touch the same line region in .workshop-rendered with disjoint keys.
    sha1 = _commit_branch(
        work,
        "feat/r1",
        {
            ".workshop-rendered": json.dumps(
                {"$answers": {"a": "1", "b": "2"}, "f1.txt": "h1", "f2.txt": "h2"},
                indent=2,
                sort_keys=True,
            )
            + "\n"
        },
    )
    sha2 = _commit_branch(
        work,
        "feat/r2",
        {
            ".workshop-rendered": json.dumps(
                {"$answers": {"a": "1", "c": "3"}, "f1.txt": "h1", "f3.txt": "h3"},
                indent=2,
                sort_keys=True,
            )
            + "\n"
        },
    )

    # Consumer repo (editable_workshop=False): heals cleanly in .git/objects!
    consumer = GitBatchBuilder(work, editable_workshop=False)
    healed = consumer.synthesize(
        base_sha,
        (
            BatchMember(1, sha1, "feat/r1", "feat: r1"),
            BatchMember(2, sha2, "feat/r2", "feat: r2"),
        ),
    )
    assert isinstance(healed, SynthesizedBatch)
    merged_manifest = json.loads(
        git.file_at(work, healed.tip_sha, ".workshop-rendered")
    )
    assert merged_manifest == {
        "$answers": {"a": "1", "b": "2", "c": "3"},
        "f1.txt": "h1",
        "f2.txt": "h2",
        "f3.txt": "h3",
    }

    # Editable workshop repo (editable_workshop=True): also heals purely from
    # JSON blobs in .git/objects without checking out or executing PR code.
    editable = GitBatchBuilder(work, editable_workshop=True)
    healed_editable = editable.synthesize(
        base_sha,
        (
            BatchMember(1, sha1, "feat/r1", "feat: r1"),
            BatchMember(2, sha2, "feat/r2", "feat: r2"),
        ),
    )
    assert isinstance(healed_editable, SynthesizedBatch)
    assert (
        json.loads(git.file_at(work, healed_editable.tip_sha, ".workshop-rendered"))
        == merged_manifest
    )

    # Same-key conflict in .workshop-rendered refuses even on consumer repo.
    sha_same_key = _commit_branch(
        work,
        "feat/r3",
        {
            ".workshop-rendered": json.dumps(
                {"$answers": {"a": "1"}, "f1.txt": "h1", "f2.txt": "DIFFERENT"},
                indent=2,
                sort_keys=True,
            )
            + "\n"
        },
    )
    same_key_conflict = consumer.synthesize(
        base_sha,
        (
            BatchMember(1, sha1, "feat/r1", "feat: r1"),
            BatchMember(3, sha_same_key, "feat/r3", "feat: r3"),
        ),
    )
    assert isinstance(same_key_conflict, ConflictResult)
    assert _three_way_merge_json_map({"k": 1}, {"k": 2}, {"k": 3}) is None
    assert _extract_conflict_paths("CONFLICT (content): Merge conflict in foo.txt") == (
        "foo.txt",
    )


# --- 3. Config, governance strict-when, status, Verdict.watch_sha ---------


def test_config_governance_strict_when_and_observability(tmp_path: Path) -> None:
    """Config bounds, strict-when resolution, queue_status, and Verdict.watch_sha."""
    cfg = parse_queue_config(
        {
            "queue": {
                "mode": "batched",
                "max-batch-size": 3,
                "batch-window-seconds": 0,
            }
        }
    )
    assert cfg.mode == "batched"
    assert cfg.max_batch_size == 3
    assert cfg.batch_window_seconds == 0

    # Invalid/out-of-bounds values fall back to safe defaults.
    bad = parse_queue_config(
        {
            "queue": {
                "max-batch-size": 0,
                "batch-window-seconds": 999,
            }
        }
    )
    assert bad.max_batch_size == DEFAULT_MAX_BATCH_SIZE
    assert bad.batch_window_seconds == DEFAULT_BATCH_WINDOW_SECONDS

    # Data-only strict-when resolution: serial -> strict=True, batched -> strict=False.
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["queue"]\n\n'
        '[queue]\nmode = "serial"\n',
        encoding="utf-8",
    )
    serial_gov = resolve_governance_rules(
        tmp_path, collect_extension_governance(tmp_path)
    )
    assert serial_gov.protection.strict is True

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["queue"]\n\n'
        '[queue]\nmode = "batched"\n',
        encoding="utf-8",
    )
    batched_gov = resolve_governance_rules(
        tmp_path, collect_extension_governance(tmp_path)
    )
    assert batched_gov.protection.strict is False

    # queue_status & _queue_verdict surface batch role + watch_sha!
    fake, repo = _setup_batched_repo()
    pr1 = _open_pr(fake, repo, "feat/one")
    _open_pr(fake, repo, "feat/two")
    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "hang", settle=False),
    )
    store = MemoryBatchStateStore()
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    slot = store.state.slots[0]

    entries = queue_status(repo, state_store=store)
    assert len(entries) == 2
    assert entries[0].batch_id == slot.batch_id
    assert entries[0].batch_role == "batch #1 [2 PRs, running]"
    assert entries[0].watch_sha == slot.tip_sha
    assert entries[1].watch_sha == slot.tip_sha

    # Verdict carries watch_sha and follow_pull_request reads from watch_sha.
    v = Verdict(
        state="queued (#1, batch #1 [2 PRs, running])",
        exit_code=0,
        detail="in batch",
        pr_number=pr1.number,
        watch_sha=slot.tip_sha,
    )
    assert v.watch_sha == slot.tip_sha

    # Verify _queue_verdict wires watch_sha through via root GitBatchStateStore.
    _bare, work = _init_git_repo_with_remote(tmp_path / "verdict-repo")
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["queue"]\n\n'
        '[queue]\nmode = "batched"\n',
        encoding="utf-8",
    )
    GitBatchStateStore(work).write(store.state)
    verdict = _queue_verdict(repo, work, pr1)
    assert verdict is not None
    assert verdict.watch_sha == slot.tip_sha
    assert "batch #1 [2 PRs, running]" in verdict.state
    assert store_series(work) == (QUEUE_STATE,)
    assert queue_pkg.BatchQueueState is BatchQueueState
    assert compute_batch_id("abc", (BatchMember(1, "1" * 40, "b", "t"),))


def test_batched_stale_cleanup_and_lone_behind_pr(tmp_path: Path) -> None:
    """Stale batches cancel & rebuild; lone behind-main PR runs as 1-PR batch."""
    del tmp_path
    fake, repo = _setup_batched_repo()
    pr1 = _open_pr(fake, repo, "feat/behind-solo")

    builder = FakeBatchBuilder(
        behind_prs=(pr1.number,),
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "hang", settle=False),
    )
    store = MemoryBatchStateStore()

    # Lone behind-main PR runs as a 1-PR batch (never calls update_branch!).
    updated_calls: list[int] = []
    _patch(repo.pr, "update_branch", updated_calls.append)
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert updated_calls == []
    assert len(store.state.slots) == 1
    assert [m.number for m in store.state.slots[0].members] == [pr1.number]
    old_branch = store.state.slots[0].branch

    # Move main out-of-band -> active batch is retired and rebuilt on new main!
    new_main = fake.push("acme", "demo", "main", outcome="success")
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert old_branch in builder.deleted_branches
    assert store.state.slots[0].base_sha == new_main


def test_batched_edge_cases_stale_precheck_landing_unfinished_and_serialization(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover malformed state, stale reasons, pre-checks, landing 409, and status."""
    from livery.extensions.queue import _tasks as queue_tasks
    from livery.extensions.queue._batch import _is_workshop_rendered_path
    from livery.extensions.workflow._verdict import follow_pull_request
    from livery.forge import Review

    # 1. Serialization defensive branches (malformed inputs).
    assert BatchMember.from_dict({"number": 0, "head_sha": "a"}) is None
    assert BatchMember.from_dict({"number": True, "head_sha": "a"}) is None
    assert BatchMember.from_dict({"number": 1, "head_sha": ""}) is None
    assert BatchState.from_dict({"batch_id": ""}) is None
    assert (
        BatchState.from_dict(
            {
                "batch_id": "abc",
                "branch": "livery-queue/batch-abc",
                "base_sha": "1" * 40,
                "tip_sha": "2" * 40,
                "members": "not-a-list",
            }
        )
        is None
    )
    assert (
        BatchState.from_dict(
            {
                "batch_id": "abc",
                "branch": "livery-queue/batch-abc",
                "base_sha": "1" * 40,
                "tip_sha": "2" * 40,
                "members": ["bad"],
            }
        )
        is None
    )
    assert (
        BatchState.from_dict(
            {
                "batch_id": "abc",
                "branch": "livery-queue/batch-abc",
                "base_sha": "1" * 40,
                "tip_sha": "2" * 40,
                "members": [{"number": 0, "head_sha": ""}],
            }
        )
        is None
    )
    assert (
        BatchState.from_dict(
            {
                "batch_id": "abc",
                "branch": "livery-queue/batch-abc",
                "base_sha": "1" * 40,
                "tip_sha": "2" * 40,
                "members": [],
            }
        )
        is None
    )
    assert BatchQueueState.from_dict({"slots": "not-a-list"}) == BatchQueueState()
    assert _is_workshop_rendered_path("packages/a/.workshop-rendered") is True
    assert _three_way_merge_json_map(
        {"a": 1, "b": 2, "c": 3, "d": 4},
        {"a": 1, "b": 20, "c": 3},
        {"a": 1, "b": 2, "d": 4},
    ) == {"a": 1, "b": 20}
    assert (
        _three_way_merge_json_map(
            {"nested": {"k": 1}},
            {"nested": {"k": 2}},
            {"nested": {"k": 3}},
        )
        is None
    )

    # 2. Stale triggers: PR left queue, head moved, review hold, conflict.
    fake, repo = _setup_batched_repo()
    pr1 = _open_pr(fake, repo, "feat/s1")
    pr2 = _open_pr(fake, repo, "feat/s2")
    builder = FakeBatchBuilder(
        behind_prs=(pr1.number, pr2.number),
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "hang", settle=False),
    )
    store = MemoryBatchStateStore()
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    # Remove label from pr2 -> stale (left queue), retires and rebuilds [pr1].
    repo.pr.remove_label(pr2.number, DEFAULT_LABEL)
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert [m.number for m in store.state.slots[0].members] == [pr1.number]

    # Push new commit to pr1 -> stale (head moved).
    new_sha = fake.push("acme", "demo", "feat/s1", outcome="success")
    fake.settle("acme", "demo", new_sha)
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert store.state.slots[0].members[0].head_sha == new_sha

    # Newly acquired review hold -> stale, retires and reports held.
    fake.set_protection(
        "acme",
        "demo",
        "main",
        Protection(
            required_contexts=("gate",), required_approvals=1, block_on_outdated=False
        ),
    )
    res_held = queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    assert not store.state.slots
    assert res_held.actions[0].action == "held"

    # Restore approvals=0 and test pre-check states (conflict, pending, red, etc.).
    fake.set_protection(
        "acme",
        "demo",
        "main",
        Protection(required_contexts=("gate",), block_on_outdated=False),
    )
    fake2, repo2 = _setup_batched_repo()
    p_conf = _open_pr(fake2, repo2, "feat/conf")
    fake2.set_conflict("acme", "demo", p_conf.number, True)
    p_red = _open_pr(fake2, repo2, "feat/red", outcome="failure", settle=True)
    p_pend = _open_pr(fake2, repo2, "feat/pend", outcome="hang", settle=False)
    res_pre = queue_tick(
        repo2,
        mode="batched",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(),
    )
    assert [a.action for a in res_pre.actions] == [
        "evicted-conflict",
        "evicted-red",
        "waiting",
    ]
    assert res_pre.actions[0].pr_number == p_conf.number
    assert res_pre.actions[1].pr_number == p_red.number
    assert res_pre.actions[2].pr_number == p_pend.number

    # Computing mergeability wait on head PR.
    fake3, repo3 = _setup_batched_repo()
    p_comp = _open_pr(fake3, repo3, "feat/comp")
    _patch(repo3.pr, "merge_hold", lambda _n: "unknown")
    res_comp = queue_tick(
        repo3,
        mode="batched",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(),
    )
    assert res_comp.actions[0].action == "waiting"
    assert p_comp.number in res_comp.remaining

    # Flaky pre-check retry on head red PR.
    fake4, repo4 = _setup_batched_repo()
    p_flaky = _open_pr(fake4, repo4, "feat/flaky-pre", outcome="failure", settle=True)
    res_flaky = queue_tick(
        repo4,
        mode="batched",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(),
        flaky_lookup=lambda _sha, _br: ("test.pytest@a:test_x.py",),
    )
    assert res_flaky.actions[0].action == "waiting"
    assert "test_x.py" in res_flaky.actions[0].detail
    assert p_flaky.number in res_flaky.remaining

    # 3. Mid-landing: resume already-merged PR #1, 409 head move, 409 conflict, 500.
    fake5, repo5 = _setup_batched_repo()
    m1 = _open_pr(fake5, repo5, "feat/m1")
    m2 = _open_pr(fake5, repo5, "feat/m2")
    # Merge m1 before resuming landing slot.
    repo5.pr.merge_now(m1.number, title=m1.title, message=m1.body)
    slot5 = BatchState(
        batch_id="112233445566",
        branch=batch_branch_name("112233445566"),
        base_sha=repo5.branch_sha("main") or "",
        tip_sha="5" * 40,
        status="landing",
        members=(
            BatchMember(m1.number, m1.head_sha, m1.head_branch, m1.title, m1.body),
            BatchMember(m2.number, m2.head_sha, m2.head_branch, m2.title, m2.body),
        ),
    )
    store5 = MemoryBatchStateStore(BatchQueueState(slots=(slot5,)))
    # Push new head onto m2 so merge_now raises 409 head mismatch!
    new_m2_sha = fake5.push("acme", "demo", "feat/m2", outcome="success")
    fake5.settle("acme", "demo", new_m2_sha)
    res_409 = queue_tick(
        repo5,
        mode="batched",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=store5,
    )
    assert res_409.actions[0].action == "waiting"
    assert "head moved" in res_409.actions[0].detail
    assert store5.state.slots == ()

    # Mid-landing 409 conflict (same head) -> evicts PR.
    fake6, repo6 = _setup_batched_repo()
    c1 = _open_pr(fake6, repo6, "feat/c1")
    fake6.set_conflict("acme", "demo", c1.number, True)
    slot6 = BatchState(
        batch_id="223344556677",
        branch=batch_branch_name("223344556677"),
        base_sha=repo6.branch_sha("main") or "",
        tip_sha="6" * 40,
        status="landing",
        members=(
            BatchMember(c1.number, c1.head_sha, c1.head_branch, c1.title, c1.body),
        ),
    )
    res_c6 = queue_tick(
        repo6,
        mode="batched",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(BatchQueueState(slots=(slot6,))),
    )
    assert res_c6.actions[0].action == "evicted-conflict"

    # Mid-landing non-409 error -> paused waiting.
    fake7, repo7 = _setup_batched_repo()
    e1 = _open_pr(fake7, repo7, "feat/e1")

    def _raise_500(*_a: object, **_kw: object) -> None:
        raise ForgeError("server error", status=500)

    _patch(repo7.pr, "merge_now", _raise_500)
    slot7 = BatchState(
        batch_id="334455667788",
        branch=batch_branch_name("334455667788"),
        base_sha=repo7.branch_sha("main") or "",
        tip_sha="7" * 40,
        status="landing",
        members=(
            BatchMember(e1.number, e1.head_sha, e1.head_branch, e1.title, e1.body),
        ),
    )
    res_e7 = queue_tick(
        repo7,
        mode="batched",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(BatchQueueState(slots=(slot7,))),
    )
    assert res_e7.actions[0].action == "waiting"
    assert "landing paused" in res_e7.actions[0].detail

    # 4. Unfinished batch check (rerun once, then hold after rerun).
    fake8, repo8 = _setup_batched_repo()
    u1 = _open_pr(fake8, repo8, "feat/u1")
    u2 = _open_pr(fake8, repo8, "feat/u2")
    from livery.extensions.queue._engine import _CheckVerdict
    from livery.forge import Run

    tip8 = fake8.push(
        "acme", "demo", "livery-queue/batch-888888888888", outcome="success"
    )
    slot8 = BatchState(
        batch_id="888888888888",
        branch="livery-queue/batch-888888888888",
        base_sha=repo8.branch_sha("main") or "",
        tip_sha=tip8,
        status="running",
        members=(
            BatchMember(u1.number, u1.head_sha, u1.head_branch, u1.title, u1.body),
            BatchMember(u2.number, u2.head_sha, u2.head_branch, u2.title, u2.body),
        ),
    )
    run8 = repo8.checks.runs(head_sha=tip8)[0]
    monkeypatch.setattr(
        "livery.extensions.queue._engine._check_verdict",
        lambda _r, _s, *, required_context="gate": _CheckVerdict(
            "unfinished", "ci.yml: macos (cancelled)", unfinished_run=run8, attempts=1
        ),
    )
    reruns8: list[int] = []
    _patch(repo8.checks, "rerun", lambda rid, failed_only=True: reruns8.append(rid))
    res_u1 = queue_tick(
        repo8,
        mode="batched",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(BatchQueueState(slots=(slot8,))),
    )
    assert res_u1.actions[0].action == "waiting"
    assert reruns8 == [run8.id]

    monkeypatch.setattr(
        "livery.extensions.queue._engine._check_verdict",
        lambda _r, _s, *, required_context="gate": _CheckVerdict(
            "unfinished", "ci.yml: macos (cancelled)", unfinished_run=run8, attempts=2
        ),
    )
    res_u2 = queue_tick(
        repo8,
        mode="batched",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(BatchQueueState(slots=(slot8,))),
    )
    assert res_u2.actions[0].action == "held"
    monkeypatch.undo()

    # 5. CLI `fm queue.status` batch badge and `follow_pull_request` watch_sha.
    _bare, work = _init_git_repo_with_remote(tmp_path / "status-repo")
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["queue"]\n\n'
        '[queue]\nmode = "batched"\n',
        encoding="utf-8",
    )
    fake9, repo9 = _setup_batched_repo()
    f1 = _open_pr(fake9, repo9, "feat/follow-1", label=DEFAULT_URGENT_LABEL)
    batch_tip = fake9.push(
        "acme", "demo", "livery-queue/batch-999999999999", outcome="success"
    )
    fake9.settle("acme", "demo", batch_tip)
    slot9 = BatchState(
        batch_id="999999999999",
        branch="livery-queue/batch-999999999999",
        base_sha=repo9.branch_sha("main") or "",
        tip_sha=batch_tip,
        status="running",
        priority="urgent",
        members=(
            BatchMember(f1.number, f1.head_sha, f1.head_branch, f1.title, f1.body),
        ),
    )
    GitBatchStateStore(work).write(BatchQueueState(slots=(slot9,)))
    monkeypatch.setattr(
        queue_tasks,
        "_context",
        lambda: (
            work,
            repo9,
            parse_queue_config({"queue": {"mode": "batched"}}),
            "main",
        ),
    )
    queue_tasks.status()
    out = capsys.readouterr().out
    assert "batch #1 [1 PR, running]" in out
    assert "urgent" in out

    # Verify follow_pull_request passes Verdict.watch_sha to JobWatch.report!
    watched_shas: list[str] = []
    polls = 0

    def _fake_classify(
        _repo: object, _branch: str, _root: Path, **_kw: object
    ) -> Verdict:
        nonlocal polls
        polls += 1
        if polls == 1:
            return Verdict(
                state="queued (#1, batch #1 [1 PR, running])",
                exit_code=0,
                detail="in batch",
                pr_number=f1.number,
                watch_sha=batch_tip,
            )
        return Verdict(
            state="merged", exit_code=0, detail="merged", pr_number=f1.number
        )

    monkeypatch.setattr("livery.extensions.workflow._verdict.classify", _fake_classify)

    def _record_watch(_self: object, _repo: object, sha: str) -> list[str]:
        watched_shas.append(sha)
        return []

    monkeypatch.setattr(
        "livery.extensions.workflow._verdict.JobWatch.report", _record_watch
    )
    final_v = follow_pull_request(
        repo9, f1.head_branch, work, pr_number=f1.number, interval=0, timeout=5
    )
    assert final_v.state == "merged"
    assert watched_shas[0] == batch_tip

    # Verify GitBatchBuilder.is_up_to_date and missing-root ValueError refusals.
    from dataclasses import replace as dc_replace

    b_git = GitBatchBuilder(work)
    head_main = git.head_sha(work)
    sample_pr = dc_replace(f1, head_sha=head_main)
    assert b_git.is_up_to_date(head_main, sample_pr) is True
    assert b_git.is_up_to_date("", sample_pr) is False
    assert b_git.is_up_to_date("0" * 40, sample_pr) is False
    with pytest.raises(ValueError, match="BatchBuilder"):
        queue_tick(repo9, mode="batched")
    with pytest.raises(ValueError, match="BatchStateStore"):
        queue_tick(repo9, mode="batched", builder=FakeBatchBuilder())
    del Review, Run


def test_batched_prefix_boundaries_error_absorption_and_root_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover prefix boundaries, unfinished pre-check, fast-path refusal, defaults."""
    from livery.extensions.queue._batched import (
        _cancel_active_runs,
        _dispatch_main_ci,
        _lookup_batch_flaky,
    )
    from livery.extensions.queue._engine import _CheckVerdict

    # 1. Error absorption helpers (_cancel_active_runs, _dispatch_main_ci).
    fake, repo = _setup_batched_repo()
    _cancel_active_runs(repo, "")
    tip = fake.push("acme", "demo", "livery-queue/batch-err", outcome="hang")
    orig_runs = repo.checks.runs
    orig_cancel = repo.checks.cancel_run
    orig_dispatch = repo.checks.dispatch

    def _raise_boom(*_a: object, **_kw: object) -> object:
        raise ForgeError("boom", status=500)

    _patch(repo.checks, "runs", _raise_boom)
    _cancel_active_runs(repo, tip)
    _patch(repo.checks, "runs", orig_runs)
    _patch(repo.checks, "cancel_run", _raise_boom)
    _cancel_active_runs(repo, tip)
    _patch(repo.checks, "cancel_run", orig_cancel)
    _patch(repo.checks, "dispatch", _raise_boom)
    _dispatch_main_ci(repo, "main")
    _patch(repo.checks, "dispatch", orig_dispatch)

    # 2. Prefix boundaries: max_batch_size cap, tier change, fork/pending stops.
    #    and pending/computing/held/flaky-after-ready stops.
    fake2, repo2 = _setup_batched_repo()
    u1 = _open_pr(fake2, repo2, "fix/urg", label=DEFAULT_URGENT_LABEL)
    n1 = _open_pr(fake2, repo2, "feat/norm1")
    n2 = _open_pr(fake2, repo2, "feat/norm2")
    store2 = MemoryBatchStateStore()
    b2 = FakeBatchBuilder(
        behind_prs=(u1.number, n1.number, n2.number),
        on_push=_push_batch_to_fake(fake2, outcome_for=lambda _: "hang", settle=False),
    )
    # Urgent tier stops before normal tier!
    queue_tick(
        repo2,
        mode="batched",
        max_batch_size=2,
        batch_window_seconds=0,
        builder=b2,
        state_store=store2,
    )
    assert [m.number for m in store2.state.slots[0].members] == [u1.number]

    # Drop urgent; test max_batch_size=1 + fork after ready + pending after ready.
    repo2.pr.remove_label(u1.number, DEFAULT_URGENT_LABEL)
    f_after = _open_pr(fake2, repo2, "feat/fork-after", head_repo="contrib")
    p_after = _open_pr(fake2, repo2, "feat/pend-after", outcome="hang", settle=False)
    store2.write(BatchQueueState())
    queue_tick(
        repo2,
        mode="batched",
        max_batch_size=2,
        batch_window_seconds=0,
        builder=b2,
        state_store=store2,
    )
    assert [m.number for m in store2.state.slots[0].members] == [n1.number, n2.number]

    # Test stop before fork PR when max_batch_size is large.
    store2.write(BatchQueueState())
    queue_tick(
        repo2,
        mode="batched",
        max_batch_size=5,
        batch_window_seconds=0,
        builder=b2,
        state_store=store2,
    )
    assert [m.number for m in store2.state.slots[0].members] == [n1.number, n2.number]
    assert f_after.number not in [m.number for m in store2.state.slots[0].members]
    assert p_after.number not in [m.number for m in store2.state.slots[0].members]

    # Pending PR after a ready PR stops prefix cleanly.
    fake3, repo3 = _setup_batched_repo()
    r1 = _open_pr(fake3, repo3, "feat/r1")
    _open_pr(fake3, repo3, "feat/r2-pend", outcome="hang", settle=False)
    b3 = FakeBatchBuilder(
        behind_prs=(r1.number,),
        on_push=_push_batch_to_fake(fake3, outcome_for=lambda _: "hang", settle=False),
    )
    s3 = MemoryBatchStateStore()
    queue_tick(
        repo3, mode="batched", batch_window_seconds=0, builder=b3, state_store=s3
    )
    assert [m.number for m in s3.state.slots[0].members] == [r1.number]

    # Unfinished pre-check on head PR (attempts=1 rerun + ForgeError + attempts=2 hold).
    fake4, repo4 = _setup_batched_repo()
    u_pr = _open_pr(fake4, repo4, "feat/unfin")
    u_run = repo4.checks.runs(head_sha=u_pr.head_sha)[0]
    monkeypatch.setattr(
        "livery.extensions.queue._engine._check_verdict",
        lambda _r, _s, *, required_context="gate": _CheckVerdict(
            "unfinished", "ci: macos (cancelled)", unfinished_run=u_run, attempts=1
        ),
    )
    res_un1 = queue_tick(
        repo4,
        mode="batched",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(),
    )
    assert res_un1.actions[0].action == "waiting"

    _patch(repo4.checks, "rerun", _raise_boom)
    res_un_err = queue_tick(
        repo4,
        mode="batched",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(),
    )
    assert res_un_err.actions[0].action == "waiting"

    monkeypatch.setattr(
        "livery.extensions.queue._engine._check_verdict",
        lambda _r, _s, *, required_context="gate": _CheckVerdict(
            "unfinished", "ci: macos (cancelled)", unfinished_run=u_run, attempts=2
        ),
    )
    res_un2 = queue_tick(
        repo4,
        mode="batched",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(),
    )
    assert res_un2.actions[0].action == "held"
    monkeypatch.undo()

    # 3. Single-PR fast-path merge_now refusal (handled via _handle_merge_refusal).
    fake5, repo5 = _setup_batched_repo()
    fp1 = _open_pr(fake5, repo5, "feat/fp-refuse")
    fake5.set_conflict("acme", "demo", fp1.number, True)
    _patch(repo5.pr, "merge_hold", lambda _n: "")
    res_fp = queue_tick(
        repo5,
        mode="batched",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(),
    )
    assert res_fp.actions[0].action == "evicted-conflict"

    # 4. Stale check when member PR is closed or conflicts with base.
    fake6, repo6 = _setup_batched_repo()
    sc1 = _open_pr(fake6, repo6, "feat/sc1")
    b6 = FakeBatchBuilder(
        behind_prs=(sc1.number,),
        on_push=_push_batch_to_fake(fake6, outcome_for=lambda _: "hang", settle=False),
    )
    s6 = MemoryBatchStateStore()
    queue_tick(
        repo6, mode="batched", batch_window_seconds=0, builder=b6, state_store=s6
    )
    fake6.set_conflict("acme", "demo", sc1.number, True)
    res_sc = queue_tick(
        repo6, mode="batched", batch_window_seconds=0, builder=b6, state_store=s6
    )
    assert res_sc.actions[0].action == "evicted-conflict"
    assert s6.state.slots == ()

    # 5. _lookup_batch_flaky with 2-arg callback and root=work (no proved rows).
    _bare, work = _init_git_repo_with_remote(tmp_path / "root-defaults")
    dummy_slot = BatchState(
        batch_id="deadbeef1234",
        branch="livery-queue/batch-deadbeef1234",
        base_sha="1" * 40,
        tip_sha="2" * 40,
        status="running",
        members=(BatchMember(1, "3" * 40, "feat/a", "t"),),
    )
    assert _lookup_batch_flaky(
        dummy_slot,
        root=None,
        flaky_lookup=lambda _s, _b: ("unit-1",),
        batch_flaky_lookup=None,
    ) == ("unit-1",)
    assert (
        _lookup_batch_flaky(
            dummy_slot, root=work, flaky_lookup=None, batch_flaky_lookup=None
        )
        == ()
    )
    assert (
        _lookup_batch_flaky(
            dummy_slot, root=None, flaky_lookup=None, batch_flaky_lookup=None
        )
        == ()
    )

    # Default builder/state_store constructed from root when empty queue.
    _fake7, repo7 = _setup_batched_repo()
    assert queue_tick(repo7, mode="batched", root=work).actions == ()

    # GitBatchBuilder._ensure_commit fetches missing commit into a fresh clone.
    sha_extra = _commit_branch(work, "feat/remote-only", {"extra.txt": "hi\n"})
    clone2 = tmp_path / "clone2"
    git.run(
        tmp_path,
        "clone",
        "--single-branch",
        "--branch",
        "main",
        str(_bare),
        str(clone2),
    )
    b_remote = GitBatchBuilder(clone2)
    synth_remote = b_remote.synthesize(
        git.head_sha(clone2),
        (BatchMember(9, sha_extra, "feat/remote-only", "feat: remote"),),
        head_ref=lambda _n: "refs/heads/feat/remote-only",
    )
    assert isinstance(synth_remote, SynthesizedBatch)
    assert git.file_at(clone2, synth_remote.tip_sha, "extra.txt") == "hi\n"


def test_batched_precheck_evaluates_verdict_before_github_blocked_hold() -> None:
    """GitHub reports mergeable_state='blocked' while checks are pending/cancelled/red.

    Batched pre-check admission must evaluate ``_check_verdict`` BEFORE
    ``_review_hold`` (matching serial mode and ``queue_status``) so cancelled
    shards trigger automatic rerun, pending checks wait cleanly, red checks
    evict, and ``blocked`` holds only once checks are green.
    """
    from livery.forge import Job

    # 1. Cancelled shard while merge_hold='blocked' -> auto-reruns unfinished run!
    fake, repo = _setup_batched_repo()
    _open_pr(fake, repo, "feat/cancelled", outcome="failure")
    _patch(repo.pr, "merge_hold", lambda _n: "blocked")
    _patch(
        repo.checks,
        "jobs",
        lambda _rid: (
            Job(1, "check (ubuntu-latest)", "completed", "success"),
            Job(2, "check (macos-latest)", "completed", "cancelled"),
            Job(3, "gate", "completed", "failure"),
        ),
    )
    rerun_ids: list[int | str] = []
    _patch(repo.checks, "rerun", lambda rid: rerun_ids.append(rid))

    res = queue_tick(
        repo,
        mode="batched",
        forge_kind="github",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(),
    )
    assert res.actions[0].action == "waiting"
    assert "re-running unfinished check" in res.actions[0].detail
    assert len(rerun_ids) == 1

    # 2. Pending check while merge_hold='blocked' -> waiting (not held by blocked).
    fake2, repo2 = _setup_batched_repo()
    _open_pr(fake2, repo2, "feat/pending", outcome="hang", settle=False)
    _patch(repo2.pr, "merge_hold", lambda _n: "blocked")
    res2 = queue_tick(
        repo2,
        mode="batched",
        forge_kind="github",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(),
    )
    assert res2.actions[0].action == "waiting"

    # 3. Red check while merge_hold='blocked' -> evicted-red (not stuck held).
    fake3, repo3 = _setup_batched_repo()
    pr3 = _open_pr(fake3, repo3, "feat/red", outcome="failure")
    _patch(repo3.pr, "merge_hold", lambda _n: "blocked")
    res3 = queue_tick(
        repo3,
        mode="batched",
        forge_kind="github",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(),
    )
    assert res3.actions[0].action == "evicted-red"
    assert "ci:queued" not in (repo3.pr.get(pr3.number) or pr3).labels

    # 4. Green check while merge_hold='blocked' (e.g. missing approval) -> held!
    fake4, repo4 = _setup_batched_repo()
    _open_pr(fake4, repo4, "feat/needs-review", outcome="success")
    _patch(repo4.pr, "merge_hold", lambda _n: "blocked")
    res4 = queue_tick(
        repo4,
        mode="batched",
        forge_kind="github",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(),
    )
    assert res4.actions[0].action == "held"
    assert "blocked" in res4.actions[0].detail


def test_git_batch_builder_is_up_to_date_fetches_missing_pr_head_in_fresh_clone(
    tmp_path: Path,
) -> None:
    """`GitBatchBuilder.is_up_to_date` fetches missing PR heads on single-branch clones.

    In CI (`queue.yml`), checkout fetches `main` only; without fetching the PR
    head commit, `is_up_to_date` would always return False and disable the
    single-PR fast-path.
    """
    bare, work = _init_git_repo_with_remote(tmp_path / "up-to-date")
    base_sha = git.head_sha(work)
    # PR #1 is based on current main (up to date).
    pr1_sha = _commit_branch(work, "feat/current", {"a.txt": "1\n"})
    # Advance main so PR #1 is now behind, and open PR #2 on new main.
    git.run(work, "checkout", "main")
    (work / "main.txt").write_text("v2\n", encoding="utf-8")
    git.run(work, "add", "main.txt")
    git.run(work, "commit", "-m", "main v2")
    git.run(work, "push", "origin", "main")
    new_main = git.head_sha(work)
    pr2_sha = _commit_branch(work, "feat/fresh", {"b.txt": "2\n"})

    # Fresh clone containing ONLY main (no PR refs fetched yet, mirroring CI).
    ci_clone = tmp_path / "ci-clone"
    git.run(
        tmp_path,
        "clone",
        "--single-branch",
        "--branch",
        "main",
        str(bare),
        str(ci_clone),
    )
    builder = GitBatchBuilder(ci_clone)
    pr_behind = PullRequest(
        number=1,
        title="behind",
        body="",
        head_branch="feat/current",
        head_sha=pr1_sha,
        base_branch="main",
        state="open",
        merged=False,
        url="",
    )
    pr_current = PullRequest(
        number=2,
        title="current",
        body="",
        head_branch="feat/fresh",
        head_sha=pr2_sha,
        base_branch="main",
        state="open",
        merged=False,
        url="",
    )
    assert builder.is_up_to_date(new_main, pr_current) is True
    assert builder.is_up_to_date(new_main, pr_behind) is False
    # Also confirm original base_sha is an ancestor of pr_behind.
    assert builder.is_up_to_date(base_sha, pr_behind) is True


@pytest.mark.parametrize(
    ("forge_kind", "status", "error_msg", "hold_during_recompute"),
    [
        ("gitea", 405, "Please try again later", ""),
        ("gitlab", 422, "Branch cannot be merged", "checking"),
        ("github", 405, "Pull Request is not mergeable", "unknown"),
    ],
)
def test_land_batch_retries_transient_mergeability_recompute_across_forges(
    forge_kind: str,
    status: int,
    error_msg: str,
    hold_during_recompute: str,
) -> None:
    """Member #2 retries cleanly when mergeability recomputes after member #1."""
    fake, repo = _setup_batched_repo()
    pr1 = _open_pr(fake, repo, "feat/one")
    pr2 = _open_pr(fake, repo, "feat/two")
    builder = FakeBatchBuilder(
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "success", settle=True)
    )
    store = MemoryBatchStateStore()

    # Tick 1 launches the 2-PR batch and settles it green.
    queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        forge_kind=forge_kind,
        builder=builder,
        state_store=store,
    )
    assert len(store.state.slots) == 1

    # Simulate Gitea/GitLab/GitHub recomputing PR #2's mergeability twice right
    # after PR #1 lands and moves main.
    real_merge = repo.pr.merge_now
    real_hold = repo.pr.merge_hold
    transient_left = {"count": 2}
    sleeps: list[float] = []

    def _flaky_recompute_merge(
        number: int,
        *,
        title: str,
        message: str = "",
        expected_head: str = "",
    ) -> None:
        if number == pr2.number and transient_left["count"] > 0:
            transient_left["count"] -= 1
            raise ForgeError(error_msg, status=status)
        real_merge(number, title=title, message=message, expected_head=expected_head)

    def _recompute_hold(number: int) -> str:
        if number == pr2.number and transient_left["count"] > 0:
            return hold_during_recompute
        if number == pr2.number and hold_during_recompute:
            return hold_during_recompute
        return real_hold(number)

    _patch(repo.pr, "merge_now", _flaky_recompute_merge)
    _patch(repo.pr, "merge_hold", _recompute_hold)

    res = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        forge_kind=forge_kind,
        builder=builder,
        state_store=store,
        sleep=sleeps.append,
    )
    assert [a.pr_number for a in res.actions if a.action == "merged"] == [
        pr1.number,
        pr2.number,
    ]
    assert sleeps == [0.5, 1.0]
    assert not store.state.slots
    assert not res.remaining


def test_git_batch_builder_heals_root_pyproject_codeowners_and_refuses_conflicts(
    tmp_path: Path,
) -> None:
    """Pure-git healing merges disjoint root manifests and fails closed on clashes."""
    from livery.extensions.queue._batch import (
        _owned_digest as _owned,  # pyright: ignore[reportPrivateUsage]
    )

    _bare, work = _init_git_repo_with_remote(tmp_path)

    base_pyproject = (
        "[project]\n"
        'name = "acme"\n'
        'version = "0.0.1"\n'
        'requires-python = ">=3.11"\n\n'
        "[tool.uv]\n"
        "package = false\n"
        'default-groups = ["dev"]\n\n'
        "[tool.uv.workspace]\n"
        'members = ["packages/base"]\n\n'
        "[tool.uv.sources]\n"
        "acme-base = { workspace = true }\n\n"
        "[dependency-groups]\n"
        "dev = [\n"
        "    # The workspace members\n"
        '    "acme-base",\n'
        "    # Tools\n"
        '    "pytest>=9.0",\n'
        "]\n\n"
        "# -- workshop: region tables, yours to edit; the render keeps it --\n"
        "# -- workshop: end tables --\n"
    )
    base_codeowners = (
        "# Generated by workshop. Edits will be overwritten.\n"
        "# approvals: 1\n"
        "packages/base/ @team-core\n"
    )
    base_receipts = {
        "$answers": {"a": "1"},
        "f1.txt": "h1",
        "pyproject.toml": _owned(base_pyproject.encode("utf-8")),
    }
    base_sha = _commit_branch(
        work,
        "main",
        {
            "pyproject.toml": base_pyproject,
            ".github/CODEOWNERS": base_codeowners,
            ".workshop-rendered": json.dumps(base_receipts, indent=2, sort_keys=True)
            + "\n",
        },
    )

    pr1_pyproject = (
        "[project]\n"
        'name = "acme"\n'
        'version = "0.0.1"\n'
        'requires-python = ">=3.11"\n\n'
        "[tool.uv]\n"
        "package = false\n"
        'default-groups = ["dev"]\n\n'
        "[tool.uv.workspace]\n"
        "members = [\n"
        '    "packages/alpha",\n'
        '    "packages/base",\n'
        "]\n\n"
        "[tool.uv.sources]\n"
        "acme-alpha = { workspace = true }\n"
        "acme-base = { workspace = true }\n\n"
        "[dependency-groups]\n"
        "dev = [\n"
        "    # The workspace members\n"
        '    "acme-alpha",\n'
        '    "acme-base",\n'
        "    # Tools\n"
        '    "pytest>=9.0",\n'
        "]\n\n"
        "# -- workshop: region tables, yours to edit; the render keeps it --\n"
        "[tool.custom]\n"
        "from-pr1 = true\n"
        "# -- workshop: end tables --\n"
    )
    pr1_codeowners = (
        "# Generated by workshop. Edits will be overwritten.\n"
        "# approvals: 1\n"
        "packages/alpha/ @team-alpha\n"
        "packages/base/ @team-core\n"
    )
    pr1_receipts = {
        "$answers": {"a": "1"},
        "f1.txt": "h1",
        "f2.txt": "h2",
        "pyproject.toml": _owned(pr1_pyproject.encode("utf-8")),
    }
    sha1 = _commit_branch(
        work,
        "feat/add-alpha",
        {
            "pyproject.toml": pr1_pyproject,
            ".github/CODEOWNERS": pr1_codeowners,
            ".workshop-rendered": json.dumps(pr1_receipts, indent=2, sort_keys=True)
            + "\n",
        },
    )

    pr2_pyproject = (
        "[project]\n"
        'name = "acme"\n'
        'version = "0.0.1"\n'
        'requires-python = ">=3.11"\n\n'
        "[tool.uv]\n"
        "package = false\n"
        'default-groups = ["dev"]\n\n'
        "[tool.uv.workspace]\n"
        "members = [\n"
        '    "packages/base",\n'
        '    "packages/beta",\n'
        "]\n\n"
        "[tool.uv.sources]\n"
        "acme-base = { workspace = true }\n"
        "acme-beta = { workspace = true }\n\n"
        "[dependency-groups]\n"
        "dev = [\n"
        "    # The workspace members\n"
        '    "acme-base",\n'
        '    "acme-beta",\n'
        "    # Tools\n"
        '    "pytest>=9.0",\n'
        "]\n\n"
        "# -- workshop: region tables, yours to edit; the render keeps it --\n"
        "# -- workshop: end tables --\n"
    )
    pr2_codeowners = (
        "# Generated by workshop. Edits will be overwritten.\n"
        "# approvals: 1\n"
        "packages/base/ @team-core\n"
        "packages/beta/ @team-beta\n"
    )
    pr2_receipts = {
        "$answers": {"a": "1"},
        "f1.txt": "h1",
        "f3.txt": "h3",
        "pyproject.toml": _owned(pr2_pyproject.encode("utf-8")),
    }
    sha2 = _commit_branch(
        work,
        "feat/add-beta",
        {
            "pyproject.toml": pr2_pyproject,
            ".github/CODEOWNERS": pr2_codeowners,
            ".workshop-rendered": json.dumps(pr2_receipts, indent=2, sort_keys=True)
            + "\n",
        },
    )

    consumer = GitBatchBuilder(work, editable_workshop=False)
    editable = GitBatchBuilder(work, editable_workshop=True)

    # --- Refusals & fail-closed conflict cases first ---
    # 1. Editable workshop repos also heal deterministic generated manifests
    # purely in .git/objects without checking out or running PR code.
    assert isinstance(
        editable.synthesize(
            base_sha,
            (
                BatchMember(1, sha1, "feat/add-alpha", "feat: alpha"),
                BatchMember(2, sha2, "feat/add-beta", "feat: beta"),
            ),
        ),
        SynthesizedBatch,
    )

    # 2. Conflicting edit outside deterministic sections (requires-python) refuses.
    sha_outside = _commit_branch(
        work,
        "feat/outside-a",
        {
            "pyproject.toml": pr1_pyproject.replace(
                'requires-python = ">=3.11"', 'requires-python = ">=3.12"'
            )
        },
    )
    sha_outside2 = _commit_branch(
        work,
        "feat/outside-b",
        {
            "pyproject.toml": pr2_pyproject.replace(
                'requires-python = ">=3.11"', 'requires-python = ">=3.13"'
            )
        },
    )
    assert isinstance(
        consumer.synthesize(
            base_sha,
            (
                BatchMember(10, sha_outside, "feat/outside-a", "feat: py312"),
                BatchMember(11, sha_outside2, "feat/outside-b", "feat: py313"),
            ),
        ),
        ConflictResult,
    )

    # 3. Conflicting edit inside user-owned workshop region refuses.
    sha_region_clash = _commit_branch(
        work,
        "feat/region-clash",
        {
            "pyproject.toml": pr2_pyproject.replace(
                "# -- workshop: end tables --\n",
                "[tool.custom]\nfrom-pr2 = true\n# -- workshop: end tables --\n",
            )
        },
    )
    assert isinstance(
        consumer.synthesize(
            base_sha,
            (
                BatchMember(1, sha1, "feat/add-alpha", "feat: alpha"),
                BatchMember(12, sha_region_clash, "feat/region-clash", "feat: region"),
            ),
        ),
        ConflictResult,
    )

    # 4. Same package modified with different extras in dev group refuses.
    sha_dev_clash = _commit_branch(
        work,
        "feat/dev-clash",
        {"pyproject.toml": pr2_pyproject.replace('"acme-beta"', '"acme-alpha[extra]"')},
    )
    assert isinstance(
        consumer.synthesize(
            base_sha,
            (
                BatchMember(1, sha1, "feat/add-alpha", "feat: alpha"),
                BatchMember(13, sha_dev_clash, "feat/dev-clash", "feat: dev clash"),
            ),
        ),
        ConflictResult,
    )

    # 5. Same pattern edited to different owners in CODEOWNERS refuses.
    sha_owners_clash = _commit_branch(
        work,
        "feat/owners-clash",
        {
            ".github/CODEOWNERS": (
                "# Generated by workshop. Edits will be overwritten.\n"
                "# approvals: 1\n"
                "packages/alpha/ @team-other\n"
                "packages/base/ @team-core\n"
            )
        },
    )
    assert isinstance(
        consumer.synthesize(
            base_sha,
            (
                BatchMember(1, sha1, "feat/add-alpha", "feat: alpha"),
                BatchMember(14, sha_owners_clash, "feat/owners-clash", "feat: owners"),
            ),
        ),
        ConflictResult,
    )

    # --- Positive pure-git healing ---
    index_before = (work / ".git" / "index").read_bytes()
    healed = consumer.synthesize(
        base_sha,
        (
            BatchMember(1, sha1, "feat/add-alpha", "feat: alpha"),
            BatchMember(2, sha2, "feat/add-beta", "feat: beta"),
        ),
    )
    assert isinstance(healed, SynthesizedBatch)
    assert (work / ".git" / "index").read_bytes() == index_before
    assert git.head_sha(work) == base_sha

    merged_pyproject = git.file_at(work, healed.tip_sha, "pyproject.toml")
    assert '"packages/alpha"' in merged_pyproject
    assert '"packages/base"' in merged_pyproject
    assert '"packages/beta"' in merged_pyproject
    assert "acme-alpha = { workspace = true }" in merged_pyproject
    assert "acme-beta = { workspace = true }" in merged_pyproject
    assert '"acme-alpha",' in merged_pyproject
    assert '"acme-beta",' in merged_pyproject
    assert "from-pr1 = true" in merged_pyproject

    merged_owners = git.file_at(work, healed.tip_sha, ".github/CODEOWNERS")
    assert "packages/alpha/ @team-alpha" in merged_owners
    assert "packages/base/ @team-core" in merged_owners
    assert "packages/beta/ @team-beta" in merged_owners

    merged_receipts = json.loads(
        git.file_at(work, healed.tip_sha, ".workshop-rendered")
    )
    assert merged_receipts["f2.txt"] == "h2"
    assert merged_receipts["f3.txt"] == "h3"
    assert merged_receipts["pyproject.toml"] == _owned(merged_pyproject.encode("utf-8"))

    # --- Direct parser/merger unit edge cases & clean-receipt auto-refresh ---
    from livery.extensions.queue._batch import (
        _heal_rendered_manifest_tree,
        _parse_codeowners,
        _parse_root_pyproject,
        _three_way_merge_codeowners,
        _three_way_merge_root_pyproject,
        _three_way_merge_str_map,
    )

    # Key deletion on one side in _three_way_merge_str_map.
    assert _three_way_merge_str_map(
        {"a": "1", "b": "2"}, {"a": "1"}, {"a": "1", "b": "2"}
    ) == {"a": "1"}
    assert _three_way_merge_str_map(
        {"a": "1", "b": "2"}, {"a": "1", "b": "2"}, {"a": "1"}
    ) == {"a": "1"}

    # CODEOWNERS fail-closed edge cases and header 3-way merge.
    assert _parse_codeowners("# hdr\n\na @u\n# trailing-comment\nb @v\n") is None
    assert _parse_codeowners("malformed_no_owner\n") is None
    assert _parse_codeowners("a @u\na @v\n") is None
    assert _parse_codeowners("b @v\na @u\n") is None
    assert _three_way_merge_codeowners("bad\n", "a @u\n", "a @u\n") is None
    assert (
        _three_way_merge_codeowners(
            "# h0\na @u\n", "# h0\na @u\nb @v\n", "# h2\na @u\nc @w\n"
        )
        == "# h2\na @u\nb @v\nc @w\n"
    )
    assert (
        _three_way_merge_codeowners("# h0\na @u\n", "# h1\na @u\n", "# h2\na @u\n")
        is None
    )

    # Root pyproject parser/merger edge cases: single-line members, empty lists,
    # unsorted/invalid requirements, unclosed region, heading change on one side.
    assert _parse_root_pyproject("") is None
    assert _parse_root_pyproject("broken = [\n") is None
    assert (
        _parse_root_pyproject(
            '[project]\nname = "x"\n# -- workshop: region r, yours --\n'
        )
        is None
    )
    assert (
        _parse_root_pyproject(
            "[tool.uv.sources]\n# c\na = { workspace = true }\n"
            "# mid-comment\nb = { workspace = true }\n"
        )
        is None
    )
    assert _parse_root_pyproject("[tool.uv.workspace]\nmembers = [1, 2]\n") is None
    assert _parse_root_pyproject('[dependency-groups]\ndev = ["inline"]\n') is None
    assert _parse_root_pyproject("[dependency-groups]\ndev = [\n    123,\n]\n") is None

    single_base = (
        '[project]\nname = "x"\n[tool.uv.workspace]\nmembers = ["packages/b"]\n'
        "[tool.uv.sources]\n# leading\nb = { workspace = true }\n"
        "[dependency-groups]\ndev = []\n"
    )
    single_ours = single_base.replace(
        'members = ["packages/b"]', 'members = ["packages/a", "packages/b"]'
    ).replace(
        "b = { workspace = true }", "a = { workspace = true }\nb = { workspace = true }"
    )
    single_theirs = (
        single_base.replace(
            'members = ["packages/b"]', 'members = ["packages/b", "packages/c"]'
        )
        .replace(
            "b = { workspace = true }",
            "b = { workspace = true }\nc = { workspace = true }",
        )
        .replace('name = "x"', 'name = "y"')
    )
    merged_single = _three_way_merge_root_pyproject(
        single_base, single_ours, single_theirs
    )
    assert merged_single is not None
    assert 'name = "y"' in merged_single
    assert 'members = ["packages/a", "packages/b", "packages/c"]' in merged_single
    assert "dev = []" in merged_single

    # Empty multi-line members after both sides remove the sole member.
    empty_m_base = '[tool.uv.workspace]\nmembers = [\n    "packages/a",\n]\n'
    empty_m_side = "[tool.uv.workspace]\nmembers = [\n]\n"
    merged_empty_m = _three_way_merge_root_pyproject(
        empty_m_base, empty_m_side, empty_m_side
    )
    assert merged_empty_m is not None and "members = []" in merged_empty_m

    # Unsorted dev block edited on both sides fails closed.
    unsorted_base = '[dependency-groups]\ndev = [\n    "z-pkg",\n    "a-pkg",\n]\n'
    unsorted_o = (
        '[dependency-groups]\ndev = [\n    "z-pkg",\n    "a-pkg",\n    "m-pkg",\n]\n'
    )
    unsorted_t = (
        '[dependency-groups]\ndev = [\n    "z-pkg",\n    "a-pkg",\n    "n-pkg",\n]\n'
    )
    assert (
        _three_way_merge_root_pyproject(unsorted_base, unsorted_o, unsorted_t) is None
    )

    # Dev heading changed on theirs only merges cleanly; both changed differently fails.
    hd_base = '[dependency-groups]\ndev = [\n    # h0\n    "a",\n]\n'
    hd_theirs = '[dependency-groups]\ndev = [\n    # h1\n    "a",\n]\n'
    hd_ours_diff = '[dependency-groups]\ndev = [\n    # h2\n    "a",\n]\n'
    assert _three_way_merge_root_pyproject(hd_base, hd_base, hd_theirs) == hd_theirs
    assert _three_way_merge_root_pyproject(hd_base, hd_theirs, hd_base) == hd_theirs
    assert _three_way_merge_root_pyproject(hd_base, hd_ours_diff, hd_theirs) is None

    # Clean `.workshop-rendered` refreshes when only `.github/CODEOWNERS` conflicts.
    assert (
        _heal_rendered_manifest_tree(
            work,
            merge_base_sha=base_sha,
            tip_sha=sha1,
            head_sha=sha2,
            conflict_tree="",
            conflict_paths=(),
        )
        is None
    )
    sha_co1 = _commit_branch(
        work, "feat/co-only-1", {".github/CODEOWNERS": pr1_codeowners}
    )
    sha_co2 = _commit_branch(
        work, "feat/co-only-2", {".github/CODEOWNERS": pr2_codeowners}
    )
    healed_co = consumer.synthesize(
        base_sha,
        (
            BatchMember(21, sha_co1, "feat/co-only-1", "feat: co1"),
            BatchMember(22, sha_co2, "feat/co-only-2", "feat: co2"),
        ),
    )
    assert isinstance(healed_co, SynthesizedBatch)


def test_git_batch_builder_flags_dual_workflow_drift_and_refreshes_clean_receipts(
    tmp_path: Path,
) -> None:
    """Dual-edited generated workflows fail fast; clean receipt drift self-heals."""
    from livery.extensions.queue._batch import _owned_digest

    _bare, work = _init_git_repo_with_remote(tmp_path / "repo")
    base_ci = (
        "# Generated by workshop. Edits will be overwritten.\n"
        "name: ci\n\n"
        "jobs:\n"
        "  check:\n"
        "    steps:\n"
        "      - run: echo check\n"
        "      - key: tools-v1\n\n\n\n"
        "  gate:\n"
        "    steps:\n"
        "      - run: echo gate\n"
    )
    base_custom = (
        "# Hand-authored workflow\n"
        "name: custom\n"
        "jobs:\n"
        "  a:\n    run: echo 1\n\n\n\n"
        "  b:\n    run: echo 2\n"
    )
    base_pyproject = (
        '[project]\nname = "demo"\n\n'
        "[tool.uv.workspace]\nmembers = [\n"
        '    "packages/b",\n'
        '    "packages/c",\n'
        '    "packages/d",\n'
        '    "packages/e",\n'
        '    "packages/f",\n'
        "]\n"
    )
    base_receipts = {"pyproject.toml": _owned_digest(base_pyproject.encode("utf-8"))}
    (work / ".github" / "workflows").mkdir(parents=True)
    (work / ".github" / "workflows" / "ci.yml").write_text(base_ci, encoding="utf-8")
    (work / ".github" / "workflows" / "custom.yml").write_text(
        base_custom, encoding="utf-8"
    )
    (work / "pyproject.toml").write_text(base_pyproject, encoding="utf-8")
    (work / ".workshop-rendered").write_text(
        json.dumps(base_receipts, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "chore: seed workflows and receipts")
    base_sha = git.head_sha(work)

    # 1. Both sides edit distant lines of generated `.github/workflows/ci.yml`:
    #    git merge-tree is textually clean, but GitBatchBuilder flags semantic drift.
    pr1_ci = base_ci.replace("tools-v1", "tools-v2")
    pr2_ci = base_ci + "\n  build-site:\n    steps:\n      - key: tools-v1\n"
    sha_wf1 = _commit_branch(work, "feat/wf-1", {".github/workflows/ci.yml": pr1_ci})
    sha_wf2 = _commit_branch(work, "feat/wf-2", {".github/workflows/ci.yml": pr2_ci})
    builder = GitBatchBuilder(work)
    cross = builder.synthesize(
        base_sha,
        (
            BatchMember(1, sha_wf1, "feat/wf-1", "feat: wf1"),
            BatchMember(2, sha_wf2, "feat/wf-2", "feat: wf2"),
        ),
    )
    assert isinstance(cross, ConflictResult)
    assert cross.kind == "cross-pr-conflict"
    assert cross.conflicting_paths == (".github/workflows/ci.yml",)
    assert "generated workflow drift" in cross.reason

    # Against a base that already contains pr1_ci, pr2_ci is a base-conflict.
    base_conflict = builder.synthesize(
        sha_wf1,
        (BatchMember(2, sha_wf2, "feat/wf-2", "feat: wf2"),),
    )
    assert isinstance(base_conflict, ConflictResult)
    assert base_conflict.kind == "base-conflict"
    assert base_conflict.conflicting_paths == (".github/workflows/ci.yml",)

    # 2. Hand-authored workflows (not `# Generated by workshop.`) still merge cleanly.
    sha_c1 = _commit_branch(
        work,
        "feat/custom-1",
        {".github/workflows/custom.yml": base_custom.replace("echo 1", "echo 1a")},
    )
    sha_c2 = _commit_branch(
        work,
        "feat/custom-2",
        {".github/workflows/custom.yml": base_custom.replace("echo 2", "echo 2b")},
    )
    custom_ok = builder.synthesize(
        base_sha,
        (
            BatchMember(3, sha_c1, "feat/custom-1", "feat: c1"),
            BatchMember(4, sha_c2, "feat/custom-2", "feat: c2"),
        ),
    )
    assert isinstance(custom_ok, SynthesizedBatch)

    # 3. Clean distant edits to `pyproject.toml` whose `.workshop-rendered` conflicts
    #    on `pyproject.toml` heal cleanly with the recomputed digest.
    p1_py = base_pyproject.replace(
        '    "packages/b",\n', '    "packages/a",\n    "packages/b",\n'
    )
    p2_py = base_pyproject.replace(
        '    "packages/f",\n', '    "packages/f",\n    "packages/z",\n'
    )
    sha_p1 = _commit_branch(
        work,
        "feat/py-1",
        {
            "pyproject.toml": p1_py,
            ".workshop-rendered": json.dumps(
                {"pyproject.toml": _owned_digest(p1_py.encode("utf-8"))},
                indent=2,
                sort_keys=True,
            )
            + "\n",
        },
    )
    sha_p2 = _commit_branch(
        work,
        "feat/py-2",
        {
            "pyproject.toml": p2_py,
            ".workshop-rendered": json.dumps(
                {"pyproject.toml": _owned_digest(p2_py.encode("utf-8"))},
                indent=2,
                sort_keys=True,
            )
            + "\n",
        },
    )
    healed_conflict = builder.synthesize(
        base_sha,
        (
            BatchMember(5, sha_p1, "feat/py-1", "feat: p1"),
            BatchMember(6, sha_p2, "feat/py-2", "feat: p2"),
        ),
    )
    assert isinstance(healed_conflict, SynthesizedBatch)
    merged_py = git.file_at(work, healed_conflict.tip_sha, "pyproject.toml")
    merged_rec = json.loads(
        git.file_at(work, healed_conflict.tip_sha, ".workshop-rendered")
    )
    assert merged_rec["pyproject.toml"] == _owned_digest(merged_py.encode("utf-8"))

    # 4. Clean merge where only one PR updated `.workshop-rendered` refreshes the
    #    stale receipt digest in the cleanly merged tree.
    sha_p2_stale = _commit_branch(work, "feat/py-2-stale", {"pyproject.toml": p2_py})
    healed_clean = builder.synthesize(
        base_sha,
        (
            BatchMember(5, sha_p1, "feat/py-1", "feat: p1"),
            BatchMember(7, sha_p2_stale, "feat/py-2-stale", "feat: p2 stale"),
        ),
    )
    assert isinstance(healed_clean, SynthesizedBatch)
    clean_py = git.file_at(work, healed_clean.tip_sha, "pyproject.toml")
    clean_rec = json.loads(
        git.file_at(work, healed_clean.tip_sha, ".workshop-rendered")
    )
    assert clean_rec["pyproject.toml"] == _owned_digest(clean_py.encode("utf-8"))

    # 5. Nested package `.workshop-rendered` refresh, already-fresh no-op, and
    #    defensive guards for malformed receipts or bad refs.
    from livery.extensions.queue._batch import (
        _changed_paths,
        _refresh_clean_receipts_in_tree,
    )

    assert _changed_paths(work, "", base_sha) == frozenset()
    assert _changed_paths(work, base_sha, base_sha) == frozenset()
    assert _changed_paths(work, "0" * 40, base_sha) == frozenset()
    pkg_dir = work / "packages" / "pkg"
    pkg_dir.mkdir(parents=True)
    pkg_py = '[project]\nname = "pkg"\n\n[tool.demo]\na = 1\n\n\n\nb = 2\n'
    (pkg_dir / "pyproject.toml").write_text(pkg_py, encoding="utf-8")
    (pkg_dir / ".workshop-rendered").write_text(
        json.dumps({"pyproject.toml": _owned_digest(pkg_py.encode("utf-8"))}) + "\n",
        encoding="utf-8",
    )
    git.run(work, "checkout", "main")
    git.run(work, "add", "packages/pkg")
    git.run(work, "commit", "-m", "chore: add nested pkg")
    nested_base = git.head_sha(work)
    pkg_v1 = pkg_py.replace("a = 1", "a = 10")
    pkg_v2 = pkg_py.replace("b = 2", "b = 20")
    sha_n1 = _commit_branch(
        work,
        "feat/n1",
        {
            "packages/pkg/pyproject.toml": pkg_v1,
            "packages/pkg/.workshop-rendered": json.dumps(
                {"pyproject.toml": _owned_digest(pkg_v1.encode("utf-8"))}
            )
            + "\n",
        },
    )
    sha_n2 = _commit_branch(work, "feat/n2", {"packages/pkg/pyproject.toml": pkg_v2})
    healed_nested = builder.synthesize(
        nested_base,
        (
            BatchMember(8, sha_n1, "feat/n1", "feat: n1"),
            BatchMember(9, sha_n2, "feat/n2", "feat: n2"),
        ),
    )
    assert isinstance(healed_nested, SynthesizedBatch)
    nested_py = git.file_at(work, healed_nested.tip_sha, "packages/pkg/pyproject.toml")
    nested_rec = json.loads(
        git.file_at(work, healed_nested.tip_sha, "packages/pkg/.workshop-rendered")
    )
    assert nested_rec["pyproject.toml"] == _owned_digest(nested_py.encode("utf-8"))
    # Already-fresh tree returns unchanged; malformed/non-dict manifests are skipped.
    tip_tree = git.run(work, "rev-parse", f"{healed_nested.tip_sha}^{{tree}}").strip()
    assert (
        _refresh_clean_receipts_in_tree(
            work,
            tree=tip_tree,
            shared_paths=frozenset(
                {"packages/pkg/pyproject.toml", "other/unrelated.txt"}
            ),
        )
        == tip_tree
    )
    bad_json_sha = _commit_branch(
        work, "feat/bad-rec", {".workshop-rendered": "{not-json"}
    )
    bad_json_tree = git.run(work, "rev-parse", f"{bad_json_sha}^{{tree}}").strip()
    assert (
        _refresh_clean_receipts_in_tree(
            work, tree=bad_json_tree, shared_paths=frozenset({"pyproject.toml"})
        )
        == bad_json_tree
    )
    list_rec_sha = _commit_branch(
        work, "feat/list-rec", {".workshop-rendered": '["not-a-dict"]\n'}
    )
    list_rec_tree = git.run(work, "rev-parse", f"{list_rec_sha}^{{tree}}").strip()
    assert (
        _refresh_clean_receipts_in_tree(
            work, tree=list_rec_tree, shared_paths=frozenset({"pyproject.toml"})
        )
        == list_rec_tree
    )


def test_queue_eviction_record_persists_and_drives_verdict(
    tmp_path: Path,
) -> None:
    """Queue evictions persist in state and drive exact `_queue_verdict` results."""
    from livery.extensions.queue import EvictionRecord
    from livery.workshop import EXIT_BEHIND, EXIT_CI_FAILED, EXIT_CONFLICTS

    # 1. EvictionRecord / BatchQueueState serialization, dedupe, and malformed skip.
    assert EvictionRecord.from_dict({"pr_number": 0, "head_sha": "a"}) is None
    assert EvictionRecord.from_dict({"pr_number": 1, "head_sha": ""}) is None
    assert (
        EvictionRecord.from_dict(
            {"pr_number": 1, "head_sha": "a" * 40, "action": "unknown"}
        )
        is None
    )
    empty_state = BatchQueueState.from_dict(
        {
            "slots": ["not-a-slot", {"batch_id": ""}],
            "evictions": [
                "bad-entry",
                {"pr_number": 1, "head_sha": "a" * 40, "action": "bogus"},
                {
                    "pr_number": 7,
                    "head_sha": "a" * 40,
                    "action": "evicted-conflict",
                    "reason": "generated workflow drift",
                    "evicted_at": "2026-12-18T11:00:00+00:00",
                },
            ],
        }
    )
    assert empty_state.eviction_for(7, "") is None
    found = empty_state.eviction_for(7, "a" * 40)
    assert found is not None
    assert found.action == "evicted-conflict"
    assert found.reason == "generated workflow drift"
    # Slot replacement preserves recorded evictions; re-evicting same PR replaces old.
    preserved = empty_state.with_slots(())
    assert preserved.eviction_for(7, "a" * 40) == found
    newer = EvictionRecord(
        pr_number=7,
        head_sha="b" * 40,
        action="evicted-red",
        reason="drift.check failed",
    )
    replaced = preserved.with_eviction(newer)
    assert len(replaced.evictions) == 1
    assert replaced.eviction_for(7, "a" * 40) is None
    assert replaced.eviction_for(7, "b" * 40) == newer
    round_trip = BatchQueueState.from_dict(replaced.to_dict())
    assert round_trip == replaced

    # 2. queue_tick records base-conflict and red evictions in state_store.
    fake, repo = _setup_batched_repo()
    pr1 = _open_pr(fake, repo, "feat/drift", settle=True)
    pr2 = _open_pr(fake, repo, "feat/red-batch", settle=True)
    builder = FakeBatchBuilder(
        base_conflicts=(pr1.number,),
        behind_prs=(pr1.number, pr2.number),
        on_push=_push_batch_to_fake(fake, outcome_for=lambda _: "failure"),
    )
    store = MemoryBatchStateStore()
    res1 = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert res1.actions[0].action == "evicted-conflict"
    # Launching PR #2's batch in the same tick preserved PR #1's eviction record.
    ev1 = store.state.eviction_for(pr1.number, pr1.head_sha)
    assert ev1 is not None
    assert ev1.action == "evicted-conflict"

    # Tick 2 sees PR #2's single-PR batch red and records evicted-red.
    res2 = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert res2.actions[0].action == "evicted-red"
    assert store.state.eviction_for(pr1.number, pr1.head_sha) == ev1
    ev2 = store.state.eviction_for(pr2.number, pr2.head_sha)
    assert ev2 is not None
    assert ev2.action == "evicted-red"

    # 3. _queue_verdict turns persisted evictions into actionable verdicts and
    #    ignores manual disarms or moved head SHAs.
    _bare, work = _init_git_repo_with_remote(tmp_path / "verdict-repo")
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["queue"]\n\n'
        '[queue]\nmode = "batched"\n',
        encoding="utf-8",
    )
    git.run(work, "add", "workshop.toml")
    git.run(work, "commit", "-m", "chore: enable batched queue")
    git.run(work, "push", "origin", "main")

    # Create a branch, then advance origin/main so the branch is behind base.
    branch_sha = _commit_branch(work, "feat/behind-pr", {"a.txt": "branch\n"})
    git.run(work, "push", "origin", "feat/behind-pr")
    git.run(work, "checkout", "main")
    (work / "main_only.txt").write_text("main\n", encoding="utf-8")
    git.run(work, "add", "main_only.txt")
    git.run(work, "commit", "-m", "chore: advance main")
    git.run(work, "push", "origin", "main")
    up_to_date_sha = _commit_branch(work, "feat/current-pr", {"b.txt": "current\n"})
    git.run(work, "push", "origin", "feat/current-pr")

    fake_v, repo_v = _setup_batched_repo()
    fake_v.push("acme", "demo", "feat/behind-pr", sha=branch_sha)
    fake_v.settle("acme", "demo", branch_sha)
    pr_behind = repo_v.pr.open("feat/behind-pr", "main", "feat: behind")
    fake_v.push("acme", "demo", "feat/current-pr", sha=up_to_date_sha)
    fake_v.settle("acme", "demo", up_to_date_sha)
    pr_current = repo_v.pr.open("feat/current-pr", "main", "feat: current")

    # Manual disarm (no eviction record) -> None (falls through to EXIT_DISARMED).
    assert _queue_verdict(repo_v, work, pr_behind) is None

    # Recorded conflict eviction while behind -> EXIT_CONFLICTS.
    git_store = GitBatchStateStore(work)
    git_store.write(
        BatchQueueState(
            evictions=(
                EvictionRecord(
                    pr_number=pr_behind.number,
                    head_sha=pr_behind.head_sha,
                    action="evicted-conflict",
                    reason="generated workflow drift in .github/workflows/ci.yml",
                ),
            )
        )
    )
    git.run(work, "checkout", "feat/behind-pr")
    verdict_conflict = _queue_verdict(repo_v, work, pr_behind)
    assert verdict_conflict is not None
    assert verdict_conflict.exit_code == EXIT_CONFLICTS
    assert "generated workflow drift" in verdict_conflict.detail

    # Recorded red eviction while behind -> EXIT_BEHIND.
    git_store.write(
        BatchQueueState(
            evictions=(
                EvictionRecord(
                    pr_number=pr_behind.number,
                    head_sha=pr_behind.head_sha,
                    action="evicted-red",
                    reason="ci.yml: gate (failure)",
                ),
            )
        )
    )
    verdict_behind = _queue_verdict(repo_v, work, pr_behind)
    assert verdict_behind is not None
    assert verdict_behind.exit_code == EXIT_BEHIND
    assert "behind main" in verdict_behind.detail

    # Recorded red eviction when up to date -> EXIT_CI_FAILED (no no-op merge loop).
    git_store.write(
        BatchQueueState(
            evictions=(
                EvictionRecord(
                    pr_number=pr_current.number,
                    head_sha=pr_current.head_sha,
                    action="evicted-red",
                    reason="ci.yml: gate (failure)",
                ),
            )
        )
    )
    git.run(work, "checkout", "feat/current-pr")
    verdict_red = _queue_verdict(repo_v, work, pr_current)
    assert verdict_red is not None
    assert verdict_red.exit_code == EXIT_CI_FAILED

    # New commit on the PR invalidates the old eviction record -> None.
    moved_pr = replace(pr_behind, head_sha="f" * 40)
    assert _queue_verdict(repo_v, work, moved_pr) is None

    # Fallback to repo.pr.is_behind when PR head is not fetched locally (and on
    # ForgeError / GitError), plus non-eviction _record_eviction no-op.
    from livery.extensions.queue import QueueEntry
    from livery.extensions.queue._batched import _record_eviction
    from livery.extensions.queue._hooks import _pr_is_behind

    _record_eviction(store, QueueEntry(99, "waiting", "noop", "a" * 40))
    assert store.state.eviction_for(99, "a" * 40) is None

    unfetched_pr = replace(pr_behind, head_branch="feat/not-local", head_sha="9" * 40)
    assert _pr_is_behind(repo_v, work, unfetched_pr) is False
    # Non-git directory triggers git.GitError fallback to repo.pr.is_behind.
    non_git = tmp_path / "plain-dir"
    non_git.mkdir()
    assert _pr_is_behind(repo_v, non_git, pr_behind) is False
    _patch(
        repo_v.pr,
        "is_behind",
        lambda _n: (_ for _ in ()).throw(ForgeError("unavailable", status=500)),
    )
    assert _pr_is_behind(repo_v, non_git, pr_behind) is False
