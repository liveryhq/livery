"""Global ``--pr=<N>`` worktree selector: resolution, handoff, and refusals."""

from __future__ import annotations

import subprocess
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from livery.footman import Invocation
from livery.footman.testing import Runner
from livery.forge import ForgeError
from livery.git.testing import seeded
from livery.workshop import _pr_worktree


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _build_repo(base: Path) -> None:
    repo = base / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "acme"\n'
        'namespace = "acme"\n'
        'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
        'copyright-year = "2026"\n'
        "extensions = []\n"
    )
    (repo / "tasks.py").write_text(
        textwrap.dedent(
            """
            from pathlib import Path
            from livery.footman import GlobalOption, Invocation, pre_tasks, task
            from livery.workshop._pr_worktree import select_pr_worktree

            PR = GlobalOption("pr", int, default=None, help="PR worktree selector")

            @pre_tasks
            def route(inv: Invocation) -> None:
                select_pr_worktree(inv)

            @task
            def show_cwd() -> None:
                print(f"CWD={Path.cwd().resolve()}")
            """
        )
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "chore: init")


def _init_repo_with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """Create a real git repo at ``main`` and a linked worktree on ``feat/pr-42``."""
    repo = seeded(_build_repo, tmp_path) / "repo"
    wt = tmp_path / "wt-pr-42"
    _git(repo, "worktree", "add", "-b", "feat/pr-42", str(wt))
    (wt / "marker.txt").write_text("pr 42\n")
    _git(wt, "add", "marker.txt")
    _git(wt, "commit", "-m", "feat: pr 42 work")
    return repo, wt


def _fake_repo(prs: dict[int, object]) -> object:
    return SimpleNamespace(pr=SimpleNamespace(get=lambda number: prs.get(number)))


def test_pr_selector_resolves_to_existing_worktree_via_forge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, wt = _init_repo_with_worktree(tmp_path)
    monkeypatch.setattr(
        _pr_worktree,
        "_repository",
        lambda root: _fake_repo({42: SimpleNamespace(head_branch="feat/pr-42")}),
    )

    result = Runner().invoke("--pr=42 show-cwd", cwd=repo)
    assert result.ok, result.stderr
    assert f"CWD={wt.resolve()}" in result.stdout


def test_pr_selector_uses_local_pr_ref_without_hitting_forge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, wt = _init_repo_with_worktree(tmp_path)
    head = _git(wt, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/pull/42/head", head)

    def should_not_query(root: Path) -> object:
        raise AssertionError("forge should not be queried when local PR ref matches")

    monkeypatch.setattr(_pr_worktree, "_repository", should_not_query)

    result = Runner().invoke("--pr=42 show-cwd", cwd=repo)
    assert result.ok, result.stderr
    assert f"CWD={wt.resolve()}" in result.stdout


def test_pr_selector_when_already_inside_target_worktree_runs_without_looping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, wt = _init_repo_with_worktree(tmp_path)
    monkeypatch.setattr(
        _pr_worktree,
        "_repository",
        lambda root: _fake_repo({42: SimpleNamespace(head_branch="feat/pr-42")}),
    )

    result = Runner().invoke("--pr=42 show-cwd", cwd=wt)
    assert result.ok, result.stderr
    assert f"CWD={wt.resolve()}" in result.stdout


def test_pr_selector_refuses_and_teaches_when_no_local_worktree_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = _init_repo_with_worktree(tmp_path)
    monkeypatch.setattr(
        _pr_worktree,
        "_repository",
        lambda root: _fake_repo({99: SimpleNamespace(head_branch="feat/no-tree")}),
    )

    result = Runner().invoke("--pr=99 show-cwd", cwd=repo)
    assert not result.ok
    assert "no local worktree found for PR #99" in result.stderr
    assert "feat/no-tree" in result.stderr
    assert "start pr/99" in result.stderr


def test_pr_selector_refuses_missing_pr_and_forge_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = _init_repo_with_worktree(tmp_path)
    monkeypatch.setattr(
        _pr_worktree,
        "_repository",
        lambda root: _fake_repo({}),
    )

    missing = Runner().invoke("--pr=404 show-cwd", cwd=repo)
    assert not missing.ok
    assert "pull request #404 not found" in missing.stderr

    def boom(root: Path) -> object:
        raise ForgeError("offline")

    monkeypatch.setattr(_pr_worktree, "_repository", boom)
    offline = Runner().invoke("--pr=42 show-cwd", cwd=repo)
    assert not offline.ok
    assert "could not look up pull request #42" in offline.stderr
    assert "offline" in offline.stderr


def test_pr_selector_refuses_invalid_numbers_and_bare_flag(
    tmp_path: Path,
) -> None:
    repo, _ = _init_repo_with_worktree(tmp_path)

    for bad in ("--pr=abc", "--pr=0", "--pr=-7"):
        result = Runner().invoke(f"{bad} show-cwd", cwd=repo)
        assert not result.ok
        assert "positive integer pull request number" in result.stderr

    bare = Runner().invoke("--pr show-cwd", cwd=repo)
    assert not bare.ok
    assert "--pr=<N>" in bare.stderr


def test_pr_selector_refuses_combination_with_directory_flag(
    tmp_path: Path,
) -> None:
    repo, wt = _init_repo_with_worktree(tmp_path)

    for argv in (
        ["--pr=42", f"-C={wt}", "show-cwd"],
        [f"-C={wt}", "--pr=42", "show-cwd"],
    ):
        result = Runner().invoke(argv, cwd=repo)
        assert not result.ok
        assert "--pr and -C/--directory cannot be used together" in result.stderr


def test_omitting_pr_selector_leaves_behavior_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, wt = _init_repo_with_worktree(tmp_path)

    def should_not_run(root: Path) -> object:
        raise AssertionError("PR lookup must not run when --pr is omitted")

    monkeypatch.setattr(_pr_worktree, "_repository", should_not_run)
    monkeypatch.setattr(_pr_worktree, "_worktrees", should_not_run)

    in_main = Runner().invoke("show-cwd", cwd=repo)
    assert in_main.ok, in_main.stderr
    assert f"CWD={repo.resolve()}" in in_main.stdout

    in_wt = Runner().invoke("show-cwd", cwd=wt)
    assert in_wt.ok, in_wt.stderr
    assert f"CWD={wt.resolve()}" in in_wt.stdout


def test_select_pr_worktree_direct_noop_when_pr_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def should_not_run(root: Path) -> object:
        raise AssertionError("PR lookup must not run when --pr is omitted")

    monkeypatch.setattr(_pr_worktree, "_worktrees", should_not_run)
    inv = Invocation(cli={}, cwd=".")
    _pr_worktree.select_pr_worktree(inv)
