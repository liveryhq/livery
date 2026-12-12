"""Base branch-only ``start``, worktrees, shell plans, and issue-less workspaces."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace

import pytest

from livery import git
from livery.extensions.workflow._start import (
    _launch_agent,
    _open_work,
    _provision,
    start,
    start_context,
    worktree_home,
)
from livery.footman import Failed
from livery.forge.testing import FakeForge
from livery.workshop import _stack
from livery.workshop._shell import default_kind, shell_launch_plan, shell_prepare
from workshop_seeds import Seeds, _seed_home, seed_copier  # noqa: F401

_FAILURES = (SystemExit, Failed)

ROOT = Path(__file__).resolve().parents[3]


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)


def _instance(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "--initial-branch=main")
    root = tmp_path / "ws"
    _git(tmp_path, "clone", str(origin), "ws")
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[forge]\nkind = "github"\nowner = "willemkokke"\n',
        encoding="utf-8",
    )
    (root / "seed.txt").write_text("s\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: seed")
    _git(root, "push", "-u", "origin", "main")
    return root


@pytest.fixture()
def rig(
    seeds: Seeds, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, FakeForge]:
    root = seeds("start-base", _instance) / "ws"
    fake = FakeForge()
    fake.create_repo("willemkokke", "livery", private=True, description="t")
    repo = fake.repository("willemkokke", "livery")
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _root: repo
    )
    monkeypatch.setattr("livery.footman.data_dir", lambda: tmp_path / "home")
    monkeypatch.chdir(root)
    return root, fake


def _quiet_provision(monkeypatch: pytest.MonkeyPatch) -> None:
    import livery.toolroom.tools as toolroom

    monkeypatch.setattr(
        "livery.extensions.workflow._start.tools",
        SimpleNamespace(
            uv=SimpleNamespace(
                opts=lambda **_k: (
                    lambda *_a: SimpleNamespace(code=0, stdout="", stderr="")
                )
            ),
            code=toolroom.code,
            ToolError=toolroom.ToolError,
        ),
    )
    monkeypatch.setattr(
        "livery.extensions.workflow._sweep.sweep_worktrees", lambda home, **_k: []
    )


def _head(tree: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tree,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _branch_with_work(
    rig: tuple[Path, FakeForge], branch: str, *, merged: bool
) -> tuple[str, str]:
    root, fake = rig
    repo = fake.repository("willemkokke", "livery")
    git.create_branch(root, branch)
    (root / "w.txt").write_text("w\n", encoding="utf-8")
    git.commit_all(root, "feat: w")
    _git(root, "push", "-u", "origin", branch)
    tip = git.head_sha(root)
    git.switch(root, "main")
    if merged:
        fake.push("willemkokke", "livery", branch, sha=tip)
        made = repo.pr.open(branch, "main", "feat: work")
        fake.settle("willemkokke", "livery", tip)
        repo.pr.merge_now(made.number, title="feat: work")
    return branch, tip


# --- worktree home & base start verb ----------------------------------------


def test_work_started_inside_a_worktree_lands_beside_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("livery.footman.data_dir", lambda: tmp_path / "runner")
    main = tmp_path / "repo"
    main.mkdir()
    _git(main, "init", "-q", "-b", "main")
    _git(main, "commit", "-q", "--allow-empty", "-m", "root")
    elsewhere = tmp_path / "runner" / "worktrees" / "repo" / "docs-a-parent"
    _git(main, "worktree", "add", "-q", "-b", "docs/a-parent", str(elsewhere))
    home = tmp_path / "runner" / "worktrees" / "repo"
    assert worktree_home(main) == home
    assert worktree_home(elsewhere) == home


def test_start_is_a_verb_and_its_helper_is_not() -> None:
    assert hasattr(start, "opts")
    assert getattr(start, "_footman_interactive", False)
    assert not hasattr(_provision, "opts")


def test_base_start_refuses_empty_bad_branch_and_issue_forms(
    rig: tuple[Path, FakeForge],
) -> None:
    with pytest.raises(_FAILURES, match="start docs/the-plan"):
        start("")
    for bad in ("wat/thing", "docs/", "feat/-x", "123", "a quoted title"):
        with pytest.raises(_FAILURES, match="<kind>/<slug>"):
            start(bad, worktree=False)


def test_start_in_this_checkout_refuses_dirt_and_wip_parks_it(
    rig: tuple[Path, FakeForge],
) -> None:
    root, _fake = rig
    (root / "stray.txt").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(_FAILURES) as caught:
        start("feat/dirty-start", worktree=False)
    message = str(caught.value)
    assert "--wip" in message and "worktree" in message

    start("feat/dirty-start", worktree=False, wip=True)
    assert git.current_branch(root) == "feat/dirty-start"
    parked = subprocess.run(
        ["git", "log", "--format=%s", "main", "-1"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "chore(wip): parked" in parked


def test_start_fetches_origins_heads_and_store_in_one_trip_and_refuses_fetch_error(
    rig: tuple[Path, FakeForge],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, _fake = rig
    with monkeypatch.context() as mp:
        mp.setattr(
            git,
            "fetch_store",
            lambda at, *, series, prefixes=(), branches=False: git.Fetched(
                0, "could not resolve host"
            ),
        )
        mp.setattr(git, "fetch", lambda root: pytest.fail("a second fetch"))
        with pytest.raises(
            _FAILURES, match="could not be fetched: could not resolve host"
        ):
            start("feat/no-network", worktree=False)

    fetches: list[tuple[Path, tuple[str, ...], bool]] = []

    def fetch_store(
        at: git.StateStore,
        *,
        series: Iterable[str],
        prefixes: Iterable[str] = (),
        branches: bool = False,
    ) -> git.Fetched:
        del prefixes
        fetches.append((at.root, tuple(series), branches))
        return git.Fetched(3, "", 1)

    monkeypatch.setattr(git, "fetch_store", fetch_store)
    monkeypatch.setattr(git, "fetch", lambda root: pytest.fail("a second fetch"))
    start("feat/one-trip", worktree=False)
    from livery.workshop._series import mirrored_series

    assert fetches == [(root, mirrored_series(root), True)]
    assert "store: 1 ref(s) changed, 3 mirrored" in capsys.readouterr().out
    assert git.current_branch(root) == "feat/one-trip"


def test_start_opens_provisions_recovers_and_reenters_worktree(
    rig: tuple[Path, FakeForge],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import livery.toolroom.tools as toolroom

    root, fake = rig
    repo = fake.repository("willemkokke", "livery")
    codes = [1, 0]
    provisioned: list[str] = []

    def _uv(*args: str) -> SimpleNamespace:
        provisioned.append("uv " + " ".join(args))
        return SimpleNamespace(code=codes.pop(0), stdout="", stderr="")

    monkeypatch.setattr(
        "livery.extensions.workflow._start.tools",
        SimpleNamespace(
            uv=SimpleNamespace(opts=lambda **_k: _uv),
            code=toolroom.code,
            ToolError=toolroom.ToolError,
        ),
    )
    swept: list[Path] = []

    def _record_sweep(home: Path, **_k: object) -> list[str]:
        swept.append(home)
        return []

    monkeypatch.setattr(
        "livery.extensions.workflow._sweep.sweep_worktrees", _record_sweep
    )
    before = len(repo.issue.list(state="all"))
    start("docs/a-note", open="none")
    assert swept == [worktree_home(root).parent]
    assert "sync` in the worktree failed" in capsys.readouterr().out
    path = worktree_home(root) / "docs-a-note"
    assert path.is_dir()
    assert len(repo.issue.list(state="all")) == before
    assert git.current_branch(root) == "main"

    # Second run re-enters and retries provisioning.
    start("docs/a-note", open="none")
    out = capsys.readouterr().out
    assert "already started: docs/a-note" in out and "failed" not in out
    assert len([call for call in provisioned if "fm sync" in call]) == 2


def test_start_context_overrides_worktree_name_and_display_strings(
    rig: tuple[Path, FakeForge],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, _fake = rig
    _quiet_provision(monkeypatch)
    with start_context(
        worktree_name="42-custom-tree",
        briefing="Custom briefing",
        started="feat/42-custom-tree",
        display_ref="42",
    ):
        start("feat/42-custom-tree", open="none")
    assert (worktree_home(root) / "42-custom-tree").is_dir()
    assert "on feat/42-custom-tree" in capsys.readouterr().out


def test_start_drops_merged_branch_and_reenters_unmerged_or_held_branch(
    rig: tuple[Path, FakeForge],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, _fake = rig
    _quiet_provision(monkeypatch)
    base = _head(root)

    branch_m, tip_m = _branch_with_work(rig, "feat/merged-work", merged=True)
    start(branch_m, open="none")
    out = capsys.readouterr().out
    assert "already started" not in out
    assert f"branch {branch_m}: PR #1 merged, nothing only here; removed" in out
    path_m = worktree_home(root) / "feat-merged-work"
    assert _head(path_m) == base != tip_m

    branch_m2, tip_m2 = _branch_with_work(rig, "feat/merged-here", merged=True)
    start(branch_m2, worktree=False)
    assert "nothing only here; removed" in capsys.readouterr().out
    assert (
        git.current_branch(root) == branch_m2 and git.head_sha(root) == base != tip_m2
    )
    git.switch(root, "main")

    branch_o, tip_o = _branch_with_work(rig, "feat/open-work", merged=False)
    start(branch_o, open="none")
    out_o = capsys.readouterr().out
    assert f"branch {branch_o}: no merged pull request; kept" in out_o
    path_o = worktree_home(root) / "feat-open-work"
    assert _head(path_o) == tip_o

    branch_h, _tip_h = _branch_with_work(rig, "feat/held-work", merged=False)
    elsewhere = (root.parent / "elsewhere").resolve()
    _git(root, "worktree", "add", str(elsewhere), branch_h)
    start(branch_h, open="none")
    assert f"already started: {branch_h} at {elsewhere}" in capsys.readouterr().out
    assert not (worktree_home(root) / "feat-held-work").exists()


def test_start_from_refuses_unpushed_parent_then_records_stack(
    rig: tuple[Path, FakeForge], capsys: pytest.CaptureFixture[str]
) -> None:
    root, _fake = rig
    with pytest.raises(_FAILURES, match="origin has no branch 'feat/parent'"):
        start("docs/child", worktree=False, from_="feat/parent")
    assert git.current_branch(root) == "main"
    git.create_branch(root, "feat/parent")
    (root / "parent.txt").write_text("p\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "feat: the parent")
    _git(root, "push", "-u", "origin", "feat/parent")
    parent_head = git.head_sha(root)
    git.switch(root, "main")
    start("docs/child", worktree=False, from_="feat/parent")
    assert git.current_branch(root) == "docs/child"
    assert git.head_sha(root) == parent_head
    assert _stack.stack(root, "docs/child") == ("feat/parent", parent_head)
    assert "parent: feat/parent" in capsys.readouterr().out


# --- open work, agent launch, and shell plans -------------------------------


def test_open_work_and_agent_launch_helpers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import livery.toolroom.tools as toolroom
    from livery.workshop._env_tasks import START_PATH_VARIABLE

    def _missing(*_a: object, **_k: object) -> object:
        raise FileNotFoundError("code")

    monkeypatch.setattr(
        "livery.extensions.workflow._start.tools",
        SimpleNamespace(
            code=SimpleNamespace(opts=lambda **_k: _missing),
            ToolError=toolroom.ToolError,
        ),
    )
    _open_work(tmp_path, "code")
    assert "not on PATH" in capsys.readouterr().out

    monkeypatch.setattr(
        "livery.workshop._shell.launch_shell",
        lambda kind="", **_k: (_ for _ in ()).throw(AssertionError("opened shell")),
    )
    target = tmp_path / "start-path"
    monkeypatch.setenv(START_PATH_VARIABLE, str(target))
    worktree = tmp_path / "wt"
    _open_work(worktree, "")
    assert target.read_text("utf-8") == str(worktree)
    assert "this shell enters it" in capsys.readouterr().out
    _open_work(worktree, "none")
    assert "the worktree is at" in capsys.readouterr().out

    monkeypatch.setattr("livery.extensions.workflow._start.os.chdir", lambda _p: None)
    monkeypatch.setattr(
        "livery.extensions.workflow._start.os.execvp",
        lambda *_a: (_ for _ in ()).throw(OSError("not found")),
    )
    with pytest.raises(_FAILURES, match="not installed"):
        _launch_agent("claude", tmp_path, "Work on branch feat/x.", "feat/x", "")


def test_shell_launch_plans(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import livery.footman as footman
    from livery.workshop import _shell

    with pytest.raises(SystemExit) as caught:
        shell_launch_plan("cmd", root=tmp_path, tmp_dir=tmp_path)
    assert "pwsh" in str(caught.value)
    with pytest.raises(SystemExit) as caught:
        shell_launch_plan("fish", root=tmp_path, tmp_dir=tmp_path)
    assert "bash, zsh, pwsh" in str(caught.value)

    monkeypatch.setattr(_shell, "_resolve_binary", lambda kind: f"/bin/{kind}")
    plan = shell_launch_plan("bash", root=tmp_path, tmp_dir=tmp_path)
    assert plan.argv[1] == "--rcfile" and plan.argv[-1] == "-i"
    rc = next(iter(plan.files.values()))
    assert '. "$HOME/.bashrc"' in rc and "env.emit posix" in rc

    zplan = shell_launch_plan("zsh", root=tmp_path, tmp_dir=tmp_path)
    assert "ZDOTDIR" in zplan.env
    zshrc = next(c for p, c in zplan.files.items() if ".zshrc" in str(p))
    assert 'ZDOTDIR="$HOME"' in zshrc
    with pytest.raises(SystemExit) as caught:
        shell_prepare("zsh")
    assert "ZDOTDIR" in str(caught.value)

    hostile = tmp_path / "we ird'name"
    hostile.mkdir()
    hplan = shell_launch_plan("bash", root=hostile, tmp_dir=tmp_path)
    assert "we ird" in next(iter(hplan.files.values()))

    realised = _shell._realise("bash")
    rc_path = next(iter(realised.files))
    assert rc_path.parent.parent == footman.cache_dir() / "scratch"
    assert rc_path.parent.name.startswith(f"shell-{os.getpid()}-")

    custom_root = tmp_path / "other-worktree"
    custom_root.mkdir()
    realised_other = _shell._realise("bash", root=custom_root)
    assert "other-worktree" in next(iter(realised_other.files.values()))

    monkeypatch.setenv("SHELL", "/bin/zsh")
    if sys.platform == "win32":
        assert default_kind() == "pwsh"
    else:
        assert default_kind() == "zsh"
        monkeypatch.setenv("SHELL", "/opt/fish")
        assert default_kind() == "bash"

    pwhostile = tmp_path / "odd'name"
    pwhostile.mkdir()
    pwplan = shell_launch_plan("pwsh", root=pwhostile, tmp_dir=tmp_path)
    assert "Invoke-Expression" in pwplan.argv[-1] and "odd''name" in pwplan.argv[-1]


def test_start_through_footman_permits_chdir_for_shell_and_agent(
    rig: tuple[Path, FakeForge], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running ``start`` through footman allows ``os.chdir`` on shell and agent."""
    from livery.footman import Group
    from livery.footman.testing import Runner

    root, _fake = rig
    _quiet_provision(monkeypatch)
    monkeypatch.delenv("LIVERY_START_PATH", raising=False)

    launched: list[tuple[str, Path | None, Path]] = []

    def _capture_shell(kind: str = "", *, root: Path | None = None) -> None:
        launched.append((kind, root, Path.cwd().resolve()))

    monkeypatch.setattr("livery.workshop._shell.launch_shell", _capture_shell)

    tree = Group("root")
    tree.tasks["start"] = start

    result = Runner().invoke("start docs/shell-open --open=shell", tasks=tree, cwd=root)
    assert result.ok, result.stderr
    expected_shell_wt = worktree_home(root) / "docs-shell-open"
    assert launched == [("", expected_shell_wt, expected_shell_wt.resolve())]

    monkeypatch.chdir(root)
    exec_calls: list[tuple[str, list[str], Path]] = []

    def _capture_exec(executable: str, argv: list[str]) -> None:
        exec_calls.append((executable, argv, Path.cwd().resolve()))

    monkeypatch.setattr("livery.extensions.workflow._start.os.execvp", _capture_exec)
    agent_result = Runner().invoke(
        "start docs/agent-open --agent=claude", tasks=tree, cwd=root
    )
    assert agent_result.ok, agent_result.stderr
    expected_agent_wt = worktree_home(root) / "docs-agent-open"
    assert len(exec_calls) == 1
    assert exec_calls[0][0] == "claude"
    assert exec_calls[0][2] == expected_agent_wt.resolve()


# --- Track 2C acceptance: workspace without `issues` listed -----------------


def test_workspace_without_issues_exposes_no_issue_tasks_and_passes_check(
    tmp_path: Path,
) -> None:
    """A workspace without ``issues`` mounts no ``issue.*`` tasks and passes check."""
    from livery.workshop import extension_governance
    from livery.workshop._governance import governance_manifest_file
    from livery.workshop._templates import apply_generated, apply_project

    ws = tmp_path / "no-issues-ws"
    ws.mkdir()
    _git(ws, "init", "-b", "main")
    _git(ws, "config", "user.name", "Test")
    _git(ws, "config", "user.email", "test@acme.test")
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "no-issues"\n'
        'authors = [{ name = "Test", email = "test@acme.test" }]\n'
        'copyright-year = "2026"\n'
        'extensions = ["workflow"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    apply_project(ws)
    apply_generated(ws)

    # Governance leaves repository issues untouched (None) while keeping workflow.
    assert extension_governance(ws).features.issues is None
    manifest = governance_manifest_file(ws)
    assert manifest is not None and "issues" not in manifest

    # Fresh process running footman in this workspace exposes NO `issue.*` tasks
    # and passes `fm check`.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("FOOTMAN_", "WORKSHOP_"))
    }
    env["FOOTMAN_CONFIG_DIR"] = str(tmp_path / "fm-cfg")
    env["FOOTMAN_CACHE_DIR"] = str(tmp_path / "fm-cache")
    env["FOOTMAN_DATA_DIR"] = str(tmp_path / "fm-data")

    listed = subprocess.run(
        [sys.executable, "-m", "livery.footman", "--list", "--all"],
        cwd=ws,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert listed.returncode == 0, listed.stderr
    task_names = {
        line.split()[0]
        for line in listed.stdout.splitlines()
        if line.startswith("  ") and line.strip()
    }
    assert not any(
        name == "issue" or name.startswith("issue.") for name in task_names
    ), f"unexpected issue tasks mounted: {sorted(task_names)}"
    assert "start" in task_names and "submit" in task_names

    # Base `submit --help` has no `--closes` or `--close` options.
    submit_help = subprocess.run(
        [sys.executable, "-m", "livery.footman", "--help", "submit"],
        cwd=ws,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert submit_help.returncode == 0, submit_help.stderr
    assert "--closes" not in submit_help.stdout
    assert "--no-close" not in submit_help.stdout

    # Commit the workspace and run `fm check` (must exit 0).
    _git(ws, "add", "-A")
    _git(ws, "commit", "-m", "chore: initial workspace without issues")
    checked = subprocess.run(
        [sys.executable, "-m", "livery.footman", "check"],
        cwd=ws,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert checked.returncode == 0, checked.stdout + "\n" + checked.stderr


# --- configurable worktree home, remote branch tracking, and PR checkout ----


def test_worktree_home_honours_env_var_and_contract_worktrees_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.workflow import WORKTREE_HOME_VARIABLE
    from livery.extensions.workflow._sweep import sweep_worktrees_in

    monkeypatch.delenv(WORKTREE_HOME_VARIABLE, raising=False)
    monkeypatch.setattr("livery.footman.data_dir", lambda: tmp_path / "runner")
    main = tmp_path / "repo"
    main.mkdir()
    _git(main, "init", "-q", "-b", "main")
    _git(main, "config", "user.name", "Test")
    _git(main, "config", "user.email", "test@acme.test")
    (main / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n'
        'worktrees-dir = ".claude/worktrees"\n',
        encoding="utf-8",
    )
    _git(main, "add", "-A")
    _git(main, "commit", "-q", "-m", "chore: seed")

    # Relative [workspace] worktrees-dir resolves against main checkout even
    # when queried from inside a linked worktree.
    expected_cfg = (main / ".claude" / "worktrees").resolve()
    assert worktree_home(main) == expected_cfg
    wt = expected_cfg / "feat-one"
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(main, "worktree", "add", "-q", "-b", "feat/one", str(wt))
    assert worktree_home(wt) == expected_cfg

    # Non-worktree sibling directories under custom worktrees-dir are ignored
    # by sweep_worktrees_in.
    sibling = expected_cfg / "not-a-worktree"
    sibling.mkdir()
    monkeypatch.setattr(
        "livery.extensions.workflow._sweep._repository",
        lambda _p: SimpleNamespace(
            issue=SimpleNamespace(get=lambda _n: None),
            pr=SimpleNamespace(
                find_by_head=lambda *_a, **_k: None,
                find_by_head_sha=lambda *_a, **_k: None,
            ),
        ),
    )
    swept = sweep_worktrees_in(expected_cfg, dry_run=True)
    assert all("not-a-worktree" not in line for line in swept)
    assert any("feat-one" in line for line in swept)

    # Absolute WORKSHOP_WORKTREE_HOME overrides [workspace] worktrees-dir.
    override = tmp_path / "custom-trees"
    monkeypatch.setenv(WORKTREE_HOME_VARIABLE, str(override))
    assert worktree_home(main) == override
    assert worktree_home(wt) == override

    # Relative WORKSHOP_WORKTREE_HOME resolves against main checkout.
    monkeypatch.setenv(WORKTREE_HOME_VARIABLE, "local-trees")
    assert worktree_home(wt) == (main / "local-trees").resolve()


def test_start_tracks_existing_remote_branch_instead_of_diverging_from_main(
    rig: tuple[Path, FakeForge],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, fake = rig
    _quiet_provision(monkeypatch)
    base_sha = _head(root)

    # Push a remote branch from a separate clone so main checkout has no local branch.
    remote_url = git.remote_url(root, "origin")
    peer = root.parent / "peer"
    _git(root.parent, "clone", remote_url, "peer")
    _git(peer, "config", "user.name", "Peer")
    _git(peer, "config", "user.email", "peer@acme.test")
    _git(peer, "switch", "-c", "feat/remote-work")
    (peer / "remote.txt").write_text("from peer\n", encoding="utf-8")
    _git(peer, "add", "-A")
    _git(peer, "commit", "-m", "feat: peer work")
    _git(peer, "push", "-u", "origin", "feat/remote-work")
    remote_tip = _head(peer)

    # Worktree start tracks origin/feat/remote-work instead of branching from main.
    start("feat/remote-work", open="none")
    out = capsys.readouterr().out
    assert "tracking origin/feat/remote-work" in out
    wt = worktree_home(root) / "feat-remote-work"
    assert wt.is_dir()
    assert _head(wt) == remote_tip != base_sha
    assert (wt / "remote.txt").read_text(encoding="utf-8") == "from peer\n"

    # In-place start (--no-worktree) also tracks an unmerged remote branch.
    _git(peer, "switch", "main")
    _git(peer, "switch", "-c", "fix/remote-inplace")
    (peer / "inplace.txt").write_text("inplace\n", encoding="utf-8")
    _git(peer, "add", "-A")
    _git(peer, "commit", "-m", "fix: remote inplace")
    _git(peer, "push", "-u", "origin", "fix/remote-inplace")
    inplace_tip = _head(peer)

    start("fix/remote-inplace", worktree=False)
    assert "tracking origin/fix/remote-inplace" in capsys.readouterr().out
    assert git.current_branch(root) == "fix/remote-inplace"
    assert _head(root) == inplace_tip
    git.switch(root, "main")

    # A stale remote branch whose PR already merged is NOT tracked: starts fresh.
    _git(peer, "switch", "main")
    _git(peer, "switch", "-c", "docs/stale-merged")
    (peer / "stale.txt").write_text("stale\n", encoding="utf-8")
    _git(peer, "add", "-A")
    _git(peer, "commit", "-m", "docs: stale")
    _git(peer, "push", "-u", "origin", "docs/stale-merged")
    stale_tip = _head(peer)
    repo = fake.repository("willemkokke", "livery")
    fake.push("willemkokke", "livery", "docs/stale-merged", sha=stale_tip)
    merged_pr = repo.pr.open("docs/stale-merged", "main", "docs: stale")
    fake.settle("willemkokke", "livery", stale_tip)
    repo.pr.merge_now(merged_pr.number, title="docs: stale")

    start("docs/stale-merged", open="none")
    stale_wt = worktree_home(root) / "docs-stale-merged"
    assert _head(stale_wt) == base_sha != stale_tip


def test_start_pr_ref_checks_out_remote_pr_into_worktree_across_forges(
    rig: tuple[Path, FakeForge],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.extensions.workflow import parse_pr_ref

    root, fake = rig
    repo = fake.repository("willemkokke", "livery")
    _quiet_provision(monkeypatch)

    assert parse_pr_ref("pr/42") == 42
    assert parse_pr_ref("!42") == 42
    assert parse_pr_ref("pr/0") is None
    assert parse_pr_ref("42") is None
    assert parse_pr_ref("#42") is None

    # Refusals first: missing PR, --from combined with PR ref, closed PR, merged PR.
    with pytest.raises(_FAILURES, match="pull request #999 does not exist"):
        start("pr/999", open="none")
    with pytest.raises(_FAILURES, match="--from cannot be combined"):
        start("pr/1", from_="feat/parent", open="none")

    remote_url = git.remote_url(root, "origin")
    peer = root.parent / "pr-peer"
    _git(root.parent, "clone", remote_url, "pr-peer")
    _git(peer, "config", "user.name", "Peer")
    _git(peer, "config", "user.email", "peer@acme.test")

    # Closed unmerged PR refuses clearly.
    _git(peer, "switch", "-c", "fix/closed-pr")
    (peer / "closed.txt").write_text("c\n", encoding="utf-8")
    _git(peer, "add", "-A")
    _git(peer, "commit", "-m", "fix: closed")
    _git(peer, "push", "-u", "origin", "fix/closed-pr")
    closed_tip = _head(peer)
    fake.push("willemkokke", "livery", "fix/closed-pr", sha=closed_tip)
    closed_pr = repo.pr.open("fix/closed-pr", "main", "fix: closed")
    repo.pr.close(closed_pr.number)
    with pytest.raises(_FAILURES, match="closed unmerged"):
        start(f"pr/{closed_pr.number}", open="none")

    # Merged PR refuses clearly.
    _git(peer, "switch", "main")
    _git(peer, "switch", "-c", "fix/merged-pr")
    (peer / "merged.txt").write_text("m\n", encoding="utf-8")
    _git(peer, "add", "-A")
    _git(peer, "commit", "-m", "fix: merged")
    _git(peer, "push", "-u", "origin", "fix/merged-pr")
    merged_tip = _head(peer)
    fake.push("willemkokke", "livery", "fix/merged-pr", sha=merged_tip)
    merged_pr = repo.pr.open("fix/merged-pr", "main", "fix: merged")
    fake.settle("willemkokke", "livery", merged_tip)
    repo.pr.merge_now(merged_pr.number, title="fix: merged")
    with pytest.raises(_FAILURES, match="already merged"):
        start(f"!{merged_pr.number}", open="none")

    # Same-repo open PR checked out via `pr/<N>` and re-entered via `!<N>`.
    _git(peer, "switch", "main")
    _git(peer, "switch", "-c", "feat/windows-fixes")
    (peer / "win.txt").write_text("win\n", encoding="utf-8")
    _git(peer, "add", "-A")
    _git(peer, "commit", "-m", "feat: windows fixes")
    _git(peer, "push", "-u", "origin", "feat/windows-fixes")
    win_tip = _head(peer)
    fake.push("willemkokke", "livery", "feat/windows-fixes", sha=win_tip)
    open_pr = repo.pr.open("feat/windows-fixes", "main", "feat: windows fixes")

    start(f"pr/{open_pr.number}", open="none")
    out = capsys.readouterr().out
    assert f"PR #{open_pr.number}" in out
    assert "tracking origin/feat/windows-fixes" in out
    wt = worktree_home(root) / "feat-windows-fixes"
    assert wt.is_dir() and _head(wt) == win_tip

    # Re-entering via `!<N>` reuses the existing worktree.
    start(f"!{open_pr.number}", open="none")
    assert f"already started: PR #{open_pr.number}" in capsys.readouterr().out

    # Fork PR on GitLab fetches `refs/merge-requests/<N>/head` when branch is not
    # under origin/heads.
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[forge]\nkind = "gitlab"\nowner = "willemkokke"\n',
        encoding="utf-8",
    )
    _git(peer, "switch", "main")
    _git(peer, "switch", "-c", "fork-branch")
    (peer / "fork.txt").write_text("fork\n", encoding="utf-8")
    _git(peer, "add", "-A")
    _git(peer, "commit", "-m", "feat: fork change")
    fork_tip = _head(peer)
    fake.push("willemkokke", "livery", "fork-branch", sha=fork_tip)
    fork_pr = repo.pr.open("fork-branch", "main", "feat: fork change")
    # Publish only refs/merge-requests/<N>/head on origin (no branch on origin).
    _git(peer, "push", "origin", f"HEAD:refs/merge-requests/{fork_pr.number}/head")
    fake._repos[("willemkokke", "livery")].prs[fork_pr.number].head_repo = "contributor"

    start(f"!{fork_pr.number}", open="none")
    fork_out = capsys.readouterr().out
    assert f"refs/merge-requests/{fork_pr.number}/head" in fork_out
    fork_wt = worktree_home(root) / f"pr-{fork_pr.number}"
    assert fork_wt.is_dir() and _head(fork_wt) == fork_tip
    assert (fork_wt / "fork.txt").read_text(encoding="utf-8") == "fork\n"
