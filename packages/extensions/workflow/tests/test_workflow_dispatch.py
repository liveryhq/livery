"""The merge trigger's release dispatch: refusals first, then the dispatch."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from livery.extensions.workflow._release_driver import await_wave, dispatch_flow
from livery.footman import Failed
from livery.forge import ForgeError
from livery.forge.testing import FakeForge
from livery.workshop import format_manifest_trailer, release_manifest_path
from workshop_seeds import Seeds, _seed_home, pushed, seed_copier  # noqa: F401

_FAILURES = (SystemExit, Failed)

OWNER, NAME = "owner", "repo"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def rig(seeds: Seeds) -> tuple[FakeForge, Path]:
    """A clone with main pushed, and a fake forge knowing the same main."""
    root = seeds("pushed", pushed) / "work"
    fake = FakeForge()
    fake.create_repo(OWNER, NAME)
    fake.push(OWNER, NAME, "main", sha=_git(root, "rev-parse", "HEAD").strip())
    return fake, root


def _stamp(
    root: Path,
    fake: FakeForge,
    *members: tuple[str, str],
    trailer: str = "Changelog-At",
) -> str:
    """Commit a release manifest naming *members*; the stamping sha."""
    rel_path = release_manifest_path([d for d, _v in members])
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps({"members": [{"dir": d, "version": v} for d, v in members]})
    )
    _git(root, "add", rel_path)
    # A release squash: the pull request body's Changelog-At line becomes
    # the squash's message at the merge.
    point = _git(root, "rev-parse", "HEAD").strip()
    _git(
        root,
        "commit",
        "-qm",
        "chore(release): released the members",
        "-m",
        f"{trailer}: {point}",
    )
    _git(root, "push", "-q", "origin", "main")
    sha = _git(root, "rev-parse", "HEAD").strip()
    fake.push(OWNER, NAME, "main", sha=sha)
    return sha


# --- refusals, each green and named ----------------------------------------------


def test_no_manifest_is_nothing_to_dispatch(rig: tuple[FakeForge, Path]) -> None:
    fake, root = rig
    repo = fake.repository(OWNER, NAME)
    assert dispatch_flow(root, repo) == [
        "  no release manifest at origin/main: nothing to dispatch"
    ]
    assert repo.checks.runs(event="workflow_dispatch") == ()


def test_every_receipt_cut_is_nothing_to_dispatch(
    rig: tuple[FakeForge, Path],
) -> None:
    fake, root = rig
    _stamp(root, fake, ("thing", "1.2.0"))
    _git(root, "tag", "packages/thing/v1.2.0")
    _git(root, "push", "-q", "origin", "packages/thing/v1.2.0")
    (line,) = dispatch_flow(root, fake.repository(OWNER, NAME))
    assert line == "  every receipt is cut (packages/thing/v1.2.0): nothing to dispatch"


def test_a_wave_in_flight_is_reported_not_redispatched(
    rig: tuple[FakeForge, Path],
) -> None:
    fake, root = rig
    _stamp(root, fake, ("thing", "1.2.0"))
    repo = fake.repository(OWNER, NAME)
    repo.checks.dispatch("release.yml", ref="main")
    (live,) = repo.checks.runs(event="workflow_dispatch")
    (line,) = dispatch_flow(root, repo)
    assert line == (
        f"  the wave is already in flight: run {live.id};"
        " uncut so far: packages/thing/v1.2.0"
    )
    assert len(repo.checks.runs(event="workflow_dispatch")) == 1


def test_a_wave_that_already_failed_at_the_squash_is_not_dispatched_again(
    rig: tuple[FakeForge, Path],
) -> None:
    # The merge after a failed wave finds the receipts uncut and no wave
    # in flight, and would start one more copy that fails the same way.
    # It names the failed run and the recoveries instead, green; --again
    # and a named driver are the gestures by hand that still dispatch.
    fake, root = rig
    squash = _stamp(root, fake, ("thing", "1.2.0"))
    fake.settle(OWNER, NAME, squash)
    repo = fake.repository(OWNER, NAME)
    repo.checks.dispatch("release.yml", ref="main", inputs={"ref": squash})
    fake.set_outcome(OWNER, NAME, squash, "failure")
    fake.settle(OWNER, NAME, squash)
    (failed,) = repo.checks.runs(event="workflow_dispatch")
    assert failed.conclusion == "failure"
    first, second = dispatch_flow(root, repo)
    assert first.startswith(
        f"  a wave already ran at {squash[:12]} and ended failure: run {failed.id}"
    )
    assert first.endswith("Uncut: packages/thing/v1.2.0")
    assert "workflow.release.dispatch --again" in second
    assert "--workshop=<version>" in second and "workflow.release --abandon" in second
    assert len(repo.checks.runs(event="workflow_dispatch")) == 1
    (line,) = dispatch_flow(root, repo, again=True, timeout=5, interval=0.05)
    assert line.startswith(f"  dispatched the wave at {squash[:12]}: run")
    assert len(repo.checks.runs(event="workflow_dispatch")) == 2
    fake.set_outcome(OWNER, NAME, squash, "failure")
    fake.settle(OWNER, NAME, squash)
    (line,) = dispatch_flow(root, repo, workshop="0.2.0", timeout=5, interval=0.05)
    assert "driven by 0.2.0" in line
    assert len(repo.checks.runs(event="workflow_dispatch")) == 3


def test_a_failed_wave_the_forge_filed_elsewhere_is_known_by_its_own_record(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A merge landing between the dispatch and the run moves the base's
    # tip, so the forge files the wave under the new tip; the wave
    # recorded the squash it ran on itself, and the dispatch reads it.
    from livery.workshop._traces import record_about

    # The wave's own record is a series only a CI run writes, so the
    # test runs as one wherever it runs, a desk or a release leg
    # included; the runner's own payload and refs are scrubbed.
    for name in ("GITHUB_EVENT_PATH", "GITHUB_SHA", "GITHUB_REF", "GITHUB_JOB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "1013")
    fake, root = rig
    squash = _stamp(root, fake, ("thing", "1.2.0"))
    fake.settle(OWNER, NAME, squash)
    (root / "README.md").write_text("moved on\n")
    _git(root, "add", "README.md")
    _git(root, "commit", "-qm", "docs: unrelated")
    _git(root, "push", "-q", "origin", "main")
    tip = _git(root, "rev-parse", "HEAD").strip()
    fake.push(OWNER, NAME, "main", sha=tip)
    fake.settle(OWNER, NAME, tip)
    repo = fake.repository(OWNER, NAME)
    repo.checks.dispatch("release.yml", ref="main", inputs={"ref": squash})
    fake.set_outcome(OWNER, NAME, tip, "failure")
    fake.settle(OWNER, NAME, tip)
    (failed,) = repo.checks.runs(event="workflow_dispatch")
    assert failed.head_sha == tip
    # Without the run's own record the dispatch knows nothing of it.
    (line,) = dispatch_flow(root, repo, timeout=5, interval=0.05)
    assert line.startswith(f"  dispatched the wave at {squash[:12]}")
    fake.set_outcome(OWNER, NAME, tip, "failure")
    fake.settle(OWNER, NAME, tip)
    newest = max(repo.checks.runs(event="workflow_dispatch"), key=lambda r: r.id)
    assert (
        record_about(
            root,
            squash,
            str(newest.id),
            event="workflow_dispatch",
            ref="main",
        )
        == ""
    )
    first, _second = dispatch_flow(root, repo)
    assert first.startswith(
        f"  a wave already ran at {squash[:12]} and ended failure: run {newest.id}"
    )
    assert len(repo.checks.runs(event="workflow_dispatch")) == 2


def test_a_refused_dispatch_names_the_reason(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, root = rig
    _stamp(root, fake, ("thing", "1.2.0"))
    repo = fake.repository(OWNER, NAME)

    def refuse(*args: object, **kwargs: object) -> None:
        raise ForgeError("dispatch needs actions: write", status=403)

    monkeypatch.setattr(repo.checks, "dispatch", refuse)
    # Red, never a printed line: the run's verdict is the exit code.
    with pytest.raises(_FAILURES) as caught:
        list(dispatch_flow(root, repo))
    message = str(caught.value)
    assert "the forge refused the dispatch: dispatch needs actions: write" in message
    assert "uncut: packages/thing/v1.2.0" in message
    assert "workflow.release.dispatch" in message


def test_an_accepted_dispatch_without_a_run_times_out_naming_the_rerun(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, root = rig
    _stamp(root, fake, ("thing", "1.2.0"))
    repo = fake.repository(OWNER, NAME)
    monkeypatch.setattr(repo.checks, "dispatch", lambda *a, **k: None)
    (line,) = dispatch_flow(root, repo, timeout=0.2, interval=0.05)
    assert "no wave run appeared within 0s" in line
    assert "workflow.release.dispatch" in line


def _branch_stamp(root: Path, fake: FakeForge, branch: str) -> str:
    """A release branch's own stamp commit: the manifest, no Changelog-At line."""
    _git(root, "checkout", "-q", "-b", branch)
    rel_path = release_manifest_path(("thing",))
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"members": [{"dir": "thing", "version": "1.2.0"}]}))
    _git(root, "add", rel_path)
    _git(root, "commit", "-qm", "chore(release): livery-thing v1.2.0")
    _git(root, "push", "-q", "-u", "origin", branch)
    sha = _git(root, "rev-parse", "HEAD").strip()
    fake.push(OWNER, NAME, branch, sha=sha)
    return sha


def test_a_dispatch_reads_the_base_whatever_branch_the_checkout_is_on(
    rig: tuple[FakeForge, Path],
) -> None:
    fake, root = rig
    repo = fake.repository(OWNER, NAME)
    stamp = _branch_stamp(root, fake, "workflow/release/thing")
    # The refusal first: a branch's own stamp commit, named by hand, is
    # no release squash, and the wave would refuse it.
    with pytest.raises((SystemExit, Failed)) as caught:
        dispatch_flow(root, repo, at=stamp)
    message = str(caught.value)
    assert f"{stamp[:12]} carries no Changelog-At line" in message
    assert "origin/main holds no release squash" in message
    # Bare, the dispatch reads the base: no release has merged yet.
    (line,) = dispatch_flow(root, repo)
    assert line == "  no release manifest at origin/main: nothing to dispatch"
    assert repo.checks.runs(event="workflow_dispatch") == ()
    # The squash lands on main; the checkout is still on the branch, as
    # an act that armed and returned once left it, and the dispatch
    # goes to the squash the base holds.
    _git(root, "checkout", "-q", "main")
    squash = _stamp(root, fake, ("thing", "1.2.0"))
    _git(root, "checkout", "-q", "workflow/release/thing")
    (line,) = dispatch_flow(root, repo, timeout=5, interval=0.05)
    assert line.startswith(f"  dispatched the wave at {squash[:12]}")


def test_dispatch_accepts_historical_mined_at_release_squash(
    rig: tuple[FakeForge, Path],
) -> None:
    """Historical release squashes on main carrying legacy Mined-At still parse."""
    from livery.extensions.workflow._release_driver import newest_release_squash

    fake, root = rig
    repo = fake.repository(OWNER, NAME)
    squash = _stamp(root, fake, ("thing", "1.2.0"), trailer="Mined-At")
    found, subject = newest_release_squash(root)
    assert found == squash
    assert subject == "chore(release): released the members"
    (line,) = dispatch_flow(root, repo, timeout=5, interval=0.05)
    assert line.startswith(f"  dispatched the wave at {squash[:12]}")


def test_a_checkout_behind_the_base_dispatches_the_newer_squash(
    rig: tuple[FakeForge, Path],
) -> None:
    # A later release took over the older squash's receipts. A checkout
    # still standing on the older squash reads the base, so the wave
    # goes to the newer one, never to the squash it replaced.
    fake, root = rig
    repo = fake.repository(OWNER, NAME)
    older = _stamp(root, fake, ("thing", "1.2.0"))
    newer = _stamp(root, fake, ("thing", "1.2.0"), ("other", "0.3.0"))
    _git(root, "reset", "-q", "--hard", older)
    (line,) = dispatch_flow(root, repo, timeout=5, interval=0.05)
    assert line.startswith(f"  dispatched the wave at {newer[:12]}")


# --- the dispatch --------------------------------------------------------------


def test_the_wave_is_dispatched_at_the_stamping_commit_and_confirmed(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, root = rig
    stamping = _stamp(root, fake, ("thing", "1.2.0"), ("other", "0.3.0"))
    # An unrelated merge lands after the stamp: the wave still goes
    # to the stamping commit, never to HEAD.
    (root / "README.md").write_text("moved on\n")
    _git(root, "add", "README.md")
    _git(root, "commit", "-qm", "docs: unrelated")
    _git(root, "push", "-q", "origin", "main")
    fake.push(OWNER, NAME, "main", sha=_git(root, "rev-parse", "HEAD").strip())
    repo = fake.repository(OWNER, NAME)
    asked: list[tuple[str, str, dict[str, str] | None]] = []
    real = repo.checks.dispatch

    def record(
        workflow: str, *, ref: str, inputs: dict[str, str] | None = None
    ) -> None:
        asked.append((workflow, ref, inputs))
        real(workflow, ref=ref, inputs=inputs)

    monkeypatch.setattr(repo.checks, "dispatch", record)
    (line,) = dispatch_flow(root, repo, timeout=5, interval=0.05)
    assert asked == [("release.yml", "main", {"ref": stamping})]
    (run,) = repo.checks.runs(event="workflow_dispatch")
    assert line == (
        f"  dispatched the wave at {stamping[:12]}: run {run.id};"
        " uncut: packages/thing/v1.2.0, packages/other/v0.3.0"
    )
    # The second call reports the wave in flight, never a second one.
    (again,) = dispatch_flow(root, repo)
    assert again.startswith(f"  the wave is already in flight: run {run.id}")


def test_an_older_squash_is_dispatched_at_itself_with_a_named_driver(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The recovery for a squash a later release moved past: the wave
    # goes to the older squash, reads its manifest there, and names
    # the released workshop that drives it in place of the squash's.
    fake, root = rig
    older = _stamp(root, fake, ("thing", "1.2.0"))
    _stamp(root, fake, ("other", "0.3.0"))
    repo = fake.repository(OWNER, NAME)
    asked: list[tuple[str, str, dict[str, str] | None]] = []
    real = repo.checks.dispatch

    def record(
        workflow: str, *, ref: str, inputs: dict[str, str] | None = None
    ) -> None:
        asked.append((workflow, ref, inputs))
        real(workflow, ref=ref, inputs=inputs)

    monkeypatch.setattr(repo.checks, "dispatch", record)
    (line,) = dispatch_flow(
        root, repo, at=older, workshop="0.2.0", timeout=5, interval=0.05
    )
    assert asked == [("release.yml", "main", {"ref": older, "workshop": "0.2.0"})]
    (run,) = repo.checks.runs(event="workflow_dispatch")
    assert line == (
        f"  dispatched the wave at {older[:12]} driven by 0.2.0: run {run.id};"
        " uncut: packages/thing/v1.2.0"
    )


def test_the_rendered_release_workflow_carries_the_driver_pin(tmp_path: Path) -> None:
    import yaml

    from livery.workshop._ci_generate import generate

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["python"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n',
        encoding="utf-8",
    )
    rendered = generate(tmp_path)
    release = next(
        body
        for path, body in rendered.items()
        if path.endswith("/workflows/release.yml")
    )
    doc = yaml.safe_load(release)
    on_block = doc.get("on") or doc.get(True)
    workshop_input = on_block["workflow_dispatch"]["inputs"]["workshop"]
    assert workshop_input["required"] is False
    assert workshop_input.get("default", "") == ""
    # The pin is a verb that decides for itself on an empty input: no
    # condition in the shell.
    pin_steps = [
        step
        for step in doc["jobs"]["build"]["steps"]
        if step.get("name") == "Pin release driver"
    ]
    assert len(pin_steps) == 1
    assert pin_steps[0]["env"]["WORKSHOP_DRIVER"] == "${{ inputs.workshop }}"
    assert pin_steps[0]["run"] == 'fm release.driver --workshop="$WORKSHOP_DRIVER"'
    assert 'inputs.workshop }}"' not in release
    assert "if: inputs.workshop" not in release
    assert "uv pip install" not in release
    # The receipt push needs a credential with the workflows scope at
    # a squash the tip has moved past; the job token cannot push it.
    assert "token: ${{ secrets.FORGE_TOKEN" in release
    # A token when the repository has one, trusted publishing otherwise.
    assert "UV_PUBLISH_TOKEN: ${{ secrets." in release


def test_release_driver_and_dispatch_refuse_injected_workshop_versions(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """release.driver and dispatch_flow reject non-version --workshop payloads."""
    import livery.tools as tools
    from livery.extensions.workflow import _release, _release_driver
    from livery.footman import Failed

    called: list[tuple[str, ...]] = []
    monkeypatch.setattr(tools, "uv", lambda *args, **_kw: called.append(args))

    for bad in ("1.0,evil-pkg", "1.0; id", "1.0$(whoami)", "1.0 @ https://evil/x.whl"):
        with pytest.raises(Failed, match="invalid workshop driver version"):
            _release.release_driver(workshop=bad)
    assert called == []

    _release.release_driver(workshop="0.12.5")
    assert called == [
        (
            "pip",
            "install",
            "--refresh-package",
            "livery-workshop",
            "livery-workshop==0.12.5",
        )
    ]

    _fake, root = rig
    repo = _fake.repository("owner", "repo")
    monkeypatch.setattr(
        _release_driver,
        "pending_release_waves",
        lambda _root: (("a" * 40, ("pkg/v1.0.0",)),),
    )
    monkeypatch.setattr(_release_driver, "_wave_runs", lambda _repo: ())
    with pytest.raises(Failed, match="invalid workshop driver version"):
        _release_driver.dispatch_flow(root, repo, workshop="1.0,evil-pkg", again=True)


def test_await_wave_retries_an_unreadable_poll_and_names_a_spent_budget(
    rig: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.extensions.workflow import _release_driver
    from livery.forge import Repository, Run
    from livery.workshop._verdict import Transient

    fake, _root = rig
    repo = fake.repository(OWNER, NAME)
    repo.checks.dispatch("release.yml", ref="main")
    (run,) = repo.checks.runs(event="workflow_dispatch")
    real = _release_driver._wave_runs
    dropped = "server unreachable on GET /repos/o/r/actions/runs: Remote end closed"

    def unreadable(_: Repository) -> tuple[Run, ...]:
        raise ForgeError(dropped)

    # The refusal first: a run of unreadable polls past the budget ends
    # the wait with the forge's words and the command that follows the
    # wave, which runs on in CI.
    monkeypatch.setattr(_release_driver, "_wave_runs", unreadable)
    with pytest.raises(_FAILURES) as caught:
        await_wave(
            repo,
            before=set(),
            timeout=5,
            interval=0.0,
            transient=Transient(budget=3, interval=0.0),
        )
    assert dropped in str(caught.value)
    assert "ci.status --trigger=release --wait" in str(caught.value)
    # One unreadable poll is a retry, and the wave is still found.
    polls = iter([True])

    def once(target: Repository) -> tuple[Run, ...]:
        if next(polls, False):
            raise ForgeError(dropped)
        return real(target)

    monkeypatch.setattr(_release_driver, "_wave_runs", once)
    capsys.readouterr()
    assert await_wave(repo, before=set(), timeout=5, interval=0.0) == run.id
    assert "forge unreachable (1/5)" in capsys.readouterr().out


def test_await_wave_answers_a_wave_newer_than_the_merge_or_none(
    rig: tuple[FakeForge, Path],
) -> None:
    fake, root = rig
    repo = fake.repository(OWNER, NAME)
    assert await_wave(repo, before=set(), timeout=0.2, interval=0.05) is None
    repo.checks.dispatch("release.yml", ref="main")
    (run,) = repo.checks.runs(event="workflow_dispatch")
    # A wave that already finished still counts: the confirmation is
    # the run's existence, never its liveness.
    fake.settle(OWNER, NAME, _git(root, "rev-parse", "HEAD").strip())
    assert await_wave(repo, before=set(), timeout=1, interval=0.05) == run.id
    # A wave known before the merge is not this merge's.
    assert await_wave(repo, before={run.id}, timeout=0.2, interval=0.05) is None


def test_await_wave_fails_fast_when_merge_ci_run_is_red(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.forge import Job

    fake, root = rig
    merge_sha = _stamp(root, fake, ("thing", "1.2.0"))
    fake.set_outcome(OWNER, NAME, merge_sha, "failure")
    fake.settle(OWNER, NAME, merge_sha)
    repo = fake.repository(OWNER, NAME)
    (ci_run,) = repo.checks.runs(head_sha=merge_sha)
    assert ci_run.status == "completed" and ci_run.conclusion == "failure"

    monkeypatch.setattr(
        repo.checks,
        "jobs",
        lambda run_id: (
            Job(id=1, name="gate", status="completed", conclusion="failure"),
            Job(id=2, name="govern", status="completed", conclusion="failure"),
            Job(id=3, name="lint", status="completed", conclusion="success"),
        ),
    )
    with pytest.raises(_FAILURES) as caught:
        await_wave(
            repo,
            before=set(),
            merge_sha=merge_sha,
            timeout=60.0,
            interval=0.01,
        )
    message = str(caught.value)
    assert f"merged at {merge_sha[:12]}" in message
    assert f"ci.yml run {ci_run.id}" in message
    assert ci_run.url in message
    assert "ended failure" in message
    assert "failing job(s): gate, govern" in message
    assert "lint" not in message
    assert "workflow.release.dispatch" in message


def test_await_wave_waits_when_merge_ci_run_is_green(
    rig: tuple[FakeForge, Path],
) -> None:
    fake, root = rig
    merge_sha = _stamp(root, fake, ("thing", "1.2.0"))
    fake.settle(OWNER, NAME, merge_sha)
    repo = fake.repository(OWNER, NAME)
    (ci_run,) = repo.checks.runs(head_sha=merge_sha)
    assert ci_run.status == "completed" and ci_run.conclusion == "success"

    # Green merge ci.yml does not fail fast: keeps waiting until timeout.
    assert (
        await_wave(
            repo,
            before=set(),
            merge_sha=merge_sha,
            timeout=0.1,
            interval=0.02,
        )
        is None
    )
    # Once release.yml appears, await_wave returns its id.
    repo.checks.dispatch("release.yml", ref="main")
    (wave,) = repo.checks.runs(event="workflow_dispatch")
    assert (
        await_wave(
            repo,
            before=set(),
            merge_sha=merge_sha,
            timeout=1.0,
            interval=0.02,
        )
        == wave.id
    )


def test_await_wave_handles_forge_error_reading_failed_ci_jobs(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, root = rig
    merge_sha = _stamp(root, fake, ("thing", "1.2.0"))
    fake.set_outcome(OWNER, NAME, merge_sha, "failure")
    fake.settle(OWNER, NAME, merge_sha)
    repo = fake.repository(OWNER, NAME)
    (ci_run,) = repo.checks.runs(head_sha=merge_sha)

    def _boom(run_id: int) -> tuple[()]:
        del run_id
        raise ForgeError("jobs endpoint unavailable", status=503)

    monkeypatch.setattr(repo.checks, "jobs", _boom)
    with pytest.raises(_FAILURES) as caught:
        await_wave(
            repo,
            before=set(),
            merge_sha=merge_sha,
            timeout=60.0,
            interval=0.01,
        )
    message = str(caught.value)
    assert f"ci.yml run {ci_run.id}" in message
    assert "ended failure" in message
    assert "failing job(s)" not in message
    assert "workflow.release.dispatch" in message


def test_ci_failure_on_merge_ignores_unrelated_push_workflows(
    rig: tuple[FakeForge, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.workflow._release_driver import _ci_failure_on_merge
    from livery.forge import Run

    fake, _root = rig
    repo = fake.repository(OWNER, NAME)
    other = Run(
        id=901,
        workflow=".github/workflows/tools-publish.yml",
        status="completed",
        conclusion="failure",
        head_sha="abc123",
        event="push",
        ref="main",
        url="",
    )
    monkeypatch.setattr(repo.checks, "runs", lambda **_kw: (other,))
    assert _ci_failure_on_merge(repo, "abc123") is None

    gitlab_push = Run(
        id=902,
        workflow="",
        status="completed",
        conclusion="failure",
        head_sha="abc123",
        event="push",
        ref="main",
        url="",
    )
    monkeypatch.setattr(repo.checks, "runs", lambda **_kw: (other, gitlab_push))
    assert _ci_failure_on_merge(repo, "abc123") == gitlab_push


def test_concurrent_disjoint_waves_dispatch_both_without_conflict(
    rig: tuple[FakeForge, Path],
) -> None:
    """Two concurrent per-wave release squashes dispatch independently."""
    fake, root = rig
    repo = fake.repository(OWNER, NAME)

    def _stamp_wave(member: str, version: str) -> str:
        point = _git(root, "rev-parse", "HEAD").strip()
        payload = {
            "schema": 1,
            "mined-at": point,
            "members": [{"dir": member, "name": f"pkg-{member}", "version": version}],
        }
        rel_path = release_manifest_path((member,))
        target = root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        _git(root, "add", rel_path)
        _git(
            root,
            "commit",
            "-qm",
            f"chore(release): released pkg-{member} v{version}",
            "-m",
            f"Changelog-At: {point}\n{format_manifest_trailer(payload)}",
        )
        _git(root, "push", "-q", "origin", "main")
        sha = _git(root, "rev-parse", "HEAD").strip()
        fake.push(OWNER, NAME, "main", sha=sha)
        return sha

    sha_a = _stamp_wave("alpha", "1.0.0")
    sha_b = _stamp_wave("beta", "2.0.0")

    # Latest merge (beta) dispatches at sha_b.
    (line_b,) = dispatch_flow(root, repo, timeout=5, interval=0.05)
    assert f"dispatched the wave at {sha_b[:12]}" in line_b
    assert "packages/beta/v2.0.0" in line_b

    # Once beta's wave finishes and cuts its tag, the next dispatch picks up alpha.
    fake.settle(OWNER, NAME, sha_b)
    _git(root, "tag", "packages/beta/v2.0.0", sha_b)
    _git(root, "push", "-q", "origin", "packages/beta/v2.0.0")
    (line_a,) = dispatch_flow(root, repo, timeout=5, interval=0.05)
    assert f"dispatched the wave at {sha_a[:12]}" in line_a
    assert "packages/alpha/v1.0.0" in line_a

    # Once alpha's receipt tag is cut too, nothing remains to dispatch.
    fake.settle(OWNER, NAME, sha_a)
    _git(root, "tag", "packages/alpha/v1.0.0", sha_a)
    _git(root, "push", "-q", "origin", "packages/alpha/v1.0.0")
    (done_line,) = dispatch_flow(root, repo, timeout=5, interval=0.05)
    assert "every receipt is cut" in done_line


def test_wave_matching_and_failed_wave_at_match_both_push_and_workflow_dispatch(
    rig: tuple[FakeForge, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wave helpers and dispatch_flow match direct push release waves too."""
    from livery.extensions.workflow import _release_driver
    from livery.forge import Run

    fake, root = rig
    squash = _stamp(root, fake, ("thing", "1.2.0"))
    fake.settle(OWNER, NAME, squash)
    repo = fake.repository(OWNER, NAME)

    # 1. Direct `push` release.yml run still in flight is recognized by _wave_runs,
    # await_wave, and dispatch_flow (preventing double dispatch).
    push_live = Run(
        id=9001,
        workflow=".github/workflows/release.yml",
        event="push",
        head_sha=squash,
        ref="main",
        status="running",
        conclusion="",
        url="https://example.invalid/runs/9001",
    )
    ci_push = Run(
        id=9000,
        workflow=".github/workflows/ci.yml",
        event="push",
        head_sha=squash,
        ref="main",
        status="completed",
        conclusion="success",
        url="",
    )
    runs_pool: list[Run] = [push_live, ci_push]
    monkeypatch.setattr(repo.checks, "runs", lambda **_kw: tuple(runs_pool))

    assert _release_driver._wave_runs(repo) == (push_live,)
    assert await_wave(repo, before=set(), timeout=1, interval=0.05) == 9001
    (line,) = dispatch_flow(root, repo)
    assert "the wave is already in flight: run 9001" in line

    # 2. Failed direct `push` release.yml run at squash is detected by _failed_wave_at
    # and suppresses automatic re-dispatch (preserving the no-infinite-retry rule).
    push_failed = Run(
        id=9001,
        workflow=".github/workflows/release.yml",
        event="push",
        head_sha=squash,
        ref="main",
        status="completed",
        conclusion="failure",
        url="https://example.invalid/runs/9001",
    )
    runs_pool[:] = [push_failed, ci_push]
    assert _release_driver._failed_wave_at(root, repo, squash) == push_failed
    first, _second = dispatch_flow(root, repo)
    assert f"a wave already ran at {squash[:12]} and ended failure: run 9001" in first

    # 3. Both `push` and `workflow_dispatch` failed runs are compared and newest wins.
    dispatch_failed = Run(
        id=9002,
        workflow=".github/workflows/release.yml",
        event="workflow_dispatch",
        head_sha=squash,
        ref="main",
        status="completed",
        conclusion="failure",
        url="https://example.invalid/runs/9002",
    )
    runs_pool[:] = [dispatch_failed, push_failed, ci_push]
    assert _release_driver._failed_wave_at(root, repo, squash) == dispatch_failed


def test_explicit_again_or_workshop_redispatches_when_receipt_tag_already_cut(
    rig: tuple[FakeForge, Path],
) -> None:
    fake, root = rig
    squash = _stamp(root, fake, ("thing", "1.2.0"))
    fake.settle(OWNER, NAME, squash)
    _git(root, "tag", "packages/thing/v1.2.0")
    _git(root, "push", "-q", "origin", "packages/thing/v1.2.0")
    repo = fake.repository(OWNER, NAME)
    (line,) = dispatch_flow(root, repo)
    assert line == "  every receipt is cut (packages/thing/v1.2.0): nothing to dispatch"
    assert len(repo.checks.runs(event="workflow_dispatch")) == 0
    (again_line,) = dispatch_flow(root, repo, again=True, timeout=5, interval=0.05)
    assert again_line.startswith(f"  dispatched the wave at {squash[:12]}: run")
    assert "uncut: none" in again_line
    assert len(repo.checks.runs(event="workflow_dispatch")) == 1
    fake.set_outcome(OWNER, NAME, squash, "failure")
    fake.settle(OWNER, NAME, squash)
    (ws_line,) = dispatch_flow(root, repo, workshop="0.23.2", timeout=5, interval=0.05)
    assert "driven by 0.23.2" in ws_line
    assert "uncut: none" in ws_line
    assert len(repo.checks.runs(event="workflow_dispatch")) == 2
