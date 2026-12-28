"""A cancelled run names its successor; the watchers judge and follow accordingly."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from livery.forge import ForgeError, Repository, Run
from livery.forge.testing import FakeForge
from livery.workshop import _runs
from livery.workshop._ci_tasks import verdict_flow

OWNER, NAME = "acme", "thing"
A, B = "a" * 40, "b" * 40


@pytest.fixture
def rig() -> tuple[FakeForge, Repository]:
    fake = FakeForge()
    repo = fake.create_repo(OWNER, NAME, private=False)
    return fake, repo


def _run(repo: Repository, run_id: int) -> Run:
    return next(run for run in repo.checks.runs() if run.id == run_id)


def _refusal(action: Callable[[], object]) -> str:
    with pytest.raises(BaseException) as caught:
        action()
    return str(caught.value)


# --- the cases with nobody to name come first ---------------------------------


def test_a_cancelled_run_with_no_successor_says_so(
    rig: tuple[FakeForge, Repository],
) -> None:
    fake, repo = rig
    fake.push(OWNER, NAME, "feat/x", sha=A)
    (run,) = repo.checks.runs()
    repo.checks.cancel_run(run.id)
    cancelled = _run(repo, run.id)
    assert _runs.successor(repo, cancelled) is None
    assert _runs.successor(repo, cancelled, branch="feat/x") is None
    assert "no newer run" in _runs.supersession_note(repo, cancelled)
    assert (
        _runs.supersession_note(
            repo,
            _run(repo, run.id).__class__(
                **{**cancelled.__dict__, "conclusion": "success"}
            ),
        )
        == ""
    )


def test_a_forge_that_cannot_answer_names_no_successor(
    rig: tuple[FakeForge, Repository], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, repo = rig
    fake.push(OWNER, NAME, "feat/x", sha=A)
    (run,) = repo.checks.runs()
    repo.checks.cancel_run(run.id)

    def _down(**kwargs: object) -> tuple[Run, ...]:
        raise ForgeError("down", status=503)

    monkeypatch.setattr(repo.checks, "runs", _down)
    assert _runs.successor(repo, _run_from(repo, run.id, fake)) is None


def _run_from(repo: Repository, run_id: int, fake: FakeForge) -> Run:
    # The fake's run listing is patched away in the test above; rebuild the run.
    state = fake._repos[(OWNER, NAME)].runs[
        run_id
    ]  # the fake's own state is the surface
    return Run(
        id=state.id,
        workflow=state.workflow,
        head_sha=state.head_sha,
        event=state.event,
        status=state.status,
        conclusion=state.conclusion,
        url="",
    )


# --- the twin and the moved head ------------------------------------------------


def test_a_twin_for_the_same_head_is_the_successor(
    rig: tuple[FakeForge, Repository],
) -> None:
    fake, repo = rig
    fake.push(OWNER, NAME, "feat/x", sha=A)
    fake.push(OWNER, NAME, "feat/x", sha=A)
    older, newer = sorted(repo.checks.runs(), key=lambda run: run.id)
    repo.checks.cancel_run(older.id)
    fake.settle(OWNER, NAME, A)
    found = _runs.successor(repo, _run(repo, older.id))
    assert found is not None and found.same_head and found.run.id == newer.id
    note = _runs.supersession_note(repo, _run(repo, older.id))
    assert (
        note == f"cancelled, superseded by run {newer.id} for the same head (success)"
    )


def test_a_moved_head_is_found_through_the_watched_branch(
    rig: tuple[FakeForge, Repository],
) -> None:
    fake, repo = rig
    fake.push(OWNER, NAME, "feat/x", sha=A)
    repo.pr.open("feat/x", "main", "a change")
    (old,) = repo.checks.runs(head_sha=A)
    repo.checks.cancel_run(old.id)
    fake.push(OWNER, NAME, "feat/x", sha=B)
    fake.settle(OWNER, NAME, B)
    # Without the branch the old head finds nothing: the forge files the
    # pull request under its current head only.
    assert _runs.successor(repo, _run(repo, old.id)) is None
    found = _runs.successor(repo, _run(repo, old.id), branch="feat/x")
    assert found is not None and not found.same_head and found.run.head_sha == B
    assert "for the moved head bbbbbbbbbbbb" in _runs.supersession_note(
        repo, _run(repo, old.id), branch="feat/x"
    )


def test_the_verdict_names_the_run_that_superseded_a_cancelled_job(
    rig: tuple[FakeForge, Repository], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, repo = rig
    fake.push(OWNER, NAME, "feat/x", sha=A)
    fake.push(OWNER, NAME, "feat/x", sha=A)
    older, newer = sorted(repo.checks.runs(), key=lambda run: run.id)
    repo.checks.cancel_run(older.id)
    fake.settle(OWNER, NAME, A)
    for name in ("GITHUB_EVENT_PATH", "GITEA_ACTIONS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", str(older.id))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_REF", "refs/pull/1/merge")
    monkeypatch.setenv("GITHUB_SHA", A)
    red = verdict_flow(repo, needs=("gate",), job="verdict")
    assert red == [f"gate: cancelled, superseded by run {newer.id} for the same head"]


def test_verdict_waits_out_stale_running_jobs_and_fails_on_timeout_or_terminal_red(
    rig: tuple[FakeForge, Repository],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.forge import Job

    fake, repo = rig
    fake.push(OWNER, NAME, "feat/stale-jobs", sha=A)
    fake.settle(OWNER, NAME, A)
    (run,) = repo.checks.runs(head_sha=A)
    for name in ("GITHUB_EVENT_PATH", "GITEA_ACTIONS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", str(run.id))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_REF", "refs/pull/1/merge")
    monkeypatch.setenv("GITHUB_SHA", A)

    # 1. Transient stale "running" job reads settle to green without failing.
    now = [0.0]
    sleeps: list[float] = []

    def _sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    fake.faults.stale_job_reads = 2
    red = verdict_flow(
        repo,
        needs=("gate",),
        job="verdict",
        settle_interval=1.0,
        settle_timeout=10.0,
        clock=lambda: now[0],
        sleep=_sleep,
    )
    assert red == []
    assert len(sleeps) == 2
    assert (
        "waiting for forge to settle completed job status: gate"
        in capsys.readouterr().out
    )

    # 2. A job that stays running past settle_timeout still fails red (no false green).
    now[0] = 0.0
    sleeps.clear()
    fake.faults.stale_job_reads = 10
    timed_out = verdict_flow(
        repo,
        needs=("gate",),
        job="verdict",
        settle_interval=1.0,
        settle_timeout=2.0,
        clock=lambda: now[0],
        sleep=_sleep,
    )
    assert timed_out == ["gate: running"]
    assert len(sleeps) == 2

    # 3. Terminal failure alongside an unsettled job returns red with 0 sleeps.
    sleeps.clear()
    mixed_jobs = (
        Job(1, "test (macos-latest, 3.14, 3of3)", "running", ""),
        Job(2, "docs", "completed", "failure"),
    )
    monkeypatch.setattr(repo.checks, "jobs", lambda _rid: mixed_jobs)
    mixed = verdict_flow(
        repo,
        needs=("test", "docs"),
        job="gate",
        settle_interval=1.0,
        settle_timeout=10.0,
        clock=lambda: 0.0,
        sleep=_sleep,
    )
    assert mixed == ["test (macos-latest, 3.14, 3of3): running", "docs: failure"]
    assert sleeps == []


def test_verdict_waits_out_rate_limited_runs_and_jobs_and_handles_unreachable(
    rig: tuple[FakeForge, Repository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``verdict_flow`` waits out HTTP 429 on both ``runs`` and ``jobs`` reads."""
    from livery.forge import RateLimited

    fake, repo = rig
    fake.push(OWNER, NAME, "feat/429", sha=A)
    fake.settle(OWNER, NAME, A)
    (run,) = repo.checks.runs(head_sha=A)
    for name in ("GITHUB_EVENT_PATH", "GITEA_ACTIONS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", str(run.id))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_REF", "refs/pull/1/merge")
    monkeypatch.setenv("GITHUB_SHA", A)

    real_runs = repo.checks.runs
    real_jobs = repo.checks.jobs
    run_calls = 0
    job_calls = 0
    sleeps: list[float] = []

    def _flaky_runs(**kw: object) -> tuple[Run, ...]:
        nonlocal run_calls
        run_calls += 1
        if run_calls == 1:
            raise RateLimited("slow down", reset_at=0.0)
        return real_runs(**kw)  # type: ignore[arg-type]

    def _flaky_jobs(run_id: int) -> tuple[object, ...]:
        nonlocal job_calls
        job_calls += 1
        if job_calls == 1:
            raise RateLimited("slow down", reset_at=0.0)
        return real_jobs(run_id)

    monkeypatch.setattr(repo.checks, "runs", _flaky_runs)
    monkeypatch.setattr(repo.checks, "jobs", _flaky_jobs)
    red = verdict_flow(
        repo,
        needs=("gate",),
        job="verdict",
        settle_interval=0.5,
        settle_timeout=5.0,
        clock=lambda: 0.0,
        sleep=sleeps.append,
    )
    assert red == []
    assert run_calls == 2
    assert job_calls == 2
    assert len(sleeps) == 2

    # Persistent ForgeError exhausts transient budget cleanly as ForgeUnreachable.
    def _always_down(**_kw: object) -> tuple[Run, ...]:
        raise ForgeError("down", status=503)

    monkeypatch.setattr(repo.checks, "runs", _always_down)
    unreach = verdict_flow(
        repo,
        needs=("gate",),
        job="verdict",
        settle_interval=0.01,
        settle_timeout=1.0,
        clock=lambda: 0.0,
        sleep=lambda _s: None,
    )
    assert len(unreach) == 1
    assert "ci.verdict" in unreach[0]


def test_gitlab_unnamed_push_runs_normalize_to_ci_yml_and_skip_child(
    rig: tuple[FakeForge, Repository],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Unnamed GitLab push/MR runs map to ``ci.yml`` and ignore ``parent_pipeline``."""
    from livery.forge import Job
    from livery.workshop import _ci_tasks

    fake, repo = rig
    child = Run(
        id=30,
        workflow="",
        head_sha=A,
        event="parent_pipeline",
        status="completed",
        conclusion="failure",
        url="https://gitlab.example/30",
    )
    newer_green = Run(
        id=20,
        workflow="ci.yml",
        head_sha=A,
        event="workflow_dispatch",
        status="completed",
        conclusion="success",
        url="https://gitlab.example/20",
    )
    older_unnamed_red = Run(
        id=10,
        workflow="",
        head_sha=A,
        event="push",
        status="completed",
        conclusion="failure",
        url="https://gitlab.example/10",
    )
    other_unnamed = Run(
        id=5,
        workflow="",
        head_sha=A,
        event="schedule",
        status="completed",
        conclusion="success",
        url="https://gitlab.example/5",
    )
    assert _ci_tasks._effective_run_workflow(older_unnamed_red, "ci.yml") == "ci.yml"
    assert _ci_tasks._effective_run_workflow(other_unnamed, "ci.yml") == ""
    assert _ci_tasks._latest_runs_by_workflow(
        (child, newer_green, older_unnamed_red, other_unnamed), "ci.yml"
    ) == (newer_green, other_unnamed)
    assert _ci_tasks._latest_runs_by_workflow((child,), "ci.yml") == (child,)
    newer_skipped = Run(
        id=25,
        workflow="ci.yml",
        head_sha=A,
        event="push",
        status="completed",
        conclusion="skipped",
        url="https://gitlab.example/25",
    )
    assert _ci_tasks._latest_runs_by_workflow(
        (newer_skipped, older_unnamed_red), "ci.yml"
    ) == (older_unnamed_red,)
    assert _ci_tasks._latest_runs_by_workflow((newer_skipped,), "ci.yml") == (
        newer_skipped,
    )

    monkeypatch.setattr(_ci_tasks, "_head_sha", lambda _r, _root: A)
    monkeypatch.setattr("livery.git.current_branch", lambda _r: "main")
    monkeypatch.setattr("livery.git.is_ancestor", lambda *_a: True)

    # Status reports green when newer ci.yml supersedes older unnamed push failure.
    monkeypatch.setattr(
        repo.checks,
        "runs",
        lambda **_kw: (child, newer_green, older_unnamed_red),
    )
    monkeypatch.setattr(repo.checks, "jobs", lambda _rid: ())
    assert _ci_tasks.runs_status_flow(repo, tmp_path) == 0

    # Rerun finds older unnamed push failure when it is newest for ci.yml.
    rerun_ids: list[int] = []
    monkeypatch.setattr(repo.checks, "runs", lambda **_kw: (child, older_unnamed_red))
    monkeypatch.setattr(
        repo.checks,
        "jobs",
        lambda _rid: (Job(1, "test", "completed", "failure"),),
    )
    monkeypatch.setattr(
        repo.checks, "rerun", lambda rid, failed_only=True: rerun_ids.append(rid)
    )
    monkeypatch.setattr(_ci_tasks, "_confirm_rerun", lambda _r, run, **_kw: run)
    _ci_tasks.rerun_flow(repo, tmp_path, settle_interval=0.0)
    assert rerun_ids == [10]
    assert "ci.yml" in capsys.readouterr().out

    # PR rerun skips parent_pipeline and normalizes unnamed merge_request_event.
    rerun_ids.clear()
    fake.push(OWNER, NAME, "main", sha=B)
    fake.push(OWNER, NAME, "feat/gl", sha=A)
    pr_obj = repo.pr.open("feat/gl", "main", "mr")
    mr_red = Run(
        id=40,
        workflow="",
        head_sha=pr_obj.head_sha,
        event="merge_request_event",
        status="completed",
        conclusion="failure",
        url="https://gitlab.example/40",
    )
    child_pr = Run(
        id=41,
        workflow="",
        head_sha=pr_obj.head_sha,
        event="parent_pipeline",
        status="completed",
        conclusion="failure",
        url="https://gitlab.example/41",
    )
    monkeypatch.setattr(repo.checks, "runs", lambda **_kw: (child_pr, mr_red))
    _ci_tasks.rerun_flow(repo, tmp_path, pr=pr_obj, settle_interval=0.0)
    assert rerun_ids == [40]
