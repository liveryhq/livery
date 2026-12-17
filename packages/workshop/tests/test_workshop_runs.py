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


def test_verdict_allows_pull_request_runners_skipped_legs_on_static_matrix(
    rig: tuple[FakeForge, Repository],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from livery.forge import Job

    fake, repo = rig
    fake.push(OWNER, NAME, "feat/gitea-static-matrix", sha=A)
    fake.settle(OWNER, NAME, A)
    (run,) = repo.checks.runs(head_sha=A)

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\ndescription = "demo"\n'
        'authors = [{ name = "A", email = "a@example.com" }]\n'
        'copyright-year = "2026"\n'
        "extensions = []\n\n"
        '[forge]\nkind = "gitea"\nowner = "demo"\nurl = "https://gitea.example"\n\n'
        '[ci]\nrunners = ["linux", "macos", "windows"]\n'
        'pull-request-runners = ["linux"]\n'
        'required-context = "gate"\n',
        encoding="utf-8",
    )

    for name in ("GITHUB_EVENT_PATH", "GITEA_ACTIONS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", str(run.id))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_REF", "refs/pull/1/merge")
    monkeypatch.setenv("GITHUB_SHA", A)

    # 1. Static-matrix PR: linux succeeds, macos/windows skipped -> green.
    pr_jobs = (
        Job(1, "check (linux, true, 3.14, ubuntu-latest)", "completed", "success"),
        Job(2, "check (macos, false, 3.14, macos-latest)", "completed", "skipped"),
        Job(3, "check (windows, false, 3.14, windows-latest)", "completed", "skipped"),
        Job(4, "docs", "completed", "success"),
        Job(5, "gate", "running", ""),
    )
    monkeypatch.setattr(repo.checks, "jobs", lambda _rid: pr_jobs)
    assert verdict_flow(repo, needs=("check", "docs"), job="gate", root=ws) == []

    # 2. Included PR runner (linux) skipped -> still red.
    linux_skipped = (
        Job(1, "check (linux, true, 3.14, ubuntu-latest)", "completed", "skipped"),
        Job(2, "check (macos, false, 3.14, macos-latest)", "completed", "skipped"),
        Job(4, "docs", "completed", "success"),
    )
    monkeypatch.setattr(repo.checks, "jobs", lambda _rid: linux_skipped)
    assert verdict_flow(repo, needs=("check", "docs"), job="gate", root=ws) == [
        "check (linux, true, 3.14, ubuntu-latest): skipped"
    ]

    # 3. Only excluded runners present (no PR runner ran) -> still red.
    only_excluded = (
        Job(2, "check (macos, false, 3.14, macos-latest)", "completed", "skipped"),
        Job(3, "check (windows, false, 3.14, windows-latest)", "completed", "skipped"),
        Job(4, "docs", "completed", "success"),
    )
    monkeypatch.setattr(repo.checks, "jobs", lambda _rid: only_excluded)
    assert verdict_flow(repo, needs=("check", "docs"), job="gate", root=ws) == [
        "check: no pull-request runner among the run's jobs"
    ]

    # 4. Excluded runner actually ran and failed -> still red.
    excluded_failed = (
        Job(1, "check (linux, true, 3.14, ubuntu-latest)", "completed", "success"),
        Job(2, "check (macos, false, 3.14, macos-latest)", "completed", "failure"),
        Job(4, "docs", "completed", "success"),
    )
    monkeypatch.setattr(repo.checks, "jobs", lambda _rid: excluded_failed)
    assert verdict_flow(repo, needs=("check", "docs"), job="gate", root=ws) == [
        "check (macos, false, 3.14, macos-latest): failure"
    ]

    # 5. PR carrying ci:every-runner label: macos/windows skipped -> red.
    event_file = tmp_path / "event.json"
    event_file.write_text(
        json.dumps({"pull_request": {"labels": [{"name": "ci:every-runner"}]}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_file))
    monkeypatch.setattr(repo.checks, "jobs", lambda _rid: pr_jobs)
    assert verdict_flow(repo, needs=("check", "docs"), job="gate", root=ws) == [
        "check (macos, false, 3.14, macos-latest): skipped",
        "check (windows, false, 3.14, windows-latest): skipped",
    ]
    monkeypatch.delenv("GITHUB_EVENT_PATH")

    # 6. Push to main (not pull_request): macos/windows skipped -> red.
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    assert verdict_flow(repo, needs=("check", "docs"), job="gate", root=ws) == [
        "check (macos, false, 3.14, macos-latest): skipped",
        "check (windows, false, 3.14, windows-latest): skipped",
    ]

    # 7. Without pull-request-runners narrowing (all runners in PR), skipped -> red.
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_REF", "refs/pull/1/merge")
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\ndescription = "demo"\n'
        'authors = [{ name = "A", email = "a@example.com" }]\n'
        'copyright-year = "2026"\n'
        "extensions = []\n\n"
        '[forge]\nkind = "gitea"\nowner = "demo"\nurl = "https://gitea.example"\n\n'
        '[ci]\nrunners = ["linux", "macos"]\n'
        'pull-request-runners = ["linux", "macos"]\n'
        'required-context = "gate"\n',
        encoding="utf-8",
    )
    assert verdict_flow(repo, needs=("check", "docs"), job="gate", root=ws) == [
        "check (macos, false, 3.14, macos-latest): skipped",
        "check (windows, false, 3.14, windows-latest): skipped",
    ]
