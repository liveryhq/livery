"""Tests for live failing-leg visibility and 1-PR batch fail-fast in the merge queue."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Literal, cast

from livery import git
from livery.extensions.queue import (
    DEFAULT_LABEL,
    DEFAULT_URGENT_LABEL,
    BatchMember,
    BatchQueueState,
    BatchState,
    FakeBatchBuilder,
    GitBatchStateStore,
    MemoryBatchStateStore,
    queue_status,
    queue_tick,
)
from livery.extensions.queue._batched import _active_failing_jobs, _format_batch_role
from livery.extensions.queue._hooks import _queue_verdict
from livery.forge import (
    Conclusion,
    ForgeError,
    Job,
    Label,
    Protection,
    PullRequest,
    RepoConfig,
    Repository,
    Run,
    Unsupported,
)
from livery.forge.testing import FakeForge


def _patch(obj: object, name: str, value: object) -> None:
    """Dynamically patch a forge fake method cleanly under strict typecheckers."""
    setattr(obj, name, value)


def _setup_repo() -> tuple[FakeForge, Repository]:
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
        Protection(required_contexts=("gate",), block_on_outdated=False),
    )
    return fake, repo


def _open_pr(
    fake: FakeForge,
    repo: Repository,
    branch: str,
    *,
    title: str = "",
    outcome: Literal["success", "failure", "hang"] = "success",
    settle: bool = True,
    label: str = DEFAULT_LABEL,
) -> PullRequest:
    sha = fake.push("acme", "demo", branch, outcome=outcome)
    if settle:
        fake.settle("acme", "demo", sha)
    pr = repo.pr.open(branch, "main", title or f"feat: {branch}", "")
    repo.pr.add_labels(pr.number, (label,))
    refreshed = repo.pr.get(pr.number)
    assert refreshed is not None
    return refreshed


def _push_batch(
    fake: FakeForge,
    *,
    outcome: Literal["success", "failure", "hang"] = "hang",
    settle: bool = False,
) -> Callable[[str, str, tuple[BatchMember, ...]], str]:
    def _on_push(branch: str, _tip: str, _members: tuple[BatchMember, ...]) -> str:
        sha = fake.push("acme", "demo", branch, outcome=outcome)
        if settle:
            fake.settle("acme", "demo", sha)
        return sha

    return _on_push


def _install_multi_job_checks(
    repo: Repository,
    *,
    runs_by_sha: dict[str, tuple[Run, ...]],
    jobs_by_run: dict[int, tuple[Job, ...]],
    on_jobs_call: Callable[[int], None] | None = None,
) -> tuple[list[int], list[int]]:
    """Patch ``runs``, ``jobs``, ``cancel_run``, and ``rerun`` for test SHAs."""
    orig_runs = repo.checks.runs
    orig_jobs = repo.checks.jobs
    orig_cancel = repo.checks.cancel_run
    orig_rerun = repo.checks.rerun
    cancelled: list[int] = []
    reran: list[int] = []

    def _runs(
        *,
        head_sha: str = "",
        workflow: str = "",
        limit: int = 0,
    ) -> tuple[Run, ...]:
        if head_sha and head_sha in runs_by_sha:
            return runs_by_sha[head_sha]
        return orig_runs(head_sha=head_sha, workflow=workflow, limit=limit)

    def _jobs(run_id: int) -> tuple[Job, ...]:
        if on_jobs_call is not None:
            on_jobs_call(run_id)
        if run_id in jobs_by_run:
            return jobs_by_run[run_id]
        return orig_jobs(run_id)

    def _cancel(run_id: int, *, force: bool = False) -> None:
        if run_id in jobs_by_run:
            cancelled.append(run_id)
            return
        orig_cancel(run_id, force=force)

    def _rerun(run_id: int, *, failed_only: bool = True) -> None:
        if run_id in jobs_by_run:
            reran.append(run_id)
            return
        orig_rerun(run_id, failed_only=failed_only)

    _patch(repo.checks, "runs", _runs)
    _patch(repo.checks, "jobs", _jobs)
    _patch(repo.checks, "cancel_run", _cancel)
    _patch(repo.checks, "rerun", _rerun)
    return cancelled, reran


def _init_git_repo_with_remote(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    bare = tmp_path / "origin.git"
    work = tmp_path / "work"
    git.run(tmp_path, "init", "--bare", "--initial-branch=main", str(bare))
    git.run(tmp_path, "clone", str(bare), str(work))
    git.run(work, "config", "user.name", "Test")
    git.run(work, "config", "user.email", "test@example.com")
    git.run(work, "config", "commit.gpgsign", "false")
    (work / "README.md").write_text("demo\n", encoding="utf-8")
    git.run(work, "add", "README.md")
    git.run(work, "commit", "-m", "chore: init")
    git.run(work, "push", "-u", "origin", "main")
    return work


# --- 1. Refusal, error-guard, and edge-case tests (written first) ---------


def test_active_failing_jobs_guards_errors_empty_runs_and_non_failures() -> None:
    """Guard ForgeError, Unsupported, empty runs, non-failures, and stale attempts."""
    fake, repo = _setup_repo()
    tip_sha = fake.push("acme", "demo", "livery-queue/b-test", outcome="hang")

    # Empty tip SHA returns None without calling the forge.
    assert _active_failing_jobs(repo, "") is None

    # ForgeError and Unsupported from runs() degrade cleanly to None.
    orig_runs = repo.checks.runs
    _patch(
        repo.checks,
        "runs",
        lambda **_kw: (_ for _ in ()).throw(ForgeError("transient", status=503)),
    )
    assert _active_failing_jobs(repo, tip_sha) is None
    _patch(
        repo.checks,
        "runs",
        lambda **_kw: (_ for _ in ()).throw(Unsupported("no runs")),
    )
    assert _active_failing_jobs(repo, tip_sha) is None
    _patch(repo.checks, "runs", orig_runs)

    # No runs at all returns None.
    assert _active_failing_jobs(repo, "0" * 40) is None

    # ForgeError / Unsupported from jobs() degrades cleanly to None.
    active_run = Run(
        id=501,
        workflow="ci.yml",
        head_sha=tip_sha,
        event="push",
        status="running",
        conclusion="",
    )
    _install_multi_job_checks(
        repo, runs_by_sha={tip_sha: (active_run,)}, jobs_by_run={}
    )
    _patch(
        repo.checks,
        "jobs",
        lambda _run_id: (_ for _ in ()).throw(ForgeError("jobs 500", status=500)),
    )
    assert _active_failing_jobs(repo, tip_sha) is None
    _patch(
        repo.checks,
        "jobs",
        lambda _run_id: (_ for _ in ()).throw(Unsupported("no jobs")),
    )
    assert _active_failing_jobs(repo, tip_sha) is None

    # Empty, skipped, neutral, succeeded, and in-progress jobs are NOT failures.
    _install_multi_job_checks(
        repo,
        runs_by_sha={tip_sha: (active_run,)},
        jobs_by_run={501: ()},
    )
    assert _active_failing_jobs(repo, tip_sha) is None

    neutral = cast(Conclusion, "neutral")
    _install_multi_job_checks(
        repo,
        runs_by_sha={tip_sha: (active_run,)},
        jobs_by_run={
            501: (
                Job(1, "check (ubuntu-latest, 3.14)", "completed", "success"),
                Job(2, "docs", "completed", "skipped"),
                Job(3, "advisory", "completed", neutral),
                Job(4, "check (macos-latest, 3.14)", "running", ""),
                Job(5, "gate", "queued", ""),
            )
        },
    )
    assert _active_failing_jobs(repo, tip_sha, required_context="gate") is None

    # Superseded failed run (id=500) ignored when newer run (id=501) is running
    # regardless of API return ordering (ascending or newest-first).
    old_failed = Run(
        id=500,
        workflow="ci.yml",
        head_sha=tip_sha,
        event="push",
        status="completed",
        conclusion="failure",
        attempt=1,
    )
    newer_running = Run(
        id=501,
        workflow="ci.yml",
        head_sha=tip_sha,
        event="push",
        status="running",
        conclusion="",
        attempt=2,
    )
    for ordered_runs in ((old_failed, newer_running), (newer_running, old_failed)):
        _install_multi_job_checks(
            repo,
            runs_by_sha={tip_sha: ordered_runs},
            jobs_by_run={
                500: (Job(10, "check (macos-latest, 3.14)", "completed", "failure"),),
                501: (Job(11, "check (macos-latest, 3.14)", "running", ""),),
            },
        )
        assert _active_failing_jobs(repo, tip_sha, required_context="gate") is None

    # Superseded failed run (id=500) ignored when newer run (id=502) succeeded.
    newer_green = Run(
        id=502,
        workflow="ci.yml",
        head_sha=tip_sha,
        event="push",
        status="completed",
        conclusion="success",
        attempt=2,
    )
    jobs_called: list[int] = []
    _install_multi_job_checks(
        repo,
        runs_by_sha={tip_sha: (old_failed, newer_green)},
        jobs_by_run={
            500: (Job(10, "check (macos-latest, 3.14)", "completed", "failure"),),
            502: (Job(12, "check (macos-latest, 3.14)", "completed", "success"),),
        },
        on_jobs_call=jobs_called.append,
    )
    assert _active_failing_jobs(repo, tip_sha, required_context="gate") is None
    assert jobs_called == []


def test_active_failing_jobs_recognizes_all_failing_conclusions_and_gate_fallback() -> (
    None
):
    """Recognize failure, timed_out, cancelled, action_required, and gate failure."""
    fake, repo = _setup_repo()
    tip_sha = fake.push("acme", "demo", "livery-queue/b-conc", outcome="hang")
    run = Run(
        id=601,
        workflow="ci.yml",
        head_sha=tip_sha,
        event="push",
        status="running",
        conclusion="",
    )

    for raw in ("failure", "timed_out", "cancelled", "action_required"):
        conc = cast(Conclusion, raw)
        _install_multi_job_checks(
            repo,
            runs_by_sha={tip_sha: (run,)},
            jobs_by_run={
                601: (
                    Job(1, f"job-{raw}", "completed", conc),
                    Job(2, "check (ubuntu-latest, 3.14)", "running", ""),
                )
            },
        )
        found = _active_failing_jobs(repo, tip_sha, required_context="gate")
        assert found is not None
        assert found.job_names == (f"job-{raw}",)
        assert f"job-{raw} ({raw})" in found.detail
        assert found.run == run
        assert found.attempts == 1

    # Multiple failing workflows collapse into target_run=None, attempts=2.
    run_a = Run(
        id=611,
        workflow="ci.yml",
        head_sha=tip_sha,
        event="push",
        status="running",
        conclusion="",
    )
    run_b = Run(
        id=612,
        workflow="docs.yml",
        head_sha=tip_sha,
        event="push",
        status="completed",
        conclusion="failure",
    )
    _install_multi_job_checks(
        repo,
        runs_by_sha={tip_sha: (run_a, run_b)},
        jobs_by_run={
            611: (Job(1, "check (macos-latest, 3.14)", "completed", "failure"),),
            612: (Job(2, "docs", "completed", "failure"),),
        },
    )
    multi = _active_failing_jobs(repo, tip_sha, required_context="gate")
    assert multi is not None
    assert multi.job_names == ("check (macos-latest, 3.14)", "docs")
    assert multi.run is None
    assert multi.attempts == 2
    assert "ci.yml:" in multi.detail and "docs.yml:" in multi.detail

    # When only required_context (gate) failed, still report it.
    _install_multi_job_checks(
        repo,
        runs_by_sha={tip_sha: (run,)},
        jobs_by_run={
            601: (
                Job(1, "check (ubuntu-latest, 3.14)", "completed", "success"),
                Job(2, "gate", "completed", "failure"),
            )
        },
    )
    gate_found = _active_failing_jobs(repo, tip_sha, required_context="gate")
    assert gate_found is not None
    assert gate_found.job_names == ("gate",)


def test_format_batch_role_caps_failing_jobs_and_handles_all_phases() -> None:
    """Role badge caps at 2 names + '+N more' across landing, bisect, speculative."""
    m1 = BatchMember(1, "a" * 40, "feat/a", "feat: a")
    m2 = BatchMember(2, "b" * 40, "feat/b", "feat: b")

    solo = BatchState("b1", "livery-queue/b1", "0" * 40, "1" * 40, "running", (m1,))
    assert (
        _format_batch_role(1, solo, failing_jobs=("check (macos-latest, 3.14)",))
        == "batch #1 [1 PR, failing: check (macos-latest, 3.14)]"
    )
    assert (
        _format_batch_role(
            1,
            solo,
            failing_jobs=(
                "check (macos-latest, 3.14)",
                "check (windows-latest, 3.14)",
                "docs",
                "check (macos-latest, 3.14)",  # duplicate collapsed
            ),
        )
        == "batch #1 [1 PR, failing: check (macos-latest, 3.14),"
        " check (windows-latest, 3.14) +1 more]"
    )

    bisect = BatchState(
        "b2",
        "livery-queue/b2",
        "0" * 40,
        "1" * 40,
        "running",
        (m1,),
        parent_batch="livery-queue/b0",
    )
    assert (
        _format_batch_role(1, bisect, failing_jobs=("check (macos-latest, 3.14)",))
        == "batch #1 [1 PR, bisecting, failing: check (macos-latest, 3.14)]"
    )

    spec = BatchState("b3", "livery-queue/b3", "1" * 40, "2" * 40, "running", (m1, m2))
    assert (
        _format_batch_role(
            2,
            spec,
            total_slots=2,
            speculative_mode=True,
            failing_jobs=("docs",),
        )
        == "train #2 [2 PRs, speculative, failing: docs]"
    )

    landing = BatchState("b4", "livery-queue/b4", "0" * 40, "1" * 40, "landing", (m1,))
    assert (
        _format_batch_role(1, landing, failing_jobs=("docs",))
        == "batch #1 [1 PR, landing]"
    )


# --- 2. Live failing-leg visibility in queue_status & _queue_verdict ------


def test_queue_status_and_verdict_surface_live_failing_jobs(tmp_path: Path) -> None:
    """queue_status and _queue_verdict surface failing legs and query jobs once."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/one")
    pr2 = _open_pr(fake, repo, "feat/two")

    builder = FakeBatchBuilder(on_push=_push_batch(fake, outcome="hang", settle=False))
    store = MemoryBatchStateStore()
    queue_tick(
        repo, mode="batched", batch_window_seconds=0, builder=builder, state_store=store
    )
    slot = store.state.slots[0]
    run = Run(
        id=701,
        workflow="ci.yml",
        head_sha=slot.tip_sha,
        event="push",
        status="running",
        conclusion="",
    )
    jobs_calls: list[int] = []
    _install_multi_job_checks(
        repo,
        runs_by_sha={slot.tip_sha: (run,)},
        jobs_by_run={
            701: (
                Job(1, "check (macos-latest, 3.14)", "completed", "failure"),
                Job(2, "check (ubuntu-latest, 3.14)", "running", ""),
                Job(3, "gate", "queued", ""),
            )
        },
        on_jobs_call=jobs_calls.append,
    )

    entries = queue_status(repo, state_store=store)
    assert len(entries) == 2
    expected_role = "batch #1 [2 PRs, failing: check (macos-latest, 3.14)]"
    assert entries[0].batch_role == expected_role
    assert entries[1].batch_role == expected_role
    assert expected_role in entries[0].detail
    assert jobs_calls.count(701) == 1  # cached per tip_sha, not once per PR member

    # Verify _queue_verdict (used by `fm status`) surfaces the same live failure badge.
    work = _init_git_repo_with_remote(tmp_path / "status-repo")
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["queue"]\n\n'
        '[queue]\nmode = "batched"\n',
        encoding="utf-8",
    )
    GitBatchStateStore(work).write(store.state)
    verdict = _queue_verdict(repo, work, pr1)
    assert verdict is not None
    assert expected_role in verdict.state
    assert expected_role in verdict.detail
    assert verdict.watch_sha == slot.tip_sha
    assert pr2.number == entries[1].pr_number

    # A landing slot never queries live failing jobs or shows a failing badge.
    landing_store = MemoryBatchStateStore(
        BatchQueueState(
            slots=(
                BatchState(
                    batch_id=slot.batch_id,
                    branch=slot.branch,
                    base_sha=slot.base_sha,
                    tip_sha=slot.tip_sha,
                    status="landing",
                    members=slot.members,
                ),
            )
        )
    )
    jobs_calls.clear()
    landing_entries = queue_status(repo, state_store=landing_store)
    assert landing_entries[0].batch_role == "batch #1 [2 PRs, landing]"
    assert 701 not in jobs_calls


# --- 3. 1-PR batch fail-fast in batched_queue_tick ------------------------


def test_single_pr_batch_fail_fast_cancels_evicts_and_advances() -> None:
    """1-PR batch with a failing leg cancels, evicts, and advances immediately."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/broken-solo")
    pr2 = _open_pr(fake, repo, "feat/healthy-next")

    # Launch a 1-PR batch for pr1 (e.g. max_batch_size=1, behind main).
    builder = FakeBatchBuilder(
        behind_prs=(pr1.number, pr2.number),
        on_push=_push_batch(fake, outcome="hang", settle=False),
    )
    store = MemoryBatchStateStore()
    first = queue_tick(
        repo,
        mode="batched",
        max_batch_size=1,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert len(store.state.slots) == 1
    slot1 = store.state.slots[0]
    assert [m.number for m in slot1.members] == [pr1.number]
    assert first.actions[0].action == "waiting"

    run = Run(
        id=801,
        workflow="ci.yml",
        head_sha=slot1.tip_sha,
        event="push",
        status="running",
        conclusion="",
    )
    cancelled, _reran = _install_multi_job_checks(
        repo,
        runs_by_sha={slot1.tip_sha: (run,)},
        jobs_by_run={
            801: (
                Job(1, "check (macos-latest, 3.14)", "completed", "failure"),
                Job(2, "check (ubuntu-latest, 3.14)", "running", ""),
                Job(3, "check (windows-latest, 3.14)", "running", ""),
                Job(4, "gate", "queued", ""),
            )
        },
    )

    second = queue_tick(
        repo,
        mode="batched",
        max_batch_size=1,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )

    # In-flight run cancelled, batch branch deleted, pr1 evicted naming the job!
    assert cancelled == [801]
    assert slot1.branch in builder.deleted_branches
    evictions = [a for a in second.actions if a.action == "evicted-red"]
    assert len(evictions) == 1
    assert evictions[0].pr_number == pr1.number
    assert "check (macos-latest, 3.14)" in evictions[0].detail

    refreshed1 = repo.pr.get(pr1.number)
    assert refreshed1 is not None and DEFAULT_LABEL not in refreshed1.labels
    comments = fake.comment_bodies("acme", "demo", pr1.number, kind="pr")
    assert any("check (macos-latest, 3.14)" in body for body in comments)

    # Queue immediately advanced to pr2 in the same tick!
    assert len(store.state.slots) == 1
    assert [m.number for m in store.state.slots[0].members] == [pr2.number]
    assert second.remaining == (pr2.number,)


def test_single_pr_batch_fail_fast_cascade_cancels_downstream_speculative() -> None:
    """1-PR lead fail-fast also cascade-cancels downstream speculative slot runs."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/solo-lead")
    pr2 = _open_pr(fake, repo, "feat/spec-downstream")

    builder = FakeBatchBuilder(
        behind_prs=(pr1.number, pr2.number),
        on_push=_push_batch(fake, outcome="hang", settle=False),
    )
    store = MemoryBatchStateStore()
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

    run1 = Run(
        id=811,
        workflow="ci.yml",
        head_sha=slot1.tip_sha,
        event="push",
        status="running",
        conclusion="",
    )
    run2 = Run(
        id=812,
        workflow="ci.yml",
        head_sha=slot2.tip_sha,
        event="push",
        status="running",
        conclusion="",
    )
    cancelled, _reran = _install_multi_job_checks(
        repo,
        runs_by_sha={slot1.tip_sha: (run1,), slot2.tip_sha: (run2,)},
        jobs_by_run={
            811: (
                Job(1, "check (macos-latest, 3.14)", "completed", "failure"),
                Job(2, "check (ubuntu-latest, 3.14)", "running", ""),
            ),
            812: (Job(3, "check (ubuntu-latest, 3.14)", "running", ""),),
        },
    )

    result = queue_tick(
        repo,
        mode="speculative",
        max_batch_size=1,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )

    assert cancelled == [811, 812]
    assert slot1.branch in builder.deleted_branches
    assert slot2.branch in builder.deleted_branches
    assert any(
        a.action == "evicted-red" and a.pr_number == pr1.number for a in result.actions
    )
    assert result.remaining == (pr2.number,)


def test_single_pr_batch_fail_fast_flaky_retry_first_then_evicts_on_second_fail() -> (
    None
):
    """Flaky 1-PR live failure triggers one cancel+rerun; second failure evicts."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/flaky-solo")

    builder = FakeBatchBuilder(
        behind_prs=(pr1.number,),
        on_push=_push_batch(fake, outcome="hang", settle=False),
    )
    store = MemoryBatchStateStore()
    queue_tick(
        repo,
        mode="batched",
        max_batch_size=1,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    slot = store.state.slots[0]
    run = Run(
        id=821,
        workflow="ci.yml",
        head_sha=slot.tip_sha,
        event="push",
        status="running",
        conclusion="",
        attempt=1,
    )
    cancelled, reran = _install_multi_job_checks(
        repo,
        runs_by_sha={slot.tip_sha: (run,)},
        jobs_by_run={
            821: (
                Job(1, "check (macos-latest, 3.14)", "completed", "failure"),
                Job(2, "check (ubuntu-latest, 3.14)", "running", ""),
            )
        },
    )

    # First live failure with flaky unit: cancel + rerun, set flaky_retried=True.
    tick1 = queue_tick(
        repo,
        mode="batched",
        max_batch_size=1,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
        batch_flaky_lookup=lambda _sha, _br, _extra: ("tests/test_flaky.py",),
    )
    assert cancelled == [821]
    assert reran == [821]
    assert len(store.state.slots) == 1
    assert store.state.slots[0].flaky_retried is True
    assert tick1.actions[0].action == "waiting"
    assert "re-running flagged flaky unit(s)" in tick1.actions[0].detail
    assert "tests/test_flaky.py" in tick1.actions[0].detail
    assert tick1.remaining == (pr1.number,)

    # Second live failure after flaky_retried=True: fail-fast cancel + evict.
    tick2 = queue_tick(
        repo,
        mode="batched",
        max_batch_size=1,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
        batch_flaky_lookup=lambda _sha, _br, _extra: ("tests/test_flaky.py",),
    )
    assert cancelled == [821, 821]
    assert len(store.state.slots) == 0
    assert len(tick2.actions) == 1
    assert tick2.actions[0].action == "evicted-red"
    assert tick2.actions[0].pr_number == pr1.number
    assert "check (macos-latest, 3.14)" in tick2.actions[0].detail
    assert tick2.remaining == ()


def test_single_pr_batch_flaky_async_cancel_waits_without_false_eviction() -> None:
    """When flaky cancel succeeds and rerun returns 409, wait instead of evicting."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/flaky-async")

    builder = FakeBatchBuilder(
        behind_prs=(pr1.number,),
        on_push=_push_batch(fake, outcome="hang", settle=False),
    )
    store = MemoryBatchStateStore()
    queue_tick(
        repo,
        mode="batched",
        max_batch_size=1,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    slot = store.state.slots[0]
    run = Run(
        id=831,
        workflow="ci.yml",
        head_sha=slot.tip_sha,
        event="push",
        status="running",
        conclusion="",
        attempt=1,
    )
    cancelled, _reran = _install_multi_job_checks(
        repo,
        runs_by_sha={slot.tip_sha: (run,)},
        jobs_by_run={
            831: (
                Job(1, "check (macos-latest, 3.14)", "completed", "failure"),
                Job(2, "check (ubuntu-latest, 3.14)", "running", ""),
            )
        },
    )
    _patch(
        repo.checks,
        "rerun",
        lambda _run_id, **_kw: (_ for _ in ()).throw(
            ForgeError("run still cancelling", status=409)
        ),
    )

    result = queue_tick(
        repo,
        mode="batched",
        max_batch_size=1,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
        batch_flaky_lookup=lambda _sha, _br, _extra: ("tests/test_flaky.py",),
    )
    assert cancelled == [831]
    assert len(store.state.slots) == 1
    assert result.actions[0].action == "waiting"
    assert "tests/test_flaky.py" in result.actions[0].detail
    assert result.remaining == (pr1.number,)


def test_single_pr_batch_flaky_completed_run_reruns_without_cancelling() -> None:
    """Completed failed workflow while combined status is pending reruns directly."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/flaky-completed")

    builder = FakeBatchBuilder(
        behind_prs=(pr1.number,),
        on_push=_push_batch(fake, outcome="hang", settle=False),
    )
    store = MemoryBatchStateStore()
    queue_tick(
        repo,
        mode="batched",
        max_batch_size=1,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    slot = store.state.slots[0]
    run = Run(
        id=835,
        workflow="ci.yml",
        head_sha=slot.tip_sha,
        event="push",
        status="completed",
        conclusion="failure",
        attempt=1,
    )
    cancelled, reran = _install_multi_job_checks(
        repo,
        runs_by_sha={slot.tip_sha: (run,)},
        jobs_by_run={
            835: (Job(1, "check (macos-latest, 3.14)", "completed", "failure"),)
        },
    )

    result = queue_tick(
        repo,
        mode="batched",
        max_batch_size=1,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
        batch_flaky_lookup=lambda _sha, _br, _extra: ("tests/test_flaky.py",),
    )
    assert cancelled == []
    assert reran == [835]
    assert store.state.slots[0].flaky_retried is True
    assert result.actions[0].action == "waiting"
    assert "re-running flagged flaky unit(s)" in result.actions[0].detail


def test_multi_pr_batch_waits_for_settle_while_surfacing_live_failure() -> None:
    """Multi-PR batch with a failing leg waits for completion without cancelling."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/one")
    pr2 = _open_pr(fake, repo, "feat/two")
    pr3 = _open_pr(fake, repo, "feat/three")

    builder = FakeBatchBuilder(
        on_push=_push_batch(fake, outcome="hang", settle=False),
    )
    store = MemoryBatchStateStore()
    queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=1,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    slot = store.state.slots[0]
    assert [m.number for m in slot.members] == [pr1.number, pr2.number]

    run = Run(
        id=841,
        workflow="ci.yml",
        head_sha=slot.tip_sha,
        event="push",
        status="running",
        conclusion="",
    )
    cancelled, _reran = _install_multi_job_checks(
        repo,
        runs_by_sha={slot.tip_sha: (run,)},
        jobs_by_run={
            841: (
                Job(1, "check (macos-latest, 3.14)", "completed", "failure"),
                Job(2, "check (ubuntu-latest, 3.14)", "running", ""),
                Job(3, "gate", "queued", ""),
            )
        },
    )

    result = queue_tick(
        repo,
        mode="speculative",
        max_batch_size=2,
        max_speculative=2,
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )

    # Not cancelled, evicted, or bisected; no new speculative slot behind failing lead.
    assert cancelled == []
    assert builder.deleted_branches == []
    assert len(store.state.slots) == 1
    assert len(result.actions) == 1
    assert result.actions[0].action == "waiting"
    assert "failing: check (macos-latest, 3.14)" in result.actions[0].detail
    assert result.remaining == (pr1.number, pr2.number, pr3.number)
