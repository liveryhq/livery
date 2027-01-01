"""Phase D4 tests for livery.git dry-run write fence (CLI calls, StateStore, plugin)."""

from __future__ import annotations

from pathlib import Path

import pytest

from livery import git
from livery.footman import Group
from livery.footman.testing import Runner
from livery.git.testing import seeded


def _build_repo(base: Path) -> None:
    bare = base / "origin.git"
    bare.mkdir()
    git.run(bare, "init", "--bare", "-b", "main")
    repo = base / "work"
    repo.mkdir()
    git.run(repo, "init", "-b", "main")
    git.run(repo, "config", "user.name", "Test User")
    git.run(repo, "config", "user.email", "test@example.com")
    git.run(repo, "config", "commit.gpgsign", "false")
    git.run(repo, "remote", "add", "origin", str(bare))
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    git.run(repo, "add", "README.md")
    git.run(repo, "commit", "-m", "initial")
    git.run(repo, "push", "-u", "origin", "main")


def _init_repo(tmp_path: Path) -> tuple[Path, Path]:
    seeded(_build_repo, tmp_path)
    bare = tmp_path / "origin.git"
    repo = tmp_path / "work"
    return repo, bare


def test_git_dry_run_fence_refuses_writes_and_allows_reads(tmp_path: Path) -> None:
    repo, _bare = _init_repo(tmp_path)
    git.create_branch(repo, "feature")
    git.switch(repo, "main")

    assert not git.is_dry_run()
    with git.dry_run_guard():
        assert git.is_dry_run()

        # Mutating helpers and commands are refused before spawning git.
        with pytest.raises(git.GitError, match="refused under --dry-run"):
            git.delete_branch(repo, "feature")
        with pytest.raises(git.GitError, match="refused under --dry-run"):
            git.commit_all(repo, "should fail")
        with pytest.raises(git.GitError, match="refused under --dry-run"):
            git.push(repo, "main")
        with pytest.raises(git.GitError, match="refused under --dry-run"):
            git.config_set(repo, "user.name", "Changed")
        with pytest.raises(git.GitError, match="refused under --dry-run"):
            git.clean(repo, dry_run=False)
        with pytest.raises(git.GitError, match="refused under --dry-run"):
            git.call(repo, "tag", "v1.0.0")
        with pytest.raises(git.GitError, match="refused under --dry-run"):
            git.call(repo, "symbolic-ref", "HEAD", "refs/heads/feature")
        with pytest.raises(git.GitError, match="refused under --dry-run"):
            git.call(repo, "hash-object", "-w", "--stdin", input="x\n")
        with pytest.raises(git.GitError, match="refused under --dry-run"):
            git.call(repo, "worktree", "add", str(tmp_path / "wt"), "main")
        with pytest.raises(git.GitError, match="refused under --dry-run"):
            git.call(repo, "sparse-checkout", "disable")
        with pytest.raises(git.GitError, match="refused under --dry-run"):
            git.call(repo, "branch", "new-branch")

        # Allowlisted read-only queries still succeed under dry-run.
        assert git.run(repo, "rev-parse", "HEAD").strip()
        assert git.call(repo, "status", "--porcelain").code == 0
        assert git.call(repo, "log", "-n", "1", "--oneline").code == 0
        assert git.call(repo, "ls-remote", "origin", "refs/heads/main").code == 0
        assert git.call(repo, "-C", str(repo), "status", "--porcelain").code == 0
        assert git.call(repo, "worktree", "list", "--porcelain").code == 0
        assert git.call(repo, "branch", "--list").code == 0
        assert git.call(repo, "branch", "--show-current").code == 0
        assert git.call(repo, "remote", "get-url", "origin").code == 0
        assert git.call(repo, "config", "--get", "user.email").code == 0
        assert git.call(repo, "symbolic-ref", "HEAD").code == 0
        assert git.call(repo, "tag", "--list").code == 0
        assert git.call(repo, "hash-object", "--stdin", input="hello\n").code == 0
        assert git.call(repo, "clean", "-ndx").code == 0
        assert git.call(repo, "--version").code == 0

        # Nested disarm works and restores cleanly.
        with git.dry_run_guard(False):
            assert not git.is_dry_run()
        assert git.is_dry_run()

    assert not git.is_dry_run()
    # Feature branch was never deleted.
    assert git.local_branch_exists(repo, "feature")


def test_is_read_only_git_command_edge_cases() -> None:
    from livery.git._ops import _is_read_only_git_command

    assert _is_read_only_git_command(("--no-pager", "status")) is True
    assert _is_read_only_git_command(()) is False
    assert _is_read_only_git_command(("--no-pager",)) is False
    assert _is_read_only_git_command(("branch",)) is True
    assert _is_read_only_git_command(("branch", "-v")) is True
    assert _is_read_only_git_command(("symbolic-ref", "-d", "HEAD")) is False
    assert _is_read_only_git_command(("submodule", "status")) is True
    assert _is_read_only_git_command(("submodule", "update")) is False
    assert _is_read_only_git_command(("lfs", "version")) is True
    assert _is_read_only_git_command(("lfs", "fetch")) is False


def test_state_store_writes_refused_under_dry_run(tmp_path: Path) -> None:
    repo, _bare = _init_repo(tmp_path)
    store = git.StateStore(
        repo,
        identity=("Bot", "bot@example.test"),
        in_ci=True,
        snapshot_variable="TEST_SNAPSHOT",
    )
    local_ref = f"{git.LOCAL_NAMESPACE}test-dry-run"

    with git.dry_run_guard():
        why_put = git.put(store, local_ref, {"a.json": "{}"}, message="test")
        assert "refused under --dry-run" in why_put

        why_put_many = git.put_many(
            store, [git.RefPut(local_ref, {"a.json": "{}"}, "test")]
        )
        assert "refused under --dry-run" in why_put_many

        def _noop_merge(
            _cur: dict[str, bytes],
            _inc: dict[str, bytes],
            _read: object,
        ) -> tuple[dict[str, bytes], dict[str, str]]:
            return {}, {}

        why_merge = git.merge_refs(
            store,
            [git.RefMerge("", local_ref, "test", _noop_merge)],
        )
        assert "refused under --dry-run" in why_merge

        why_drop = git.drop(store, local_ref)
        assert "refused under --dry-run" in why_drop

        dropped = git.drop_many(store, [local_ref])
        assert "refused under --dry-run" in dropped[local_ref]

    # Zero local store refs were created.
    assert git.read(store, local_ref).files is None


def test_git_plugin_arms_dry_run_fence_for_dry_run_tasks(tmp_path: Path) -> None:
    from livery.git import _plugin

    repo, _bare = _init_repo(tmp_path)
    seen: list[bool] = []
    reg = Group("root")
    reg.wrap_task(_plugin.git_dry_run_fence)

    @reg.task(rehearse=True)
    def probe() -> None:
        seen.append(git.is_dry_run())
        if git.is_dry_run():
            with pytest.raises(git.GitError, match="refused under --dry-run"):
                git.delete_branch(repo, "main")

    res_live = Runner().invoke("probe", tasks=reg)
    assert res_live.ok, res_live.stderr
    assert seen == [False]
    assert not git.is_dry_run()

    res_dry = Runner().invoke("--dry-run probe", tasks=reg)
    assert res_dry.ok, res_dry.stderr
    assert seen == [False, True]
    assert not git.is_dry_run()
