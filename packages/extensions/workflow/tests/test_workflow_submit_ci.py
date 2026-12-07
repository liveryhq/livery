"""submit, status, ci, and abort on the fake, with a real git repository."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from extensions_workflow_submit_rig import (  # noqa: F401
    _FAILURES,
    NAME,
    OWNER,
    _git,
    _pr,
    _repo,
    _seed,
    _stays,
    _submit,
    pushes_fixture,
    rig_fixture,
)
from livery import git
from livery.extensions.workflow._submit import (
    abandon_flow,
)
from livery.extensions.workflow._verdict import (
    classify,
    follow_pull_request,
    status_flow,
)
from livery.forge import (
    ForgeError,
    Repository,
    Run,
    StateFilter,
)
from livery.forge.testing import FakeForge
from livery.workshop._ci_tasks import rerun_flow
from livery.workshop._doctor import forge_findings
from livery.workshop._verdict import (
    EXIT_BEHIND,
    EXIT_CI_FAILED,
    EXIT_CONFLICTS,
    EXIT_DISARMED,
    EXIT_STALLED,
)
from workshop_seeds import (  # noqa: F401
    ForgePushes,
    Seeds,
    _seed_home,
    seed_copier,
    wire_pushes,
)


def test_a_pull_request_the_forge_never_runs_classifies_as_conflicts_at_once(
    rig: tuple[FakeForge, Path],
) -> None:
    from livery.extensions.workflow._verdict import classify
    from livery.workshop._verdict import EXIT_CONFLICTS

    fake, root = rig
    repo = _repo(fake)
    branch = git.current_branch(root)
    # A skipped run is no verdict, so the combined status reads none:
    # the shape of a pull request the forge never runs. Without a
    # conflict that is in flight, as before.
    _git(root, "push", "-u", "origin", branch)
    fake.push(OWNER, NAME, branch, outcome="skipped", sha=git.head_sha(root))
    fake.settle(OWNER, NAME, git.head_sha(root))
    repo.pr.open(branch, "main", "feat: the first change")
    verdict = classify(repo, branch, root)
    assert verdict.state == "in-flight" and "CI none" in verdict.detail
    # Main moves on the same file the branch changed: the forge cannot
    # build the merge ref and never starts a run, and the probe decides
    # within one read instead of a timeout.
    _git(root, "switch", "main")
    (root / "work.txt").write_text("main moved\n")
    _git(root, "add", "work.txt")
    _git(root, "commit", "-m", "feat: main moves")
    _git(root, "push", "origin", "main")
    _git(root, "switch", branch)
    (root / "work.txt").write_text("branch moved\n")
    _git(root, "commit", "-am", "feat: the branch moves")
    _git(root, "push", "origin", branch)
    fake.push(OWNER, NAME, branch, outcome="skipped", sha=git.head_sha(root))
    fake.settle(OWNER, NAME, git.head_sha(root))
    verdict = classify(repo, branch, root)
    assert verdict.state == "conflicts" and verdict.exit_code == EXIT_CONFLICTS
    assert "the forge runs nothing for it" in verdict.detail


def test_a_lock_that_is_not_current_refuses_before_the_gate_and_the_push(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The check CI's setup makes, made here first: the refusal names
    # the lock and the sync that writes it, and neither the gate's
    # minutes nor the push are spent on a branch CI would refuse.
    fake, root = rig
    gates: list[bool] = []
    monkeypatch.setattr(
        "livery.extensions.workflow._submit._gate",
        lambda fix=False, *, root, base="main": gates.append(True),
    )
    monkeypatch.setattr(
        "livery.workshop._sync.stale_locks",
        lambda root: ["uv.lock is not current (the lockfile needs to be updated)"],
    )
    with pytest.raises(_FAILURES) as caught:
        _submit(fake, root, armed=False, follow_to_verdict=False, local_check=True)
    assert "uv.lock is not current" in str(caught.value)
    assert "sync` writes it" in str(caught.value)
    assert gates == []
    heads = subprocess.run(
        ["git", "ls-remote", "--heads", "origin", git.current_branch(root)],
        cwd=root,
        capture_output=True,
        check=True,
        text=True,
    )
    assert heads.stdout == ""


def test_an_ambiguous_title_default_refuses_on_first_open(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two commits ahead: no commit subject may name the new PR. The
    # refusal lists the subjects; --title opens; and once the PR
    # exists, a defaulted re-submit is fine because the default is
    # inert there.
    fake, root = rig
    (root / "work.txt").write_text("second\n")
    _git(root, "commit", "-am", "feat: the second commit")
    # The refusal comes before the gate: a flag a person could have
    # passed never costs minutes of gate first.
    gates: list[bool] = []
    monkeypatch.setattr(
        "livery.extensions.workflow._submit._gate",
        lambda fix=False, *, root, base="main": gates.append(True),
    )
    with pytest.raises(_FAILURES) as caught:
        _submit(fake, root, armed=False, follow_to_verdict=False, local_check=True)
    assert "2 commits ahead" in str(caught.value)
    assert "the first change" in str(caught.value)
    assert gates == []
    # The refusal happens before the push: a branch left on the remote
    # would make the next submit of a rebuilt branch non-fast-forward.
    heads = subprocess.run(
        ["git", "ls-remote", "--heads", "origin", git.current_branch(root)],
        cwd=root,
        capture_output=True,
        check=True,
        text=True,
    )
    assert heads.stdout == ""
    number = _submit(
        fake,
        root,
        armed=False,
        follow_to_verdict=False,
        title="feat: the whole intent",
    )
    (root / "work.txt").write_text("third\n")
    _git(root, "commit", "-am", "feat: a fixup")
    assert (
        _submit(fake, root, armed=False, follow_to_verdict=False) == number
    )  # defaulted re-submit: reused, title kept
    pr = _repo(fake).pr.get(number)
    assert pr is not None and pr.title == "feat: the whole intent"


def test_a_given_title_updates_the_reused_pr(rig: tuple[FakeForge, Path]) -> None:
    fake, root = rig
    _submit(fake, root, armed=False, follow_to_verdict=False)
    _submit(
        fake,
        root,
        armed=False,
        follow_to_verdict=False,
        title="feat: the better title",
    )
    pr = _repo(fake).pr.get(1)
    assert pr is not None and pr.title == "feat: the better title"


def test_a_given_body_updates_the_reused_pr_and_a_defaulted_one_keeps_it(
    rig: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    # The keep first: a submit without --body leaves the body the
    # pull request was opened with, even though HEAD's body defaults
    # the plan's. Then the update, said once, and silent when the
    # given body already stands.
    fake, root = rig
    _submit(fake, root, armed=False, follow_to_verdict=False, body="the first body")
    _submit(fake, root, armed=False, follow_to_verdict=False)
    pr = _repo(fake).pr.get(1)
    assert pr is not None and pr.body == "the first body"
    assert "body updated" not in capsys.readouterr().out
    _submit(fake, root, armed=False, follow_to_verdict=False, body="the corrected body")
    pr = _repo(fake).pr.get(1)
    assert pr is not None and pr.body == "the corrected body"
    assert "body updated" in capsys.readouterr().out
    _submit(fake, root, armed=False, follow_to_verdict=False, body="the corrected body")
    assert "body updated" not in capsys.readouterr().out


def test_submit_fix_amends_rewrites_into_an_unpushed_head(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, root = rig
    # The gate's fixers rewrite a file; the fold must land it in HEAD
    # without changing the subject, or the pushed commit lies.
    monkeypatch.setattr(
        "livery.extensions.workflow._submit._gate",
        lambda fix, **_: (root / "work.txt").write_text("healed\n"),
    )
    _submit(
        fake, root, local_check=True, fix=True, armed=False, follow_to_verdict=False
    )
    assert git.is_clean(root)
    assert git.subjects_ahead(root, "main") == ["feat: the first change"]
    show = _git(root, "show", "HEAD:work.txt")
    assert show == "healed\n"


def test_submit_fix_commits_rewrites_on_a_pushed_head(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, root = rig
    _submit(fake, root, armed=False, follow_to_verdict=False)  # pushed, PR open
    monkeypatch.setattr(
        "livery.extensions.workflow._submit._gate",
        lambda fix, **_: (root / "work.txt").write_text("healed\n"),
    )
    _submit(
        fake, root, local_check=True, fix=True, armed=False, follow_to_verdict=False
    )
    # A pushed commit is never amended: the fixes ride a follow-up
    # commit the squash merge collapses away.
    assert git.subjects_ahead(root, "main") == [
        "chore: apply gate fixes",
        "feat: the first change",
    ]


def test_abandon_refuses_a_dirty_tree(rig: tuple[FakeForge, Path]) -> None:
    # The refusal first: abandoning deletes the branch, so uncommitted
    # work must stop it before anything moves.
    fake, root = rig
    _submit(fake, root, armed=False, follow_to_verdict=False)
    (root / "work.txt").write_text("uncommitted\n")
    with pytest.raises(_FAILURES) as caught:
        abandon_flow(_repo(fake), root, "feat/1-first", "main")
    assert "uncommitted" in str(caught.value)
    pr = _repo(fake).pr.get(1)
    assert pr is not None and pr.state == "open"


def test_abandon_is_idempotent(rig: tuple[FakeForge, Path]) -> None:
    fake, root = rig
    _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    abandon_flow(repo, root, "feat/1-first", "main")
    pr = repo.pr.get(1)
    assert pr is not None and pr.state == "closed" and not pr.merged
    assert not repo.branch_exists("feat/1-first")
    assert git.current_branch(root) == "main"
    assert not git.local_branch_exists(root, "feat/1-first")
    abandon_flow(repo, root, "feat/1-first", "main")  # second run: nothing left


def test_status_and_rerun_and_doctor(
    rig: tuple[FakeForge, Path], pushes: ForgePushes
) -> None:
    fake, root = rig
    assert status_flow(_repo(fake), root) == 0  # no PR yet
    pushes.outcome = "failure"
    _submit(fake, root, armed=False, follow_to_verdict=False)
    assert status_flow(_repo(fake), root) == EXIT_CI_FAILED
    rerun_flow(_repo(fake), root)  # the failed run re-queues
    # The fake's shas are its own; classify by branch still answers.
    assert forge_findings(fake, None) and fake.whoami()


def test_rerun_runs_the_whole_run_when_only_the_verdict_job_failed(
    rig: tuple[FakeForge, Path],
    capsys: pytest.CaptureFixture[str],
    pushes: ForgePushes,
) -> None:
    # The recovery first: the verdict job judges the legs' rows, which
    # the first attempt's collect dropped, so re-run alone it can only
    # fail; the fake's one job is named gate, the verdict job.
    fake, root = rig
    pushes.outcome = "failure"
    _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    asked: list[bool] = []
    real = repo.checks.rerun

    def record(run: int, *, failed_only: bool = True) -> None:
        asked.append(failed_only)
        real(run, failed_only=failed_only)

    monkeypatch_target = repo.checks
    monkeypatch_target.rerun = record
    rerun_flow(repo, root)
    assert asked == [False]
    assert "only the verdict job failed" in capsys.readouterr().out


def test_rerun_keeps_failed_only_when_a_leg_failed(
    rig: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    pushes: ForgePushes,
) -> None:
    from livery.forge import Job

    fake, root = rig
    pushes.outcome = "failure"
    _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    asked: list[bool] = []
    real = repo.checks.rerun

    def record(run: int, *, failed_only: bool = True) -> None:
        asked.append(failed_only)
        real(run, failed_only=failed_only)

    def two_jobs(run: int) -> tuple[Job, ...]:
        (only,) = fake.repository(OWNER, NAME).checks.jobs(run)
        leg = Job(
            id=only.id + 1,
            name="check (ubuntu-latest, 3.14)",
            status="completed",
            conclusion="failure",
            started_at="",
            completed_at="",
            steps=(),
        )
        return (leg, only)

    monkeypatch.setattr(repo.checks, "rerun", record)
    monkeypatch.setattr(repo.checks, "jobs", two_jobs)
    rerun_flow(repo, root)
    assert asked == [True]


def _sharded_contract(root: Path, shards: str) -> None:
    (root / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n\n[ci]\n"
        'runners = ["ubuntu-latest", "windows-latest"]\n'
        'python-versions = ["3.14"]\n'
        f"{shards}\n"
    )


def _red_leg(
    fake: FakeForge,
    monkeypatch: pytest.MonkeyPatch,
    *,
    name: str = "check (windows-latest, 3.14, 1of2)",
) -> tuple[Repository, list[bool]]:
    """A repository with a failed check leg beside its gate job; each rerun asked."""
    from livery.forge import Job

    repo = _repo(fake)
    asked: list[bool] = []
    real = repo.checks.rerun

    def record(run: int, *, failed_only: bool = True) -> None:
        asked.append(failed_only)
        real(run, failed_only=failed_only)

    def two_jobs(run: int) -> tuple[Job, ...]:
        (only,) = fake.repository(OWNER, NAME).checks.jobs(run)
        leg = Job(
            id=only.id + 1,
            name=name,
            status="completed",
            conclusion="failure",
            started_at="",
            completed_at="",
            steps=(),
        )
        return (leg, only)

    monkeypatch.setattr(repo.checks, "rerun", record)
    monkeypatch.setattr(repo.checks, "jobs", two_jobs)
    return repo, asked


def test_rerun_keeps_failed_only_when_a_check_shard_fails(
    rig: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pushes: ForgePushes,
) -> None:
    # A failed shard reruns on its own while passing shards keep their
    # refs; the rerun shard aligns its scope with passing siblings.
    fake, root = rig
    pushes.outcome = "failure"
    _submit(fake, root, armed=False, follow_to_verdict=False)
    repo, asked = _red_leg(fake, monkeypatch)
    _sharded_contract(
        root,
        'shards = { "windows-latest" = 2 }\n'
        'pull-request-runners = ["ubuntu-latest", "windows-latest"]\n'
        'pull-request-shards = { "windows-latest" = 3, "ubuntu-latest" = 2 }',
    )
    rerun_flow(repo, root)
    assert asked == [True]
    out = capsys.readouterr().out
    assert "re-running ci.yml" in out
    assert "rerun every job" not in out


def test_rerun_keeps_failed_only_when_only_an_unsharded_leg_failed(
    rig: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pushes: ForgePushes,
) -> None:
    # With windows-latest sharded and macos-latest unsharded, a failure on
    # macos-latest (plus gate) leaves the passing Windows shards untouched:
    # rerun only the failed jobs.
    from livery.forge import Job

    fake, root = rig
    pushes.outcome = "failure"
    _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    asked: list[bool] = []
    real = repo.checks.rerun

    def record(run: int, *, failed_only: bool = True) -> None:
        asked.append(failed_only)
        real(run, failed_only=failed_only)

    def unsharded_red(run: int) -> tuple[Job, ...]:
        (only,) = fake.repository(OWNER, NAME).checks.jobs(run)
        leg = Job(
            id=only.id + 1,
            name="check (macos-latest, 3.14)",
            status="completed",
            conclusion="cancelled",
            started_at="",
            completed_at="",
            steps=(),
        )
        return (leg, only)

    monkeypatch.setattr(repo.checks, "rerun", record)
    monkeypatch.setattr(repo.checks, "jobs", unsharded_red)
    _sharded_contract(root, 'shards = { "windows-latest" = 4 }')
    rerun_flow(repo, root, settle_interval=0)
    assert asked == [True]
    assert "runs as shards" not in capsys.readouterr().out


def test_rerun_of_every_job_says_nothing_about_shards(
    rig: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pushes: ForgePushes,
) -> None:
    # --no-failed-only stays what it is: the whole run, for its own reason.
    fake, root = rig
    pushes.outcome = "failure"
    _submit(fake, root, armed=False, follow_to_verdict=False)
    repo, asked = _red_leg(fake, monkeypatch)
    _sharded_contract(root, 'shards = { "windows-latest" = 2 }')
    rerun_flow(repo, root, failed_only=False)
    assert asked == [False]
    assert "run as shards" not in capsys.readouterr().out


def test_rerun_keeps_failed_only_on_an_unsharded_contract(
    rig: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pushes: ForgePushes,
) -> None:
    fake, root = rig
    pushes.outcome = "failure"
    _submit(fake, root, armed=False, follow_to_verdict=False)
    repo, asked = _red_leg(fake, monkeypatch, name="check (windows-latest, 3.14)")
    _sharded_contract(root, 'shards = { "windows-latest" = 1 }')
    rerun_flow(repo, root)
    assert asked == [True]
    assert "runs as shards" not in capsys.readouterr().out


def test_rerun_leaves_a_release_wave_to_the_train_off_main(
    rig: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    # A red release wave on an ancestor commit is the train's to
    # re-dispatch; on a feature branch the rerun names that and moves
    # on. On main the wave is the branch's verdict and re-runs.
    fake, root = rig
    _git(root, "checkout", "main")
    main_sha = _git(root, "rev-parse", "HEAD").strip()
    fake.push(OWNER, NAME, "main", sha=main_sha)
    fake.settle(OWNER, NAME, main_sha)
    repo = _repo(fake)
    cast(Any, repo.checks).dispatch("release.yml", ref="main", outcome="failure")
    fake.settle(OWNER, NAME, main_sha)
    _git(root, "checkout", "-b", "feat/later")
    (root / "later.txt").write_text("later\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "feat: later")
    rerun_flow(repo, root)
    out = capsys.readouterr().out
    assert "release.yml" in out and "is a release wave, left to the train" in out
    (wave,) = [run for run in repo.checks.runs() if run.workflow == "release.yml"]
    assert wave.status == "completed"
    _git(root, "checkout", "main")
    rerun_flow(repo, root)
    (wave,) = [run for run in repo.checks.runs() if run.workflow == "release.yml"]
    assert wave.status != "completed"


def test_rerun_off_main_leaves_mains_red_runs_to_main(
    rig: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    # A red nightly on a commit main already has is main's verdict: a
    # branch's rerun names it and re-runs only the branch's own red
    # run. From main, the nightly re-runs.
    fake, root = rig
    _git(root, "checkout", "main")
    main_sha = _git(root, "rev-parse", "HEAD").strip()
    fake.push(OWNER, NAME, "main", sha=main_sha)
    fake.settle(OWNER, NAME, main_sha)
    repo = _repo(fake)
    cast(Any, repo.checks).dispatch("nightly.yml", ref="main", outcome="failure")
    fake.settle(OWNER, NAME, main_sha)
    _git(root, "checkout", "-b", "feat/later")
    (root / "later.txt").write_text("later\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "feat: later")
    branch_sha = _git(root, "rev-parse", "HEAD").strip()
    fake.push(OWNER, NAME, "feat/later", sha=branch_sha, outcome="failure")
    fake.settle(OWNER, NAME, branch_sha)
    rerun_flow(repo, root)
    out = capsys.readouterr().out
    assert (
        f"nightly.yml (run {_run_of(repo, 'nightly.yml').id}) failed on"
        f" {main_sha[:10]}, which main already has: it is main's verdict, so"
        " re-run it from main"
    ) in out
    assert _run_of(repo, "nightly.yml").status == "completed"
    assert "re-running ci.yml" in out
    _git(root, "checkout", "main")
    rerun_flow(repo, root)
    assert _run_of(repo, "nightly.yml").status != "completed"


def _run_of(repo: Repository, workflow: str) -> Run:
    return next(run for run in repo.checks.runs() if run.workflow == workflow)


def test_rerun_reaches_a_failed_run_on_an_earlier_commit(
    rig: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    # The branch's verdict includes a workflow whose newest run sits
    # on an earlier commit (a merged release squash, a path-filtered
    # job); scoping to the head sha alone misses it, and that is how
    # a red governance run survived a rerun that reported success.
    fake, root = rig
    _git(root, "checkout", "main")
    old_sha = _git(root, "rev-parse", "HEAD").strip()
    fake.push(OWNER, NAME, "main", sha=old_sha)
    fake.settle(OWNER, NAME, old_sha)
    repo = _repo(fake)
    # The outcome knob is the fake's testing surface, beyond the
    # protocol's signature, so the call goes through the fake's type.
    cast(Any, repo.checks).dispatch("governance.yml", ref="main", outcome="failure")
    fake.settle(OWNER, NAME, old_sha)
    (root / "later.txt").write_text("later\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "chore: a later commit")
    new_sha = _git(root, "rev-parse", "HEAD").strip()
    fake.push(OWNER, NAME, "main", sha=new_sha)
    fake.settle(OWNER, NAME, new_sha)
    rerun_flow(repo, root)
    out = capsys.readouterr().out
    assert "re-running governance.yml" in out
    governance = [run for run in repo.checks.runs() if run.workflow == "governance.yml"]
    assert governance and governance[0].status != "completed"


def test_rerun_names_a_forge_that_ignored_the_request(
    rig: tuple[FakeForge, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    pushes: ForgePushes,
) -> None:
    # The read-back: a rerun the forge quietly ignores is reported as
    # such, never as re-running.
    fake, root = rig
    pushes.outcome = "failure"
    _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    monkeypatch.setattr(repo.checks, "rerun", lambda run, failed_only=True: None)
    rerun_flow(repo, root, settle_interval=0)
    out = capsys.readouterr().out
    assert "did not restart it" in out and "re-running" not in out


def test_rerun_polls_until_an_async_forge_flips_the_run_out_of_completed(
    rig: tuple[FakeForge, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    pushes: ForgePushes,
) -> None:

    fake, root = rig
    pushes.outcome = "failure"
    _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    real_runs = repo.checks.runs
    polls = 0
    slept: list[float] = []

    def delayed_runs(*, head_sha: str = "", limit: int = 50) -> list[Run]:
        nonlocal polls
        runs = list(real_runs(head_sha=head_sha, limit=limit))
        if not head_sha:
            return runs
        polls += 1
        if polls < 3:
            return [replace(r, status="completed", conclusion="failure") for r in runs]
        return runs

    monkeypatch.setattr(repo.checks, "runs", delayed_runs)
    monkeypatch.setattr("livery.workshop._ci_tasks.time.sleep", slept.append)
    rerun_flow(repo, root, settle_interval=0.25)
    out = capsys.readouterr().out
    assert "re-running ci.yml" in out and "did not restart it" not in out
    assert polls == 3
    assert slept == [0.25, 0.25]


def test_the_stalled_and_behind_verdicts_discriminate(
    rig: tuple[FakeForge, Path],
) -> None:
    # The fake's server never loses an evaluation, so the two verdicts
    # that need green+armed+unmerged run against a stub that answers
    # like a forge which has.
    fake, root = rig
    _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    real_pr = repo.pr

    class StubPRs:
        def find_by_head(self, branch: str, state: StateFilter = "open"):
            return real_pr.find_by_head(branch, state=state)

        def find_by_head_sha(self, sha: str):
            return real_pr.find_by_head_sha(sha)

        def is_armed(self, number: int) -> bool:
            return True

        def get(self, number: int):
            return real_pr.get(number)

    class StubRepo:
        pr = StubPRs()
        checks = repo.checks

        def protection(self, branch: str) -> None:
            return None

    stalled = classify(StubRepo(), "feat/1-first", root, grace_spent=True)  # type: ignore[arg-type]
    assert stalled.exit_code == EXIT_STALLED
    other = root.parent / "other"
    _git(
        root.parent,
        "clone",
        str(root.parent / "origin.git"),
        "other",
    )
    (other / "elsewhere.txt").write_text("independent\n")
    _git(other, "add", ".")
    _git(other, "commit", "-m", "feat: independent change")
    _git(other, "push", "origin", "main")
    behind = classify(StubRepo(), "feat/1-first", root, grace_spent=True)  # type: ignore[arg-type]
    assert behind.exit_code == EXIT_BEHIND


def test_a_disarmed_verdict_still_raises_for_the_watcher(
    rig: tuple[FakeForge, Path],
) -> None:
    # The classifier's code is unchanged: fm status (bare or --watch) still
    # answer 11 for a parked PR; only a deliberately unarmed submit
    # treats it as its own finish line.
    fake, root = rig
    _submit(fake, root, armed=False, follow_to_verdict=False)
    clock = _Clock()
    with pytest.raises(SystemExit) as caught:
        follow_pull_request(
            _repo(fake),
            "feat/1-first",
            root,
            interval=15,
            timeout=1800,
            clock=clock,
            sleep=clock.sleep,
        )
    assert caught.value.code == EXIT_DISARMED
    # The blocker holds for the two polls that confirm it.
    assert clock.slept == [15.0]
    verdict = classify(_repo(fake), "feat/1-first", root)
    assert "parked unarmed" in verdict.detail


def test_follow_returns_the_merged_verdict(rig: tuple[FakeForge, Path]) -> None:
    fake, root = rig
    number = _submit(fake, root, armed=True)
    verdict = follow_pull_request(
        _repo(fake), "feat/1-first", root, interval=0, timeout=1
    )
    assert verdict.state == "merged" and verdict.pr_number == number


class _Clock:
    """A clock that moves only when the follow waits, by what it waits.

    Each poll then takes the follow's interval and nothing else, so the
    deadline and the number of polls are the same on a loaded machine
    as on an idle one.

    Attributes:
        now: The seconds since the follow started.
        slept: Every wait, in order: one between each two polls.
        then: Called after each wait with the number of waits so far,
            for a test that changes the forge between polls.
    """

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []
        self.then: Callable[[int], None] = lambda _waits: None

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds
        self.then(len(self.slept))


def test_the_follow_polls_through_dropped_connections(
    rig: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    # A transport error mid-poll is a retry, not a verdict: the watch
    # prints each one once and reads the verdict on the next answer
    # (an unarmed, green pull request: parked, exit 11, after the two
    # polls that confirm a blocker). An answered poll ends the run of
    # failures, so a second run counts from 1 again: four more drops
    # stay inside the budget of five that the six in a row would spend.
    fake, root = rig
    _submit(fake, root, armed=False, follow_to_verdict=False)
    clock = _Clock()

    def drop_four_after_the_first_answer(waits: int) -> None:
        if waits == 3:
            fake.faults.drop_connections = 4

    clock.then = drop_four_after_the_first_answer
    fake.faults.drop_connections = 2
    with pytest.raises(SystemExit) as caught:
        follow_pull_request(
            _repo(fake),
            "feat/1-first",
            root,
            interval=15,
            timeout=1800,
            clock=clock,
            sleep=clock.sleep,
        )
    assert caught.value.code == EXIT_DISARMED
    # Two drops, the first answer, four drops, the confirming answer:
    # eight polls, a wait of the interval between each two.
    assert clock.slept == [15.0] * 7
    out = capsys.readouterr().out
    assert out.count("forge unreachable (1/5)") == 2
    assert out.count("forge unreachable (2/5)") == 2
    assert out.count("forge unreachable (4/5)") == 1
    assert "forge unreachable (5/5)" not in out
    assert "giving up" not in out and "parked unarmed" in out


def test_the_follow_waits_out_a_spent_budget_and_carries_on(
    rig: tuple[FakeForge, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A spent budget is not the pull request's verdict and not an
    # outage: the watch names the reset, waits for it, and reads the
    # verdict after, with no transient counted against it.
    import time

    fake, root = rig
    _submit(fake, root, armed=False, follow_to_verdict=False)
    slept: list[float] = []
    monkeypatch.setattr("livery.workshop._verdict.time.sleep", slept.append)
    fake.faults.rate_limited = 2
    fake.faults.rate_limit_reset = time.time() + 300
    with pytest.raises(SystemExit) as caught:
        follow_pull_request(_repo(fake), "feat/1-first", root, interval=0, timeout=1)
    assert caught.value.code == EXIT_DISARMED
    assert len([wait for wait in slept if wait > 290]) == 2
    out = capsys.readouterr().out
    assert "the forge's API rate limit is spent" in out
    assert "then watching again" in out
    assert "forge unreachable" not in out


def test_ci_status_wait_waits_out_a_spent_budget(
    rig: tuple[FakeForge, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.workshop._ci_tasks import runs_status_flow

    fake, root = rig
    repo = _repo(fake)
    sha = git.head_sha(root)
    fake.push(OWNER, NAME, git.current_branch(root), outcome="success", sha=sha)
    fake.settle(OWNER, NAME, sha)
    slept: list[float] = []
    monkeypatch.setattr("livery.workshop._verdict.time.sleep", slept.append)
    # Without --wait one read is made, and an unreadable forge is named
    # in one line with the retrying form: exit 15, never a traceback.
    from livery.workshop._verdict import EXIT_UNREACHABLE

    fake.faults.rate_limited = 1
    assert runs_status_flow(repo, root) == EXIT_UNREACHABLE
    assert "ci.status --wait" in capsys.readouterr().out
    fake.faults.rate_limited = 1
    fake.faults.rate_limit_reset = None
    assert runs_status_flow(repo, root, wait=True, interval=0, timeout=5) == 0
    assert 60.0 in slept
    assert "waiting 60s, then watching again" in capsys.readouterr().out


def test_a_watch_slows_its_polls_while_the_budget_is_low() -> None:
    from livery.forge import RateBudget
    from livery.workshop._verdict import paced

    now = 1000.0
    # Unknown, or ample: the interval as asked.
    assert paced(15, None, now=now) == 15
    assert paced(15, RateBudget(4000, 5000, now + 600), now=now) == 15
    # Low: the polls left (about ten requests each) spread over the
    # time until it renews.
    assert paced(15, RateBudget(50, 5000, now + 600), now=now) == 120
    # Never faster than asked, however late in the window.
    assert paced(15, RateBudget(50, 5000, now + 10), now=now) == 15


def test_the_follow_gives_up_after_the_transient_budget_naming_the_pull_request(
    rig: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.workshop._verdict import EXIT_UNREACHABLE

    fake, root = rig
    number = _submit(fake, root, armed=False, follow_to_verdict=False)
    clock = _Clock()
    fake.faults.drop_connections = 50
    with pytest.raises(SystemExit) as caught:
        follow_pull_request(
            _repo(fake),
            "feat/1-first",
            root,
            interval=15,
            timeout=1800,
            clock=clock,
            sleep=clock.sleep,
        )
    assert caught.value.code == EXIT_UNREACHABLE
    # Five failed polls and the waits between them; the fifth ends the
    # watch without a wait after it.
    assert clock.slept == [15.0] * 4
    out = capsys.readouterr().out
    assert "forge unreachable (5/5)" in out
    assert (
        "giving up: the forge was unreachable for 5 consecutive polls (75s at 15s)"
        in out
    )
    assert "Remote end closed connection" in out
    assert f"fake://{OWNER}/{NAME}/pulls/{number}" in out


def test_a_transient_forge_error_during_a_follow_retries_and_then_names_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.workshop._verdict import ForgeUnreachable, Pending, Transient, follow

    # Refusal first: a forge that never answers spends the budget, and
    # the follow names how long, the last error and the subject.
    def never() -> int | Pending:
        raise ForgeError("HTTP 502 on GET /runs", status=502)

    with pytest.raises(ForgeUnreachable) as caught:
        follow(
            None,
            never,
            subject="the runs of main",
            interval=0,
            timeout=None,
            transient=Transient(budget=2, interval=0),
        )
    line = caught.value.line
    assert "2 consecutive polls" in line and "HTTP 502" in line
    assert "the runs of main" in line
    # Within the budget a dropped poll prints once, and the next
    # answer is read; a pending answer prints its line as it arrives.
    polls: list[ForgeError | Pending | int] = [
        ForgeError("HTTP 502 on GET /runs", status=502),
        Pending("  waiting: queued", key="queued"),
        7,
    ]

    def flaky() -> int | Pending:
        answer = polls.pop(0)
        if isinstance(answer, ForgeError):
            raise answer
        return answer

    assert follow(None, flaky, subject="the runs of main", interval=0) == 7
    out = capsys.readouterr().out
    assert "forge unreachable (1/5): HTTP 502" in out
    assert "  waiting: queued" in out and "giving up" not in out


def test_a_follow_past_its_deadline_names_the_subject_and_the_last_state() -> None:
    from livery.workshop._verdict import FollowTimedOut, Pending, follow

    with pytest.raises(FollowTimedOut) as caught:
        follow(
            None,
            lambda: Pending("  waiting: queued", key="queued"),
            subject="run 7",
            interval=0,
            timeout=0,
        )
    assert caught.value.subject == "run 7"
    assert caught.value.last.state == "queued"
    assert "run 7" in str(caught.value)


def test_a_follow_prints_a_held_state_again_at_its_quiet_cadence(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.workshop._verdict import Pending, follow

    # A clock that moves 31 seconds a poll: the held line prints once,
    # then again after the quiet minute, never between.
    clock = _Clock()
    answers = iter([Pending("  waiting: queued", key="queued")] * 3 + ["done"])
    assert (
        follow(
            None,
            lambda: next(answers),
            subject="x",
            interval=31,
            quiet=60,
            clock=clock,
            sleep=clock.sleep,
        )
        == "done"
    )
    assert clock.slept == [31.0] * 3
    assert capsys.readouterr().out.count("  waiting: queued") == 2


def test_a_superseded_run_during_a_follow_is_reported_not_failed(
    rig: tuple[FakeForge, Path], pushes: ForgePushes
) -> None:
    from livery.extensions.workflow._verdict import classify

    # The commit's first run failed; the same workflow ran again at
    # the same commit and passed. The forge's combined status still
    # aggregates the red, as GitHub's does, and the follow once stopped
    # on it with exit 13. The newest run of each workflow decides.
    fake, root = rig
    pushes.outcome = "failure"
    number = _submit(fake, root, armed=False, follow_to_verdict=False)
    sha = git.head_sha(root)
    fake.push(OWNER, NAME, "feat/1-first", sha=sha, outcome="success")
    fake.settle(OWNER, NAME, sha)
    repo = _repo(fake)
    assert repo.checks.status(sha).state == "failure"
    verdict = classify(repo, "feat/1-first", root)
    assert verdict.state == "disarmed", verdict
    assert verdict.pr_number == number
    clock = _Clock()
    with pytest.raises(SystemExit) as caught:
        follow_pull_request(
            repo,
            "feat/1-first",
            root,
            interval=15,
            timeout=1800,
            clock=clock,
            sleep=clock.sleep,
        )
    assert caught.value.code == EXIT_DISARMED
    assert clock.slept == [15.0]


def test_a_pull_request_the_forge_cannot_merge_ends_the_follow_at_once(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.workflow._verdict import classify
    from livery.workshop._verdict import EXIT_CONFLICTS

    # GitHub starts no run for a pull request it cannot merge, so the
    # combined status stays none for as long as anyone waits, and the
    # local probe sees no conflict when a merge driver the forge
    # ignores resolves it here. The forge publishes the reason beside
    # the pull request, and that ends the follow at once.
    fake, root = rig
    number = _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    monkeypatch.setattr("livery.workshop._forge_lane.forge_kind", lambda root: "github")
    monkeypatch.setattr(repo.pr, "merge_hold", lambda n: "dirty")
    fake.faults.slow_status_reads = 20
    verdict = classify(repo, "feat/1-first", root)
    assert verdict.exit_code == EXIT_CONFLICTS and verdict.pr_number == number
    assert "the forge reports dirty" in verdict.detail
    with pytest.raises(SystemExit) as caught:
        follow_pull_request(repo, "feat/1-first", root, interval=0, timeout=60)
    assert caught.value.code == EXIT_CONFLICTS


def test_ci_status_wait_polls_through_dropped_connections_then_gives_up(
    rig: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.workshop._ci_tasks import runs_status_flow
    from livery.workshop._verdict import EXIT_UNREACHABLE

    fake, root = rig
    repo = _repo(fake)
    sha = git.head_sha(root)
    fake.push(OWNER, NAME, git.current_branch(root), outcome="success", sha=sha)
    fake.settle(OWNER, NAME, sha)
    # Without --wait a single unreadable poll is the caller's error.

    fake.faults.drop_connections = 1
    assert runs_status_flow(repo, root) == EXIT_UNREACHABLE
    assert "ci.status --wait" in capsys.readouterr().out
    fake.faults.drop_connections = 2
    assert runs_status_flow(repo, root, wait=True, interval=0, timeout=5) == 0
    out = capsys.readouterr().out
    assert "forge unreachable (2/5)" in out and "green: 1 run(s)" in out
    fake.faults.drop_connections = 50
    assert (
        runs_status_flow(repo, root, wait=True, interval=0, timeout=5)
        == EXIT_UNREACHABLE
    )
    assert "giving up" in capsys.readouterr().out


def test_a_merge_in_flight_wins_over_a_stale_arming_read(
    rig: tuple[FakeForge, Path],
) -> None:
    # Forge evidence (livery PR #21): the server merges between the
    # open-PR read and the arming read, so the consumed schedule looks
    # like "green and not armed". The re-read must answer merged.
    fake, root = rig
    _submit(fake, root, armed=False, follow_to_verdict=False)
    repo = _repo(fake)
    real_pr = repo.pr

    class RacingPRs:
        def find_by_head(self, branch: str, state: StateFilter = "open"):
            pr = real_pr.find_by_head(branch, state="all")
            if pr is not None and not pr.merged:
                return pr
            # Replay the stale open-PR read the race produces.

            return None if pr is None else replace(pr, merged=False, state="open")

        def find_by_head_sha(self, sha: str):
            return real_pr.find_by_head_sha(sha)

        def is_armed(self, number: int) -> bool:
            return False

        def get(self, number: int):
            return real_pr.get(number)

    class RacingRepo:
        pr = RacingPRs()
        checks = repo.checks

    real_pr.arm(1, title="feat: the first change")  # green: merges now
    verdict = classify(RacingRepo(), "feat/1-first", root)  # type: ignore[arg-type]
    assert verdict.state == "merged" and verdict.exit_code == 0


def test_conflicts_classify_before_arming(rig: tuple[FakeForge, Path]) -> None:
    fake, root = rig
    _submit(fake, root, armed=False, follow_to_verdict=False)
    other = root.parent / "other"
    _git(
        root.parent,
        "clone",
        str(root.parent / "origin.git"),
        "other",
    )
    (other / "work.txt").write_text("their conflicting line\n")
    _git(other, "add", ".")
    _git(other, "commit", "-m", "feat: their change")
    _git(other, "push", "origin", "main")
    verdict = classify(_repo(fake), "feat/1-first", root)
    assert verdict.exit_code == EXIT_CONFLICTS


def test_force_is_refused_on_workflow_branches(rig: tuple[FakeForge, Path]) -> None:
    fake, root = rig
    _git(root, "checkout", "-b", "workflow/release/forge")
    with pytest.raises(_FAILURES) as caught:
        _submit(fake, root, force=True, follow_to_verdict=False)
    message = str(caught.value)
    assert "never force-pushed" in message
    assert "workflow.abort" in message


def test_a_rejected_push_teaches_the_fix_commit_and_the_force(
    rig: tuple[FakeForge, Path],
) -> None:
    fake, root = rig
    _submit(fake, root, follow_to_verdict=False)
    _git(root, "commit", "--amend", "-m", "feat: the first change, rewritten")
    with pytest.raises(_FAILURES) as caught:
        _submit(fake, root, follow_to_verdict=False)
    message = str(caught.value)
    assert "new commit" in message and "submit --force" in message


def test_force_names_the_discarded_commits_and_lands(
    rig: tuple[FakeForge, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    fake, root = rig
    _submit(fake, root, follow_to_verdict=False)
    _git(root, "commit", "--amend", "-m", "feat: the first change, rewritten")
    _submit(fake, root, force=True, follow_to_verdict=False)
    out = capsys.readouterr().out
    assert "forcing discards these commits" in out
    assert "feat: the first change" in out  # the old tip, named
    remote = _git(root, "ls-remote", "origin", "feat/1-first").split()[0]
    local = _git(root, "rev-parse", "HEAD").strip()
    assert remote == local
    assert "reusing PR #1" in out


def test_the_lease_refuses_an_advance_this_clone_never_saw(
    tmp_path: Path, rig: tuple[FakeForge, Path]
) -> None:
    # The push-level guard, forced without the flow's fetch: a
    # colleague's commit that arrived after our last fetch makes the
    # lease refuse rather than clobber blind.
    _fake, root = rig
    git.push(root, "feat/1-first")
    other = tmp_path / "other"
    _git(
        tmp_path,
        "clone",
        str(tmp_path / "origin.git"),
        "other",
    )
    _git(other, "checkout", "feat/1-first")
    (other / "theirs.txt").write_text("theirs\n")
    _git(other, "add", ".")
    _git(other, "commit", "-m", "feat: a colleague advanced the branch")
    _git(other, "push", "origin", "feat/1-first")
    _git(root, "commit", "--amend", "-m", "feat: rewritten locally")

    with pytest.raises(git.GitError) as caught:
        git.push_force(root, "feat/1-first")
    text = str(caught.value)
    assert "stale info" in text or "rejected" in text
