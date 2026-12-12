"""Workspace status board (`fm status --all` and bare `fm status` on `main`)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from livery import git
from livery.extensions.workflow import (
    collect_board,
    render_board,
    status_board_flow,
    worktree_home,
)
from livery.extensions.workflow._verdict import status
from livery.footman import Failed, Group
from livery.footman.testing import Runner
from livery.forge import ForgeError
from livery.forge.testing import FakeForge
from livery.workshop import EXIT_CI_FAILED, Verdict


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def _make_repo(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "--initial-branch=main")
    root = tmp_path / "ws"
    _git(tmp_path, "clone", str(origin), "ws")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@acme.test")
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["workflow"]\n\n'
        '[forge]\nkind = "github"\nowner = "willemkokke"\n',
        encoding="utf-8",
    )
    (root / "base.txt").write_text("line1\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: seed")
    _git(root, "push", "-u", "origin", "main")
    return root


@pytest.fixture()
def board_rig(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, FakeForge]:
    root = _make_repo(tmp_path)
    fake = FakeForge()
    fake.create_repo("willemkokke", "livery", private=True, description="demo")
    repo = fake.repository("willemkokke", "livery")
    monkeypatch.setattr(
        "livery.extensions.workflow._verdict.workspace_root", lambda: root
    )
    monkeypatch.setattr(
        "livery.extensions.workflow._verdict.this_repository", lambda _r: repo
    )
    monkeypatch.setattr("livery.footman.data_dir", lambda: tmp_path / "home")
    monkeypatch.chdir(root)
    return root, fake


def _invoke_status(root: Path, args: str = "") -> object:
    tree = Group("root")
    tree.tasks["status"] = status
    return Runner().invoke(f"status {args}".strip(), tasks=tree, cwd=root)


def test_status_all_refuses_conflicting_flags(
    board_rig: tuple[Path, FakeForge],
) -> None:
    root, _fake = board_rig
    for bad in ("--all --pr=1", "--all --workflow", "--all --watch"):
        res = _invoke_status(root, bad)
        assert not getattr(res, "ok", True)
        assert "--all cannot be combined" in getattr(res, "stderr", "")


def test_status_all_works_offline_when_forge_is_unavailable(
    board_rig: tuple[Path, FakeForge],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, _fake = board_rig
    # Never mutates git refs (forbid git.fetch).
    monkeypatch.setattr(
        git, "fetch", lambda *_a, **_k: pytest.fail("status board must not fetch")
    )

    wt = worktree_home(root) / "feat-offline"
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(root, "worktree", "add", "-q", "-b", "feat/offline", str(wt), "main")
    (wt / "dirty.txt").write_text("unsaved\n", encoding="utf-8")
    _git(root, "branch", "docs/local-branch", "main")

    # Case 1: this_repository raises ForgeError (network down).
    def _boom(_r: Path) -> object:
        raise ForgeError("offline: no network")

    monkeypatch.setattr("livery.extensions.workflow._verdict.this_repository", _boom)
    res = _invoke_status(root, "--all")
    assert getattr(res, "ok", False), getattr(res, "stderr", "")
    out = getattr(res, "stdout", "")
    assert "forge state skipped" in out
    assert "feat/offline" in out
    assert "dirty" in out
    assert "docs/local-branch" in out
    assert "offline" in out

    # Case 2: this_repository raises Failed (missing token).
    def _no_token(_r: Path) -> object:
        raise Failed("no FORGE_TOKEN configured")

    monkeypatch.setattr(
        "livery.extensions.workflow._verdict.this_repository", _no_token
    )
    res2 = _invoke_status(root)  # bare `fm status` on main
    assert getattr(res2, "ok", False), getattr(res2, "stderr", "")
    out2 = getattr(res2, "stdout", "")
    assert "forge state skipped" in out2
    assert "feat/offline" in out2

    # Case 3: repo.pr.list fails mid-call.
    broken_repo: Any = SimpleNamespace(
        pr=SimpleNamespace(list=lambda **_k: (_ for _ in ()).throw(ForgeError("503")))
    )
    rows, note = collect_board(root, repo=broken_repo)
    assert "forge state skipped" in note
    assert any(r.branch == "feat/offline" and r.state == "offline" for r in rows)


def test_status_all_and_status_on_main_list_worktrees_branches_prs_and_owners(
    board_rig: tuple[Path, FakeForge],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, fake = board_rig
    repo = fake.repository("willemkokke", "livery")
    monkeypatch.setattr(
        git, "fetch", lambda *_a, **_k: pytest.fail("status board must not fetch")
    )

    # Empty clean workspace on main prints a clear empty message.
    empty_res = _invoke_status(root)
    assert getattr(empty_res, "ok", False)
    assert "no active worktrees" in getattr(empty_res, "stdout", "")

    # 1. Linked worktree for issue #1 assigned to "alice", with red CI.
    issue1 = repo.issue.create("build failure")
    repo.issue.assign(issue1.number, "alice")
    wt1 = worktree_home(root) / f"{issue1.number}-build-failure"
    wt1.parent.mkdir(parents=True, exist_ok=True)
    b1 = f"fix/{issue1.number}-build-failure"
    _git(root, "worktree", "add", "-q", "-b", b1, str(wt1), "main")
    (wt1 / "a.txt").write_text("a\n", encoding="utf-8")
    _git(wt1, "add", "-A")
    _git(wt1, "commit", "-qm", "fix: a")
    _git(wt1, "push", "-q", "-u", "origin", b1)
    sha1 = _git(wt1, "rev-parse", "HEAD")
    fake.push("willemkokke", "livery", b1, sha=sha1)
    pr1 = repo.pr.open(b1, "main", "fix: a", body=f"Closes #{issue1.number}")
    fake.set_outcome("willemkokke", "livery", sha1, "failure")
    fake.settle("willemkokke", "livery", sha1)

    # 2. Local branch without worktree, already merged on forge -> NEXT: fm finish.
    _git(root, "switch", "-q", "-c", "docs/landed", "main")
    (root / "doc.txt").write_text("d\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "docs: landed")
    _git(root, "push", "-q", "-u", "origin", "docs/landed")
    sha2 = _git(root, "rev-parse", "HEAD")
    _git(root, "switch", "-q", "main")
    fake.push("willemkokke", "livery", "docs/landed", sha=sha2)
    pr2 = repo.pr.open("docs/landed", "main", "docs: landed")
    fake.settle("willemkokke", "livery", sha2)
    repo.pr.merge_now(pr2.number, title="docs: landed")

    # 3. Remote-only open PR with no linked issue -> falls back to PR author.
    fake.push("willemkokke", "livery", "feat/remote-only", sha="deadbeef" * 5)
    pr3 = repo.pr.open("feat/remote-only", "main", "feat: remote only")
    fake.settle("willemkokke", "livery", "deadbeef" * 5)
    # Set explicit PR author on FakeForge record.
    fake._repos[("willemkokke", "livery")].prs[pr3.number].author = "bob"

    # 4. Local-only dirty worktree with no PR.
    wt4 = worktree_home(root) / "chore-scratch"
    _git(root, "worktree", "add", "-q", "-b", "chore/scratch", str(wt4), "main")
    (wt4 / "wip.txt").write_text("wip\n", encoding="utf-8")

    # 5. Queued PR via status.verdict contributor.
    fake.push("willemkokke", "livery", "feat/queued-pr", sha="cafebabe" * 5)
    pr5 = repo.pr.open("feat/queued-pr", "main", "feat: queued")
    fake._repos[("willemkokke", "livery")].prs[pr5.number].author = ""
    monkeypatch.setattr(
        "livery.extensions.workflow._verdict._extension_verdict",
        lambda _repo, _root, pr: (
            Verdict("queued (#1)", 0, "queued", pr.number)
            if pr.number == pr5.number
            else None
        ),
    )

    # Bare `fm status` on `main` renders the full board.
    res_main = _invoke_status(root)
    assert getattr(res_main, "ok", False), getattr(res_main, "stderr", "")
    out_main = getattr(res_main, "stdout", "")
    assert "BRANCH" in out_main and "OWNER" in out_main and "NEXT" in out_main

    rows = status_board_flow(root, repo=repo)
    rendered = capsys.readouterr().out
    assert rendered.strip() == render_board(rows).strip()

    by_branch = {row.branch: row for row in rows}
    assert by_branch[b1].pr == f"#{pr1.number}"
    assert by_branch[b1].owner == "alice"
    assert by_branch[b1].state == "CI red"
    assert f"ci.logs --pr={pr1.number}" in by_branch[b1].next_step

    assert by_branch["docs/landed"].worktree == "(no worktree)"
    assert by_branch["docs/landed"].state == "merged"
    assert "finish docs/landed" in by_branch["docs/landed"].next_step

    assert by_branch["feat/remote-only"].worktree == "(remote only)"
    assert by_branch["feat/remote-only"].owner == "bob"
    assert by_branch["feat/remote-only"].state == "CI green"
    assert f"start pr/{pr3.number}" in by_branch["feat/remote-only"].next_step

    assert by_branch["chore/scratch"].state == "local only"
    assert "dirty" in by_branch["chore/scratch"].tree
    assert "commit" in by_branch["chore/scratch"].next_step

    assert by_branch["feat/queued-pr"].owner == "(unassigned)"
    assert by_branch["feat/queued-pr"].state == "queued (#1)"

    # On a feature branch: bare `fm status` preserves single-PR exit code, while
    # `fm status --all` shows the board.
    monkeypatch.setattr(
        "livery.extensions.workflow._verdict.workspace_root", lambda: wt1
    )
    monkeypatch.chdir(wt1)
    single = _invoke_status(wt1)
    assert getattr(single, "exit_code", 0) == EXIT_CI_FAILED

    all_from_branch = _invoke_status(wt1, "--all")
    assert getattr(all_from_branch, "ok", False)
    assert "feat/remote-only" in getattr(all_from_branch, "stdout", "")
