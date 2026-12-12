"""A cancelled run names its successor; the watchers judge and follow accordingly."""

from __future__ import annotations

from collections.abc import Callable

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
        Job(1, "check (macos-latest, 3.14, 3of3)", "running", ""),
        Job(2, "docs", "completed", "failure"),
    )
    monkeypatch.setattr(repo.checks, "jobs", lambda _rid: mixed_jobs)
    mixed = verdict_flow(
        repo,
        needs=("check", "docs"),
        job="gate",
        settle_interval=1.0,
        settle_timeout=10.0,
        clock=lambda: 0.0,
        sleep=_sleep,
    )
    assert mixed == ["check (macos-latest, 3.14, 3of3): running", "docs: failure"]
    assert sleeps == []
