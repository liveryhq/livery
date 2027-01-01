"""The update wave's flow, the arming ladder, and the package generator."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from livery import git
from livery.extensions.workflow._submit import arming_reason, ci_automerge
from livery.extensions.workflow._update_driver import (
    GATE_FAILED_TRAILER,
    GateResult,
    UpdateDriver,
    run_apply_project,
    run_gate,
    wait_for_releases,
)
from livery.extensions.workflow._workflow_engine import run_workflow
from livery.footman import Failed
from livery.forge import Repository
from livery.forge.testing import FakeForge
from workshop_composed import IDENTITY
from workshop_installed import skip_unless_installed
from workshop_members import template_verb, wired_here
from workshop_seeds import Seeds, _seed_home, seed_copier, wire_pushes  # noqa: F401

# Bound before the autouse no-op fixture patches the module attribute,
# so the red-gate and subprocess-compose tests can put the real helpers back.
_REAL_APPLY_PROJECT = run_apply_project
_REAL_GATE = run_gate

_FAILURES = (SystemExit, Failed)

ROOT = Path(__file__).resolve().parents[3]


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)


def _build(base: Path) -> None:
    """A clean clone of a bare origin, current with its own render.

    Built once per session by the `seeds` fixture and copied per test:
    the render and the sync inside it cost more than the git processes
    around them, and no test needs either repeated.
    """
    origin = base / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "--initial-branch=main")
    root = base / "ws"
    _git(base, "clone", str(origin), "ws")

    # The contract is a birth-time seed the render never touches; the
    # tests stand in for the birth verb and write it whole.
    (root / "workshop.toml").write_text(
        "[workspace]\n" + IDENTITY + "extensions = []\n"
        '\n[forge]\nkind = "github"\nowner = "owner"\n'
        '\n[ci]\nrunners = ["ubuntu-latest"]\nrequired-context = "gate"\n'
    )
    from livery.workshop._sync import sync_workspace
    from livery.workshop._templates import apply_project

    apply_project(root)
    (root / "packages").mkdir(exist_ok=True)
    # The first sync seeds AGENTS.md when agents is listed; committing it
    # makes the instance current, the state the no-op assertions need.
    sync_workspace(root)
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: seed")
    _git(root, "push", "-u", "origin", "main")


def _fake_pair(monkeypatch: pytest.MonkeyPatch, root: Path) -> tuple[FakeForge, Path]:
    """The fake forge; every push through livery.git reaches it and settles."""
    fake = FakeForge()
    fake.create_repo("willemkokke", "livery", private=True, description="t")
    wire_pushes(monkeypatch, fake, "willemkokke", "livery")
    return fake, root


@pytest.fixture(autouse=True)
def _no_toolchain(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep uv and the gate out of the toy instance; tests override."""
    from livery.workshop._templates import apply_project

    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_uv", lambda *args, root: None
    )
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_apply_project",
        lambda root: list(apply_project(root)),
    )
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_gate",
        lambda root, *, allow_red=False: GateResult(ok=True, code=0),
    )


def _wire_drive(monkeypatch: pytest.MonkeyPatch, root: Path, repo: object) -> None:
    """Point ``_drive``'s discovery at the toy instance and its fake."""
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _root: repo
    )
    monkeypatch.setattr("livery.extensions.workflow._update_driver.BOUNDED_WAIT", 0.05)
    monkeypatch.setattr("livery.extensions.workflow._update_driver.WAIT_POLL", 0.01)
    # The fake's PRs are authored by its own user; the identity the
    # engine would look up belongs to the real forge, not this rig.
    monkeypatch.setattr(
        "livery.extensions.workflow._workflow_engine._forge_user",
        lambda _repo: "fake-user",
    )


def _open_release(fake: FakeForge, root: Path) -> None:
    """A live release on the fake: branch pushed, PR open, unsettled."""
    git.create_branch(root, "workflow/release/forge")
    (root / "r.txt").write_text("r\n")
    git.commit_all(root, "feat: r")
    subprocess.run(
        ["git", "push", "origin", "workflow/release/forge"],
        cwd=root,
        capture_output=True,
        check=True,
    )
    fake.push("willemkokke", "livery", "workflow/release/forge")
    fake.repository("willemkokke", "livery").pr.open(
        "workflow/release/forge", "main", "feat: r"
    )
    git.switch(root, "main")


def _finish_release(fake: FakeForge, root: Path) -> None:
    """The release completes: merged, receipt tagged, branches gone."""
    repo = fake.repository("willemkokke", "livery")
    live = repo.pr.get(1)
    assert live is not None
    fake.settle("willemkokke", "livery", live.head_sha)
    repo.pr.merge_now(1, title="feat: r")
    fake.create_tag("willemkokke", "livery", "packages/forge/v9.9.9")
    # In production the forge IS origin; mirror its branch deletion.
    subprocess.run(
        ["git", "push", "origin", ":workflow/release/forge"],
        cwd=root,
        capture_output=True,
        check=True,
    )


def test_a_current_instance_updates_to_nothing(
    seeds: Seeds,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = seeds("update", _build) / "ws"
    fake, root = _fake_pair(monkeypatch, root)
    driver = UpdateDriver(root, "dependencies", armed=False)
    run_workflow(
        driver, fake.repository("willemkokke", "livery"), root, current_user="fake-user"
    )
    out = capsys.readouterr().out
    assert "nothing to submit" in out, _committed(root, out)
    assert git.current_branch(root) == "main"  # the empty branch was tidied


def _committed(root: Path, out: str) -> str:
    """What an update that should have been empty committed: its output and diff."""
    diff = subprocess.run(
        ["git", "diff", "main", "origin/workflow/update/dependencies"],
        cwd=root,
        capture_output=True,
        text=True,
    )
    return f"{out}\n{diff.stdout}{diff.stderr}"


def test_the_driver_refuses_a_feature_branch_and_a_dirty_tree(
    seeds: Seeds,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = seeds("update", _build) / "ws"
    fake, root = _fake_pair(monkeypatch, root)
    git.create_branch(root, "feat/elsewhere")
    driver = UpdateDriver(root, "dependencies", armed=False)
    with pytest.raises(_FAILURES) as caught:
        run_workflow(
            driver,
            fake.repository("willemkokke", "livery"),
            root,
            current_user="fake-user",
        )
    assert "workflow/update/dependencies" in str(caught.value)
    _git(root, "checkout", "main")
    (root / "stray.txt").write_text("dirty\n")
    with pytest.raises(_FAILURES) as caught:
        run_workflow(
            driver,
            fake.repository("willemkokke", "livery"),
            root,
            current_user="fake-user",
        )
    assert "uncommitted" in str(caught.value)


def test_a_changed_instance_submits_through_the_engine(
    seeds: Seeds,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = seeds("update", _build) / "ws"
    # Drift one rendered file; the update re-renders and submits.
    # A file the update writes back: the composed tasks.py, removed.
    (root / "tasks.py").unlink()
    _git(root, "commit", "-am", "chore: drift")
    _git(root, "push", "origin", "main")
    fake, root = _fake_pair(monkeypatch, root)
    driver = UpdateDriver(root, "dependencies", armed=True)
    run_workflow(
        driver, fake.repository("willemkokke", "livery"), root, current_user="fake-user"
    )
    pr = fake.repository("willemkokke", "livery").pr.get(1)
    assert pr is not None and pr.merged
    assert pr.title == "chore: update dependencies"


def test_a_killed_update_resumes_without_redoing_the_work(
    seeds: Seeds,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = seeds("update", _build) / "ws"
    # A file the update writes back: the composed tasks.py, removed.
    (root / "tasks.py").unlink()
    _git(root, "commit", "-am", "chore: drift")
    _git(root, "push", "origin", "main")
    fake, root = _fake_pair(monkeypatch, root)
    # The kill: prepare commits, then the process dies before submit.
    dead = UpdateDriver(root, "dependencies", armed=False)
    submission = dead.prepare()
    assert submission is not None  # committed, never submitted
    # The re-run resumes: the work function must not run again.
    reworked: list[str] = []

    def _tracked_work(self: UpdateDriver) -> list[str]:
        reworked.append("ran")
        return []

    monkeypatch.setattr(UpdateDriver, "_work", _tracked_work)
    again = UpdateDriver(root, "dependencies", armed=False)
    run_workflow(
        again, fake.repository("willemkokke", "livery"), root, current_user="fake-user"
    )
    assert reworked == []
    assert "resuming the committed update" in capsys.readouterr().out
    assert fake.repository("willemkokke", "livery").pr.get(1) is not None


def test_foreign_commits_on_the_update_branch_stop_with_options(
    seeds: Seeds,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = seeds("update", _build) / "ws"
    _fake, root = _fake_pair(monkeypatch, root)
    git.create_branch(root, "workflow/update/dependencies")
    (root / "hand.txt").write_text("hand-made\n")
    git.commit_all(root, "feat: someone's own work")
    driver = UpdateDriver(root, "dependencies", armed=False)
    with pytest.raises(_FAILURES) as caught:
        driver.prepare()
    message = str(caught.value)
    assert "someone's own work" in message
    assert "fm submit" in message and "workflow.abort" in message


def test_named_dependencies_route_siblings_to_floors_only(
    seeds: Seeds, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    root = seeds("update", _build) / "ws"
    _fake, root = _fake_pair(monkeypatch, root)
    invoked: list[tuple[str, ...]] = []
    floors: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_uv",
        lambda *args, root: invoked.append(args),
    )
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.discover_packages",
        lambda _root: (SimpleNamespace(name="livery-forge"),),
    )

    def _floors(_root: Path, *, only: tuple[str, ...] = ()) -> list[str]:
        floors.append(only)
        return []

    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.bump_floors", _floors
    )
    driver = UpdateDriver(
        root, "dependencies", armed=False, names=("requests", "livery-forge")
    )
    git.create_branch(root, driver.branch)
    driver._work()
    # The external name moves through the lock; the sibling never
    # reaches it (the lock cannot move a source-resolved member), and
    # only the named floor moves.
    assert ("lock", "--upgrade-package", "requests") in invoked
    assert all("livery-forge" not in call for call in invoked)
    assert ("lock", "--upgrade") not in invoked
    assert floors == [("livery-forge",)]


def test_the_parked_update_waits_and_the_bounded_wait_parks(
    seeds: Seeds,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = seeds("update", _build) / "ws"
    fake, root = _fake_pair(monkeypatch, root)
    repo = fake.repository("willemkokke", "livery")
    _open_release(fake, root)
    # Non-interactive bounded wait: parks with the teaching, True never.
    cleared = wait_for_releases(repo, root, interactive=False, timeout=0.05, poll=0.01)
    out = capsys.readouterr().out
    assert cleared is False
    assert "Release(s) in progress: release/forge" in out
    assert "finished automatically" in out and "Ctrl-C is safe" in out
    # The release completes (merge it); the wait clears.
    _finish_release(fake, root)
    assert wait_for_releases(repo, root, interactive=False, timeout=1, poll=0.01)


def test_a_red_gate_stops_before_the_commit_with_the_resume_teaching(
    seeds: Seeds, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    root = seeds("update", _build) / "ws"
    _fake, root = _fake_pair(monkeypatch, root)
    # A file the update writes back: the composed tasks.py, removed.
    (root / "tasks.py").unlink()
    _git(root, "commit", "-am", "chore: drift")
    _git(root, "push", "origin", "main")
    # The real run_gate over a stub `uv run fm check`: exit 1 is the
    # verdict. A real one would build the workspace's venv and run its
    # gate; the sync before it is its neighbour's subject.
    red = SimpleNamespace(code=1, stdout="red\n", stderr="")
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.tools",
        SimpleNamespace(uv=SimpleNamespace(opts=lambda **_k: lambda *_a: red)),
    )
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_gate", _REAL_GATE
    )
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_uv", lambda *args, root: None
    )
    driver = UpdateDriver(root, "dependencies", armed=False)
    with pytest.raises(_FAILURES) as caught:
        driver.prepare()
    message = str(caught.value)
    assert "gate is red" in message and "resume" in message
    # Nothing was committed: the changes wait on the branch.
    assert git.current_branch(root) == "workflow/update/dependencies"
    assert git.subjects_ahead(root, "main") == []
    assert not git.is_clean(root)


def test_sync_and_the_gate_run_between_the_work_and_the_commit(
    seeds: Seeds, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = seeds("update", _build) / "ws"
    _fake, root = _fake_pair(monkeypatch, root)
    # A file the update writes back: the composed tasks.py, removed.
    (root / "tasks.py").unlink()
    _git(root, "commit", "-am", "chore: drift")
    _git(root, "push", "origin", "main")
    events: list[str] = []
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_uv",
        lambda *args, root: events.append(args[0]),
    )

    def _gate_ok(root: Path, *, allow_red: bool = False) -> GateResult:
        del root, allow_red
        events.append("gate")
        return GateResult(ok=True, code=0)

    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_gate",
        _gate_ok,
    )
    driver = UpdateDriver(root, "dependencies", armed=False)
    submission = driver.prepare()
    assert submission is not None
    # The lock moves, the environment installs it, the composed files
    # are written from it, and the gate judges the result.
    assert events == ["lock", "sync", "gate"]
    assert git.subjects_ahead(root, "main") == ["chore: update dependencies"]


def test_apply_project_runs_in_fresh_venv_subprocess_not_in_process(
    seeds: Seeds, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Composing after uv sync runs in the synced venv, not the old interpreter."""
    from types import SimpleNamespace

    root = seeds("update", _build) / "ws"
    _fake, root = _fake_pair(monkeypatch, root)
    (root / "tasks.py").unlink()
    _git(root, "commit", "-am", "chore: drift")
    _git(root, "push", "origin", "main")

    calls: list[tuple[Path, tuple[str, ...]]] = []

    def _fake_uv_opts(*, cwd: Path, **_kwargs: object) -> object:
        def _run(*args: str) -> SimpleNamespace:
            calls.append((cwd, args))
            out_path = Path(args[-1])
            (cwd / "tasks.py").write_text("# regenerated by new venv\n")
            out_path.write_text(json.dumps(["tasks.py"]), encoding="utf-8")
            return SimpleNamespace(code=0, stdout="", stderr="")

        return _run

    def _boom(_root: Path) -> list[str]:
        raise AssertionError("in-process apply_project must not be called")

    monkeypatch.setattr("livery.workshop._templates.apply_project", _boom)
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.tools",
        SimpleNamespace(uv=SimpleNamespace(opts=_fake_uv_opts)),
    )
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_apply_project",
        _REAL_APPLY_PROJECT,
    )

    driver = UpdateDriver(root, "dependencies", armed=False)
    submission = driver.prepare()
    assert submission is not None
    assert len(calls) == 1
    cwd, args = calls[0]
    assert cwd == root
    assert args[:4] == ("run", "--no-sync", "python", "-c")
    assert "import livery.workshop._mount" in args[4]
    assert "write_lock(root)" in args[4]
    assert "apply_project(root)" in args[4]
    assert "composed: tasks.py" in submission.body


def test_apply_project_script_mounts_extensions_and_imports_write_lock_unmocked(
    tmp_path: Path,
) -> None:
    """Execute _APPLY_PROJECT_SCRIPT for real so mount/import bugs cannot hide."""
    import sys

    from livery.extensions.workflow._update_driver import _APPLY_PROJECT_SCRIPT

    skip_unless_installed("ruff")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["ruff"]\n[toolroom]\nindex = ""\n',
        encoding="utf-8",
    )
    (ws / "toolroom.lock").write_text('hosts = ["linux"]\n', encoding="utf-8")
    out = tmp_path / "composed.json"
    proc = subprocess.run(
        [sys.executable, "-c", _APPLY_PROJECT_SCRIPT, str(out)],
        cwd=ws,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert (ws / "ruff.toml").is_file()
    changed: list[str] = json.loads(out.read_text(encoding="utf-8"))
    assert "ruff.toml" in changed


def test_apply_project_subprocess_failure_raises_with_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    red = SimpleNamespace(code=1, stdout="out\n", stderr="QueryError: boom\n")
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.tools",
        SimpleNamespace(uv=SimpleNamespace(opts=lambda **_k: lambda *_a: red)),
    )
    with pytest.raises(_FAILURES) as caught:
        _REAL_APPLY_PROJECT(tmp_path)
    message = str(caught.value)
    assert "composing files from the updated toolchain failed" in message
    assert "QueryError: boom" in message


def test_the_reexec_guard_prevents_a_loop(
    seeds: Seeds, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = seeds("update", _build) / "ws"
    _fake, root = _fake_pair(monkeypatch, root)
    # A file the update writes back: the composed tasks.py, removed.
    (root / "tasks.py").unlink()
    _git(root, "commit", "-am", "chore: drift")
    _git(root, "push", "origin", "main")
    versions = iter(("0.0.1", "0.0.2"))
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver._locked_workshop",
        lambda _root: next(versions),
    )
    spawned: list[list[str]] = []

    def _no_spawn(command: list[str], _root: Path, _env: dict[str, str]) -> int:
        spawned.append(command)
        return 0

    monkeypatch.setattr("livery.extensions.workflow._update_driver._spawn", _no_spawn)
    # The guard: inside the re-executed child, never spawn again.
    monkeypatch.setenv("WORKSHOP_UPDATE_REEXEC", "1")
    driver = UpdateDriver(root, "dependencies", armed=False)
    assert driver.prepare() is not None
    assert spawned == []


def test_an_update_moving_the_workshop_finishes_in_a_fresh_interpreter(
    seeds: Seeds, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = seeds("update", _build) / "ws"
    _fake, root = _fake_pair(monkeypatch, root)
    # A file the update writes back: the composed tasks.py, removed.
    (root / "tasks.py").unlink()
    _git(root, "commit", "-am", "chore: drift")
    _git(root, "push", "origin", "main")
    versions = iter(("0.0.1", "0.0.2"))
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver._locked_workshop",
        lambda _root: next(versions),
    )
    spawned: list[tuple[list[str], str]] = []

    def _record(command: list[str], _root: Path, env: dict[str, str]) -> int:
        spawned.append((command, env.get("WORKSHOP_UPDATE_REEXEC", "")))
        return 7

    monkeypatch.setattr("livery.extensions.workflow._update_driver._spawn", _record)
    monkeypatch.delenv("WORKSHOP_UPDATE_REEXEC", raising=False)
    driver = UpdateDriver(root, "dependencies", armed=True)
    with pytest.raises(SystemExit) as caught:
        driver.prepare()
    assert caught.value.code == 7  # the child's verdict is the verdict
    command, flag = spawned[0]
    assert command == ["uv", "run", "fm", "workflow.update", "--armed"]
    assert flag == "1"


def test_workflow_update_cli_scopes_named_targets_and_retires_old_verbs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`workflow.update foo` scopes to `foo`; retired wrappers are absent."""
    from livery.extensions.workflow import _release, _update_driver
    from livery.extensions.workflow._workflow_tasks import workflow
    from livery.footman import Group
    from livery.footman.testing import Runner

    seen: list[tuple[str, bool, tuple[str, ...]]] = []

    def _fake_drive(
        flavor: str,
        *,
        armed: bool,
        names: tuple[str, ...] = (),
    ) -> None:
        seen.append((flavor, armed, names))

    monkeypatch.setattr(_update_driver, "_drive", _fake_drive)

    tree = Group("root")
    tree.groups["workflow"] = workflow
    tree.groups["release"] = _release.release

    res = Runner().invoke("workflow.update foo --armed", tasks=tree, cwd=tmp_path)
    assert res.ok, res.stderr
    assert seen == [("dependencies", True, ("foo",))]

    retired_update = Runner().invoke(
        "workflow.update.dependencies foo", tasks=tree, cwd=tmp_path
    )
    assert not retired_update.ok
    assert "prepare" not in _release.release.tasks
    assert "check-tag" not in _release.release.tasks
    assert "verify" in _release.release.tasks
    assert "driver" in _release.release.tasks


def test_a_non_interactive_drive_parks_at_exit_zero_with_the_prose(
    seeds: Seeds,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.extensions.workflow._update_driver import _drive

    root = seeds("update", _build) / "ws"
    fake, root = _fake_pair(monkeypatch, root)
    repo = fake.repository("willemkokke", "livery")
    _wire_drive(monkeypatch, root, repo)
    _open_release(fake, root)
    # A file the update writes back: the composed tasks.py, removed.
    (root / "tasks.py").unlink()
    _git(root, "commit", "-am", "chore: drift")
    _git(root, "push", "origin", "main")
    _drive("dependencies", armed=True)  # returns, no SystemExit: exit 0
    out = capsys.readouterr().out
    assert "submitting unarmed" in out
    assert "still parked" in out
    parked = repo.pr.get(2)
    assert parked is not None and not parked.merged


def test_one_invocation_parks_waits_refreshes_floors_and_arms_to_merged(
    seeds: Seeds,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import livery.extensions.workflow._update_driver as ud

    root = seeds("update", _build) / "ws"
    fake, root = _fake_pair(monkeypatch, root)
    repo = fake.repository("willemkokke", "livery")
    _wire_drive(monkeypatch, root, repo)
    _open_release(fake, root)
    # A file the update writes back: the composed tasks.py, removed.
    (root / "tasks.py").unlink()
    _git(root, "commit", "-am", "chore: drift")
    _git(root, "push", "origin", "main")
    released = {"done": False}

    def _floors(_root: Path, *, only: tuple[str, ...] = ()) -> list[str]:
        # Before the release lands there is nothing to raise; after it,
        # the fresh floor is a real tree change the re-run must commit.
        if not released["done"]:
            return []
        (root / "floors.md").write_text("forge floor -> 9.9.9\n")
        return ["packages/x: floor on packages/forge -> 9.9.9"]

    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.bump_floors", _floors
    )
    real_wait = ud.wait_for_releases

    def _finishing_wait(
        repo: Repository,
        root: Path,
        *,
        interactive: bool,
        timeout: float = 1.0,
        poll: float = 0.01,
    ) -> bool:
        _finish_release(fake, root)
        released["done"] = True
        return real_wait(
            repo, root, interactive=interactive, timeout=timeout, poll=poll
        )

    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.wait_for_releases", _finishing_wait
    )
    ud._drive("dependencies", armed=True)
    out = capsys.readouterr().out
    # The parked submit names the release; the wait's own announcement
    # is asserted in the bounded-wait test, where a release is live
    # when the wait starts.
    assert "Release release/forge is in flight: submitting unarmed" in out
    parked = repo.pr.get(2)
    assert parked is not None and parked.merged
    # The fresh floor landed as a second commit on the update branch
    # before the arm. (The fake's squash never reaches the real
    # origin, so the branch is where the refresh is observable; the
    # act dropped its local copy, so origin's copy is read.)
    log = subprocess.run(
        ["git", "log", "--format=%s", "--stat", "origin/workflow/update/dependencies"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "floors.md" in log
    assert log.count("chore: update dependencies") == 2


def test_a_rerun_after_the_wait_was_killed_resumes_from_parked(
    seeds: Seeds, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.workflow._update_driver import _drive

    root = seeds("update", _build) / "ws"
    fake, root = _fake_pair(monkeypatch, root)
    repo = fake.repository("willemkokke", "livery")
    _wire_drive(monkeypatch, root, repo)
    _open_release(fake, root)
    # A file the update writes back: the composed tasks.py, removed.
    (root / "tasks.py").unlink()
    _git(root, "commit", "-am", "chore: drift")
    _git(root, "push", "origin", "main")
    # First invocation parks (bounded wait, then exit 0): the kill.
    _drive("dependencies", armed=True)
    parked = repo.pr.get(2)
    assert parked is not None and not parked.merged
    # The release finishes while nothing is running; the re-run
    # resumes from parked and completes.
    _finish_release(fake, root)
    _drive("dependencies", armed=True)
    resumed = repo.pr.get(2)
    assert resumed is not None and resumed.merged


def test_the_arming_ladder_names_its_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("WORKSHOP_AUTOMERGE", raising=False)
    assert "this invocation" in arming_reason(armed=True, flag_given=True)
    assert "--no-armed" in arming_reason(armed=False, flag_given=True)
    assert "nothing configured" in arming_reason(armed=False, flag_given=False)
    (tmp_path / "workshop.toml").write_text("[ci]\nautomerge = true\n")
    assert "committed repo policy" in arming_reason(armed=True, flag_given=False)
    assert ci_automerge() is True
    monkeypatch.setenv("WORKSHOP_AUTOMERGE", "1")
    assert "standing preference" in arming_reason(armed=True, flag_given=False)


def test_new_package_renders_and_wires(
    seeds: Seeds, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("python")
    root = seeds("update", _build) / "ws"
    monkeypatch.chdir(root)

    from types import SimpleNamespace

    monkeypatch.setattr(
        "livery.workshop._uv.tools",
        SimpleNamespace(
            uv=SimpleNamespace(
                opts=lambda **_k: (
                    lambda *_a: SimpleNamespace(code=0, stdout="", stderr="")
                )
            )
        ),
    )
    monkeypatch.setattr(
        "livery.workshop._tool_tasks.sync_tools", lambda root, **kwargs: None
    )
    wired_here(monkeypatch, root)
    # The template needs python, which the root lists before the
    # creation: a creation installs nothing.
    contract = root / "workshop.toml"
    contract.write_text(
        contract.read_text().replace("extensions = []", 'extensions = ["python"]')
    )
    create = template_verb(root, "python-library")
    with pytest.raises(_FAILURES):
        create("Bad Name")
    create("scratch")
    assert (root / "packages" / "scratch" / "pyproject.toml").is_file()
    assert not (root / "packages" / "scratch" / "workshop.toml").exists()
    assert "livery-scratch" in (root / "pyproject.toml").read_text()
    assert '"packages/scratch"' in (root / "pyproject.toml").read_text()
    with pytest.raises(_FAILURES):
        create("scratch")  # already exists


def test_update_returns_cleanly_when_gate_fix_restores_clean_tree(
    seeds: Seeds,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If check --fix restores the working tree to match HEAD, prepare exits cleanly."""
    import livery.extensions.workflow._update_driver as ud

    root = seeds("update", _build) / "ws"
    _fake, root = _fake_pair(monkeypatch, root)

    def _dirty_work(_self: UpdateDriver) -> list[str]:
        (root / "tasks.py").write_text("# transient edit\n", encoding="utf-8")
        return ["lock: upgraded every dependency"]

    monkeypatch.setattr(UpdateDriver, "_work", _dirty_work)
    monkeypatch.setattr(ud, "run_uv", lambda *_a, **_kw: None)
    monkeypatch.setattr(ud, "run_apply_project", lambda _r: [])

    def _checkout_gate(r: Path, *, allow_red: bool = False) -> GateResult:
        del allow_red
        git.run(r, "checkout", "--", "tasks.py")
        return GateResult(ok=True, code=0)

    monkeypatch.setattr(ud, "run_gate", _checkout_gate)

    driver = UpdateDriver(root, "dependencies", armed=True)
    assert driver.prepare() is None
    assert git.current_branch(root) == "main"
    assert not git.local_branch_exists(root, driver.branch)


def test_update_driver_cascades_to_workspace_locks(
    seeds: Seeds,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`UpdateDriver._work` cascades bare and named updates to `WORKSPACE_LOCKS`."""
    import livery.extensions.workflow._update_driver as ud
    from livery.workshop import WORKSPACE_LOCKS
    from livery.workshop._queries import WorkspaceLock

    root = seeds("update", _build) / "ws"
    calls: list[tuple[str, ...]] = []

    def _fake_update(_r: Path, names: tuple[str, ...]) -> list[str]:
        calls.append(names)
        return [f"custom: {names}"]

    fake_lock = WorkspaceLock(
        lock_file="Custom.lock",
        manifest_name="Custom.toml",
        write=lambda *_a, **_k: None,
        stale=lambda _r: [],
        affected=lambda *_a: set(),
        update=_fake_update,
    )
    monkeypatch.setattr(
        "livery.workshop.answer",
        lambda _r, query: (fake_lock,) if query is WORKSPACE_LOCKS else (),
    )
    monkeypatch.setattr(ud, "bump_floors", lambda *_a, **_k: [])

    bare = UpdateDriver(root, "dependencies", armed=False)
    assert "custom: ()" in bare._work()
    named = UpdateDriver(root, "foo", armed=False, names=("foo",))
    assert "custom: ('foo',)" in named._work()
    assert calls == [(), ("foo",)]


def test_run_gate_scrubs_workshop_trigger_and_returns_structured_red_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_gate drops WORKSHOP_TRIGGER and returns GateResult when allow_red=True."""
    from types import SimpleNamespace

    seen_envs: list[dict[str, str]] = []

    def _fake_opts(*, cwd: Path, env: dict[str, str], **_kw: object) -> object:
        del cwd
        seen_envs.append(dict(env))

        def _run(*_args: str) -> SimpleNamespace:
            return SimpleNamespace(
                code=1,
                stdout="ok   lint\nFAIL drift.check (1.2s)\n",
                stderr="error: boom\n",
            )

        return _run

    monkeypatch.setenv("WORKSHOP_TRIGGER", "maintenance")
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.tools",
        SimpleNamespace(uv=SimpleNamespace(opts=_fake_opts)),
    )
    verdict = _REAL_GATE(tmp_path, allow_red=True)
    assert "WORKSHOP_TRIGGER" not in seen_envs[0]
    assert seen_envs[0]["LIVERY_ALLOW_CI_FIX"] == "1"
    assert verdict.ok is False
    assert verdict.code == 1
    assert verdict.summary == ("FAIL drift.check (1.2s)", "error: boom")
    assert "drift.check" in verdict.tail

    # Green exit returns GateResult(ok=True, code=0).
    ok_res = SimpleNamespace(code=0, stdout="ok check\n", stderr="")
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.tools",
        SimpleNamespace(uv=SimpleNamespace(opts=lambda **_k: lambda *_a: ok_res)),
    )
    assert _REAL_GATE(tmp_path, allow_red=True) == GateResult(ok=True, code=0)


def test_allow_red_pr_commits_report_submits_unarmed_and_preserves_across_reexec(
    seeds: Seeds,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """allow_red_pr commits failures, disarms PR, and survives resume/reexec."""
    root = seeds("update", _build) / "ws"
    (root / "tasks.py").unlink()
    _git(root, "commit", "-am", "chore: drift")
    _git(root, "push", "origin", "main")
    fake, root = _fake_pair(monkeypatch, root)
    repo = fake.repository("willemkokke", "livery")

    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_gate",
        lambda _r, *, allow_red=False: (
            GateResult(
                ok=False,
                code=1,
                summary=("FAIL test.pytest",),
                tail="FAIL test.pytest\nAssertionError",
            )
            if allow_red
            else (_ for _ in ()).throw(AssertionError("expected allow_red=True"))
        ),
    )
    # 1. Verify _reexec propagates WORKSHOP_UPDATE_ALLOW_RED=1.
    versions = iter(("0.0.1", "0.0.2"))
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver._locked_workshop",
        lambda _root: next(versions),
    )
    seen_reexec_env: list[dict[str, str]] = []

    def _capture_spawn(_cmd: list[str], _r: Path, env: dict[str, str]) -> int:
        seen_reexec_env.append(dict(env))
        return 0

    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver._spawn", _capture_spawn
    )
    monkeypatch.delenv("WORKSHOP_UPDATE_REEXEC", raising=False)
    monkeypatch.delenv("WORKSHOP_UPDATE_ALLOW_RED", raising=False)
    driver = UpdateDriver(root, "dependencies", armed=True, allow_red_pr=True)
    with pytest.raises(SystemExit) as caught:
        driver.prepare()
    assert caught.value.code == 0
    assert seen_reexec_env[0]["WORKSHOP_UPDATE_ALLOW_RED"] == "1"

    # 2. Resume with WORKSHOP_UPDATE_ALLOW_RED=1 submits unarmed (gate_ok=False).
    monkeypatch.setenv("WORKSHOP_UPDATE_ALLOW_RED", "1")
    resumed = UpdateDriver(root, "dependencies", armed=True)
    run_workflow(resumed, repo, root, current_user="fake-user")
    out = capsys.readouterr().out
    assert "submitting unarmed with failure report" in out
    pr = repo.pr.get(1)
    assert pr is not None
    assert "FAIL test.pytest" in pr.body
    assert GATE_FAILED_TRAILER in pr.body
    assert not repo.pr.is_armed(1)

    # 3. Clean refresh with no new edits preserves the failure report & gate_ok=False.
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver._locked_workshop",
        lambda _root: "0.0.2",
    )
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_apply_project", lambda _r: []
    )
    monkeypatch.setattr(UpdateDriver, "_work", lambda _self: [])
    refreshed = UpdateDriver(
        root, "dependencies", armed=True, refresh=True, allow_red_pr=True
    )
    sub = refreshed.prepare()
    assert sub is not None
    assert sub.gate_ok is False
    assert GATE_FAILED_TRAILER in sub.body


def test_refresh_update_driver_resets_behind_branch_and_marks_obsolete(
    seeds: Seeds,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """refresh=True resets a behind update branch and marks it obsolete if clean."""
    root = seeds("update", _build) / "ws"
    _fake_pair(monkeypatch, root)

    # Create an update branch with a stale chore commit.
    _git(root, "checkout", "-b", "workflow/update/dependencies")
    (root / "stale.txt").write_text("old\n", encoding="utf-8")
    _git(root, "add", "stale.txt")
    _git(root, "commit", "-m", "chore: update dependencies")
    # Advance origin/main so the update branch is behind main.
    _git(root, "checkout", "main")
    (root / "main.txt").write_text("new\n", encoding="utf-8")
    _git(root, "add", "main.txt")
    _git(root, "commit", "-m", "feat: advance main")
    _git(root, "push", "origin", "main")

    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_uv", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_apply_project", lambda _r: []
    )
    monkeypatch.setattr(UpdateDriver, "_work", lambda _self: [])
    driver = UpdateDriver(root, "dependencies", armed=True, refresh=True)
    result = driver.prepare()
    assert result is None
    assert driver.rebased is True
    assert driver.obsolete is True
    assert git.current_branch(root) == "main"
    assert not (root / "stale.txt").exists()


def test_prepare_skips_relock_when_pyproject_is_unchanged(
    seeds: Seeds, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unchanged pyproject.toml after compose runs a single sync and compose pass."""
    root = seeds("update", _build) / "ws"
    _fake, root = _fake_pair(monkeypatch, root)
    (root / "tasks.py").unlink()
    _git(root, "commit", "-am", "chore: drift")
    _git(root, "push", "origin", "main")

    events: list[tuple[str, ...]] = []

    def _fake_uv(*args: str, root: Path) -> None:
        assert root == ws
        events.append(args)

    def _fake_apply(target: Path) -> list[str]:
        assert target == ws
        events.append(("apply",))
        (target / "tasks.py").write_text("# composed\n", encoding="utf-8")
        return ["tasks.py"]

    def _fake_gate(target: Path, *, allow_red: bool = False) -> GateResult:
        del allow_red
        assert target == ws
        events.append(("gate",))
        return GateResult(ok=True, code=0)

    ws = root
    monkeypatch.setattr("livery.extensions.workflow._update_driver.run_uv", _fake_uv)
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_apply_project", _fake_apply
    )
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_gate", _fake_gate
    )

    driver = UpdateDriver(root, "dependencies", armed=False)
    submission = driver.prepare()
    assert submission is not None
    assert events == [("lock", "--upgrade"), ("sync",), ("apply",), ("gate",)]
    assert submission.body.splitlines().count("- composed: tasks.py") == 1


def test_prepare_relocks_resyncs_and_recomposes_when_pyproject_changes(
    seeds: Seeds, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rewritten pyproject.toml triggers one re-lock, re-sync, and re-compose."""
    root = seeds("update", _build) / "ws"
    _fake, root = _fake_pair(monkeypatch, root)
    pyproject = root / "pyproject.toml"
    original_pyproject = pyproject.read_text(encoding="utf-8")

    events: list[tuple[str, ...]] = []
    apply_calls = 0

    def _fake_uv(*args: str, root: Path) -> None:
        assert root == ws
        events.append(args)

    def _fake_apply(target: Path) -> list[str]:
        nonlocal apply_calls
        assert target == ws
        apply_calls += 1
        events.append(("apply", str(apply_calls)))
        if apply_calls == 1:
            (target / "pyproject.toml").write_text(
                original_pyproject + "\n# migrated\n", encoding="utf-8"
            )
            return ["pyproject.toml", "tasks.py"]
        return ["tasks.py", "uv.lock"]

    def _fake_gate(target: Path, *, allow_red: bool = False) -> GateResult:
        del allow_red
        assert target == ws
        events.append(("gate",))
        return GateResult(ok=True, code=0)

    ws = root
    monkeypatch.setattr("livery.extensions.workflow._update_driver.run_uv", _fake_uv)
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_apply_project", _fake_apply
    )
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_gate", _fake_gate
    )

    driver = UpdateDriver(root, "dependencies", armed=False)
    submission = driver.prepare()
    assert submission is not None
    assert events == [
        ("lock", "--upgrade"),
        ("sync",),
        ("apply", "1"),
        ("lock",),
        ("sync",),
        ("apply", "2"),
        ("gate",),
    ]
    composed_lines = [
        line for line in submission.body.splitlines() if line.startswith("- composed: ")
    ]
    assert composed_lines == [
        "- composed: pyproject.toml",
        "- composed: tasks.py",
        "- composed: uv.lock",
    ]


def test_update_driver_forwards_probed_exclude_newer_args(
    seeds: Seeds,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``UpdateDriver`` passes probed glob allow flags to lock and initial sync."""
    from livery.extensions.workflow._update_driver import UpdateDriver

    root = seeds("update", _build) / "ws"
    events: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        "livery.workshop.probe_upgrade_exclude_newer_args",
        lambda _root, *, packages=(): (
            "--exclude-newer-package",
            "livery-new=false",
        ),
    )
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_uv",
        lambda *args, root: events.append(args),
    )
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_apply_project",
        lambda _root: [],
    )
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_gate",
        lambda _root, *, allow_red=False: GateResult(ok=True, code=0),
    )
    driver = UpdateDriver(root, "dependencies", armed=False)
    driver.prepare()
    assert events == [
        ("lock", "--upgrade", "--exclude-newer-package", "livery-new=false"),
        ("sync", "--exclude-newer-package", "livery-new=false"),
    ]
    events.clear()
    named = UpdateDriver(root, "foo", armed=False, names=("foo",))
    named.prepare()
    assert events == [
        (
            "lock",
            "--upgrade-package",
            "foo",
            "--exclude-newer-package",
            "livery-new=false",
        ),
        ("sync", "--exclude-newer-package", "livery-new=false"),
    ]


def test_locked_workshop_parses_registry_livery_packages(tmp_path: Path) -> None:
    """``_locked_workshop`` reads ``[[package]]`` entries, never dep arrays."""
    from livery.extensions.workflow._update_driver import _locked_workshop

    assert _locked_workshop(tmp_path) == ""

    lock = tmp_path / "uv.lock"
    lock.write_text("bad = [\n", encoding="utf-8")
    assert _locked_workshop(tmp_path) == ""

    lock.write_text(
        '[[package]]\nname = "pytest"\nversion = "9.0.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n\n'
        '[[package]]\nname = "livery-workshop"\nversion = "0.23.2"\n'
        'source = { editable = "." }\n',
        encoding="utf-8",
    )
    assert _locked_workshop(tmp_path) == ""

    lock.write_text(
        '[[package]]\nname = "livery-extensions-basedpyright"\nversion = "0.1.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        'dependencies = [{ name = "livery-workshop" }]\n\n'
        '[[package]]\nname = "livery-extensions-workflow"\nversion = "0.7.5"\n'
        'source = { registry = "https://pypi.org/simple" }\n\n'
        '[[package]]\nname = "livery-workshop"\nversion = "0.23.2"\n'
        'source = { registry = "https://pypi.org/simple" }\n',
        encoding="utf-8",
    )
    before = _locked_workshop(tmp_path)
    assert before == (
        "livery-extensions-basedpyright==0.1.0,"
        "livery-extensions-workflow==0.7.5,"
        "livery-workshop==0.23.2"
    )
    lock.write_text(lock.read_text("utf-8").replace("0.7.5", "0.7.6"), encoding="utf-8")
    assert _locked_workshop(tmp_path) != before
    lock.write_text(
        lock.read_text("utf-8").replace("0.7.6", "0.7.5").replace("0.23.2", "0.23.3"),
        encoding="utf-8",
    )
    assert _locked_workshop(tmp_path) != before
