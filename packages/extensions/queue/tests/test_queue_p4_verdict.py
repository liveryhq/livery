"""Phase P4 tests for _check_verdict, legs-only waits, and non-required workflows."""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

import pytest

from livery.extensions.queue import (
    DEFAULT_LABEL,
    DEFAULT_REQUIRED_CONTEXT,
    DEFAULT_URGENT_LABEL,
    BatchMember,
    FakeBatchBuilder,
    MemoryBatchStateStore,
    queue_status,
    queue_tick,
)
from livery.extensions.queue._batched import _active_failing_jobs
from livery.extensions.queue._engine import _check_verdict
from livery.forge import (
    CombinedStatus,
    Job,
    Label,
    Protection,
    PullRequest,
    RepoConfig,
    Repository,
    Run,
)
from livery.forge.testing import FakeForge


def _setup_repo(
    *, required_contexts: tuple[str, ...] = ("gate",)
) -> tuple[FakeForge, Repository]:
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
        Protection(required_contexts=required_contexts, block_on_outdated=False),
    )
    return fake, repo


def _open_pr(
    fake: FakeForge,
    repo: Repository,
    branch: str,
    *,
    outcome: Literal["success", "failure", "hang"] = "success",
    settle: bool = True,
) -> PullRequest:
    sha = fake.push("acme", "demo", branch, outcome=outcome)
    if settle:
        fake.settle("acme", "demo", sha)
    pr = repo.pr.open(branch, "main", f"feat: {branch}", "")
    repo.pr.add_labels(pr.number, (DEFAULT_LABEL,))
    refreshed = repo.pr.get(pr.number)
    assert refreshed is not None
    return refreshed


def _push_batch(
    fake: FakeForge,
    *,
    outcome: Literal["success", "failure", "hang"] = "hang",
) -> Callable[[str, str, tuple[BatchMember, ...]], str]:
    def _on_push(branch: str, _tip: str, _members: tuple[BatchMember, ...]) -> str:
        return fake.push("acme", "demo", branch, outcome=outcome)

    return _on_push


def test_batch_tip_legs_only_waits_and_never_merges_early() -> None:
    """A batch tip listing only legs: success waits and does not merge before gate."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/one")
    pr2 = _open_pr(fake, repo, "feat/two")

    builder = FakeBatchBuilder(on_push=_push_batch(fake, outcome="success"))
    store = MemoryBatchStateStore()

    # Tick 1 launches the 2-PR batch on tip_sha.
    launch = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert launch.actions[0].action == "waiting"
    assert len(store.state.slots) == 1
    slot = store.state.slots[0]

    # Reproduce the GitHub gap between `legs` completing and `check`/`gate` starting:
    # CombinedStatus reads "success" (1 context) because only `legs` exists so far.
    fake.start_runs("acme", "demo", slot.tip_sha)
    batch_run = repo.checks.runs(head_sha=slot.tip_sha)[0]
    fake.set_run_jobs(
        "acme",
        "demo",
        batch_run.id,
        (Job(id=101, name="legs", status="completed", conclusion="success"),),
    )
    assert repo.checks.status(slot.tip_sha) == CombinedStatus(
        state="success", contexts=1
    )

    verdict = _check_verdict(
        repo, slot.tip_sha, required_context=DEFAULT_REQUIRED_CONTEXT
    )
    assert verdict.state == "pending"
    assert "waiting for gate" in verdict.detail

    tick_legs_only = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert tick_legs_only.actions[0].action == "waiting"
    assert "waiting for gate" in tick_legs_only.actions[0].detail
    got1 = repo.pr.get(pr1.number)
    got2 = repo.pr.get(pr2.number)
    assert got1 is not None and not got1.merged
    assert got2 is not None and not got2.merged
    assert len(store.state.slots) == 1

    # Even if a run appears completed with only `legs` (no `gate` job), still wait.
    fake.settle("acme", "demo", slot.tip_sha)
    fake.set_run_jobs(
        "acme",
        "demo",
        batch_run.id,
        (Job(id=101, name="legs", status="completed", conclusion="success"),),
    )
    tick_completed_no_gate = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert tick_completed_no_gate.actions[0].action == "waiting"
    assert "waiting for gate" in tick_completed_no_gate.actions[0].detail

    # Once `gate` exists and succeeded on the completed run, the batch merges cleanly.
    fake.set_run_jobs(
        "acme",
        "demo",
        batch_run.id,
        (
            Job(id=101, name="legs", status="completed", conclusion="success"),
            Job(id=102, name="check", status="completed", conclusion="success"),
            Job(id=103, name="gate", status="completed", conclusion="success"),
        ),
    )
    tick_green = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert [(a.pr_number, a.action) for a in tick_green.actions] == [
        (pr1.number, "merged"),
        (pr2.number, "merged"),
    ]


def test_serial_legs_only_empty_runs_and_running_gate_never_turn_green(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CombinedStatus(success) alone never returns green before completed gate."""
    fake, repo = _setup_repo()
    pr = _open_pr(fake, repo, "feat/legs-serial", settle=False)
    fake.start_runs("acme", "demo", pr.head_sha)
    run = repo.checks.runs(head_sha=pr.head_sha)[0]
    fake.set_run_jobs(
        "acme",
        "demo",
        run.id,
        (Job(id=11, name="legs", status="completed", conclusion="success"),),
    )
    assert queue_status(repo)[0].state == "waiting"
    assert "waiting for gate" in queue_status(repo)[0].detail
    assert queue_tick(repo).actions[0].action == "waiting"

    # Even if `gate` already succeeded inside an in-progress run, wait for completion.
    fake.set_run_jobs(
        "acme",
        "demo",
        run.id,
        (Job(id=12, name="gate", status="completed", conclusion="success"),),
    )
    assert _check_verdict(repo, pr.head_sha, required_context="gate").state == "pending"

    # CombinedStatus(success) with zero runs still waits for required_context.
    with monkeypatch.context() as mp:
        mp.setattr(
            repo.checks,
            "status",
            lambda _sha: CombinedStatus(state="success", contexts=1),
        )
        mp.setattr(repo.checks, "runs", lambda **_kw: ())
        verdict = _check_verdict(repo, pr.head_sha, required_context="gate")
        assert verdict.state == "pending"
        assert "waiting for gate" in verdict.detail
        # With empty required_context and no runs, green is allowed.
        assert _check_verdict(repo, pr.head_sha, required_context="").state == "green"


def test_non_required_workflow_failure_beside_green_gate_does_not_evict() -> None:
    """A failing unrelated workflow beside a green gate merges with a note."""
    fake, repo = _setup_repo()
    pr = _open_pr(fake, repo, "feat/non-required-red")
    fake.add_workflow_run(
        "acme",
        "demo",
        pr.head_sha,
        workflow="advisory.yml",
        event="pull_request",
        status="completed",
        conclusion="failure",
        jobs=(
            Job(id=501, name="advisory-lint", status="completed", conclusion="failure"),
        ),
    )
    # CombinedStatus is failure because advisory.yml failed.
    assert repo.checks.status(pr.head_sha) == CombinedStatus(
        state="failure", contexts=2
    )

    # Verdict is green with a note naming the non-required workflow failure.
    verdict = _check_verdict(repo, pr.head_sha, required_context="gate")
    assert verdict.state == "green"
    assert "advisory.yml: advisory-lint (failure)" in verdict.note

    # queue_status reports ready with the note.
    status_rows = queue_status(repo)
    assert status_rows[0].state == "ready"
    assert "non-required check failed" in status_rows[0].detail

    # Serial queue_tick merges (does NOT evict as required check failed!).
    res = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res.actions] == [(pr.number, "merged")]
    assert "advisory.yml: advisory-lint (failure)" in res.actions[0].detail
    assert fake.comment_bodies("acme", "demo", pr.number, kind="pr") == ()


def test_batched_non_required_workflow_failure_lands_and_does_not_early_evict() -> None:
    """Non-required workflow failure neither early-evicts nor blocks a green batch."""
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat/b1")
    pr2 = _open_pr(fake, repo, "feat/b2")

    builder = FakeBatchBuilder(on_push=_push_batch(fake, outcome="success"))
    store = MemoryBatchStateStore()
    queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    slot = store.state.slots[0]

    # While ci.yml is still running with gate queued, an unrelated workflow fails:
    # _active_failing_jobs must ignore it and _check_verdict must stay pending.
    fake.start_runs("acme", "demo", slot.tip_sha)
    ci_run = repo.checks.runs(head_sha=slot.tip_sha)[0]
    fake.set_run_jobs(
        "acme",
        "demo",
        ci_run.id,
        (
            Job(id=201, name="check", status="running", conclusion=""),
            Job(id=202, name="gate", status="queued", conclusion=""),
        ),
    )
    fake.add_workflow_run(
        "acme",
        "demo",
        slot.tip_sha,
        workflow="codeql.yml",
        event="push",
        status="completed",
        conclusion="failure",
        jobs=(Job(id=203, name="analyze", status="completed", conclusion="failure"),),
    )
    assert _active_failing_jobs(repo, slot.tip_sha, required_context="gate") is None

    # Even while ci.yml only has legs: success and codeql.yml failed -> still pending.
    fake.set_run_jobs(
        "acme",
        "demo",
        ci_run.id,
        (Job(id=200, name="legs", status="completed", conclusion="success"),),
    )
    mid_verdict = _check_verdict(repo, slot.tip_sha, required_context="gate")
    assert mid_verdict.state == "pending"
    assert "codeql.yml: analyze (failure)" in mid_verdict.note

    # Once ci.yml settles green with gate: success, batch lands cleanly with note.
    fake.settle("acme", "demo", slot.tip_sha)
    land = queue_tick(
        repo,
        mode="batched",
        batch_window_seconds=0,
        builder=builder,
        state_store=store,
    )
    assert [(a.pr_number, a.action) for a in land.actions] == [
        (pr1.number, "merged"),
        (pr2.number, "merged"),
    ]
    assert "codeql.yml: analyze (failure)" in land.actions[0].detail


def test_protection_extra_required_contexts_and_gitea_context_spelling() -> None:
    """Every required protection context must pass; Gitea spelling matches push/PR."""
    fake, repo = _setup_repo(required_contexts=("gate", "security-scan"))
    pr = _open_pr(fake, repo, "feat/two-contexts")

    # Only `gate` ran -> must wait for `security-scan`.
    wait_res = queue_tick(repo)
    assert wait_res.actions[0].action == "waiting"
    assert "waiting for security-scan" in wait_res.actions[0].detail

    # If `security-scan` fails -> evicted-red.
    sec_run_id = fake.add_workflow_run(
        "acme",
        "demo",
        pr.head_sha,
        workflow="security.yml",
        event="pull_request",
        status="completed",
        conclusion="failure",
        jobs=(
            Job(id=301, name="security-scan", status="completed", conclusion="failure"),
        ),
    )
    assert sec_run_id > 0
    red_res = queue_tick(repo)
    assert red_res.actions[0].action == "evicted-red"
    assert "security.yml: security-scan (failure)" in red_res.actions[0].detail

    # New PR with both required contexts passing -> merges.
    pr2 = _open_pr(fake, repo, "feat/both-green")
    fake.add_workflow_run(
        "acme",
        "demo",
        pr2.head_sha,
        workflow="security.yml",
        event="pull_request",
        status="completed",
        conclusion="success",
        jobs=(
            Job(id=302, name="security-scan", status="completed", conclusion="success"),
        ),
    )
    ok_res = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in ok_res.actions] == [(pr2.number, "merged")]

    # Gitea branch protection context spelling matches both pull_request and push runs.
    fake_gt, repo_gt = _setup_repo(required_contexts=("ci / gate (pull_request)",))
    pr_gt = _open_pr(fake_gt, repo_gt, "feat/gitea-ctx")
    gt_res = queue_tick(repo_gt)
    assert [(a.pr_number, a.action) for a in gt_res.actions] == [
        (pr_gt.number, "merged")
    ]


def test_ci_failure_before_gate_exists_still_surfaces_red_or_unfinished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ci.yml fails before gate exists (legs fail or startup_failure), evict."""
    fake, repo = _setup_repo()
    pr = _open_pr(fake, repo, "feat/legs-failed", outcome="failure")
    run = repo.checks.runs(head_sha=pr.head_sha)[0]
    fake.set_run_jobs(
        "acme",
        "demo",
        run.id,
        (Job(id=401, name="legs", status="completed", conclusion="failure"),),
    )
    res = queue_tick(repo)
    assert [(a.pr_number, a.action) for a in res.actions] == [
        (pr.number, "evicted-red")
    ]
    assert "ci.yml: legs (failure)" in res.actions[0].detail

    # startup_failure: completed failure run with 0 jobs -> red.
    pr2 = _open_pr(fake, repo, "feat/startup-fail", outcome="failure")
    with monkeypatch.context() as mp:
        mp.setattr(
            repo.checks,
            "runs",
            lambda **_kw: (
                Run(
                    id=901,
                    workflow="ci.yml",
                    head_sha=pr2.head_sha,
                    event="pull_request",
                    status="completed",
                    conclusion="failure",
                ),
            ),
        )
        mp.setattr(repo.checks, "jobs", lambda _rid: ())
        verdict = _check_verdict(repo, pr2.head_sha, required_context="gate")
        assert verdict.state == "red"
        assert "ci.yml (failure)" in verdict.detail

    # Cancelled legs before gate exists -> unfinished (triggers rerun, not eviction).
    pr3 = _open_pr(fake, repo, "feat/legs-cancelled", outcome="failure")
    run3 = repo.checks.runs(head_sha=pr3.head_sha)[0]
    fake.set_run_jobs(
        "acme",
        "demo",
        run3.id,
        (Job(id=402, name="legs", status="completed", conclusion="cancelled"),),
    )
    verdict3 = _check_verdict(repo, pr3.head_sha, required_context="gate")
    assert verdict3.state == "unfinished"
    assert "legs (cancelled)" in verdict3.detail


def test_context_matching_and_empty_required_context_edges() -> None:
    """Cover context-matching edge cases, empty base_branch, and empty context."""
    from livery.extensions.queue._engine import (
        _context_matches_job,
        _protection_required_contexts,
    )

    fake, repo = _setup_repo()
    pr = _open_pr(fake, repo, "feat/edge-ctx")
    sample_run = Run(
        id=1,
        workflow=".gitea/workflows/ci.yml",
        head_sha=pr.head_sha,
        event="pull_request",
        status="completed",
        conclusion="success",
    )
    empty_wf_run = Run(
        id=2,
        workflow="",
        head_sha=pr.head_sha,
        event="push",
        status="completed",
        conclusion="success",
    )
    gate_job = Job(id=1, name="gate", status="completed", conclusion="success")
    assert _context_matches_job("", sample_run, gate_job) is False
    assert _context_matches_job("ci / gate", sample_run, gate_job) is True
    assert (
        _context_matches_job("ci / gate (pull_request)", sample_run, gate_job) is True
    )
    assert _context_matches_job("ci / gate", empty_wf_run, gate_job) is False
    assert (
        _protection_required_contexts(repo, required_context="gate", base_branch="")
        == ()
    )
    # Empty required_context judges all deciding runs directly.
    assert _check_verdict(repo, pr.head_sha, required_context="").state == "green"
    # Multiple failing required runs collapse cleanly into first failure.
    pr_two_fail = _open_pr(fake, repo, "feat/two-req-fail", outcome="failure")
    fake.add_workflow_run(
        "acme",
        "demo",
        pr_two_fail.head_sha,
        workflow="extra.yml",
        event="pull_request",
        status="completed",
        conclusion="failure",
        jobs=(Job(id=601, name="extra", status="completed", conclusion="failure"),),
    )
    two_red = _check_verdict(
        repo,
        pr_two_fail.head_sha,
        required_context="gate",
        required_contexts=("gate", "extra"),
    )
    assert two_red.state == "red"
    assert two_red.failed_run is None
