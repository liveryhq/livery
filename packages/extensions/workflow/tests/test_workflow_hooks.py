"""Unit tests for the workflow extension's ``change.send`` and ``sync.branch`` hooks."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from livery import git
from livery.extensions.workflow import _hooks
from livery.footman import Failed
from livery.forge import ForgeError
from livery.forge.testing import FakeForge
from livery.git.testing import seeded
from livery.workshop import ChangeRequest


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def _build_repo_rig(base: Path) -> None:
    bare = base / "origin.git"
    root = base / "ws"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    subprocess.run(["git", "clone", "-q", str(bare), str(root)], check=True)
    _git(root, "config", "user.name", "Tester")
    _git(root, "config", "user.email", "tester@acme.test")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "checkout", "-q", "-b", "main")
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(root, "add", "seed.txt")
    _git(root, "commit", "-q", "-m", "chore: seed")
    _git(root, "push", "-q", "-u", "origin", "main")


def _repo_rig(tmp_path: Path) -> tuple[Path, Path, FakeForge]:
    seeded(_build_repo_rig, tmp_path)
    bare = tmp_path / "origin.git"
    root = tmp_path / "ws"
    fake = FakeForge()
    fake.create_repo("acme", "ws", private=False)
    fake.push("acme", "ws", "main", sha=_git(root, "rev-parse", "HEAD"))
    return root, bare, fake


def test_change_sender_allow_empty_opens_reuses_and_refuses_on_forge_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``allow_empty=True`` opens a setup PR, reuses an open one, and names errors."""
    root, _bare, fake = _repo_rig(tmp_path)
    repo = fake.repository("acme", "ws")
    sender = _hooks.change_sender(root)

    real_run = git.run

    def _mirrored(cwd: Path, *args: str) -> str:
        out = real_run(cwd, *args)
        if args and args[0] == "push":
            branch = args[-1]
            fake.push("acme", "ws", branch, sha=_git(cwd, "rev-parse", branch))
        return out

    monkeypatch.setattr(git, "run", _mirrored)
    req = ChangeRequest(
        branch="chore/setup-check",
        type="chore",
        scope="setup",
        subject="verify gate",
        body="Body text.",
        allow_empty=True,
        repo=repo,
    )
    first = sender(root, req)
    assert first.kind == "pull-request"
    assert first.pr_number == 1
    assert first.reference == "PR #1"
    assert git.current_branch(root) == "main"

    # Second call reuses the already-open pull request without creating another.
    again = sender(root, req)
    assert again.pr_number == 1
    assert again.reference == "already-open:#1"

    # A forge error on open fails cleanly with the setup PR context.
    def _boom(*_a: object, **_k: object) -> object:
        raise ForgeError("500 upstream error", status=500)

    monkeypatch.setattr(repo.pr, "open", _boom)
    with pytest.raises(Failed, match="the setup PR did not open"):
        sender(
            root,
            ChangeRequest(
                branch="chore/second-setup",
                type="chore",
                subject="second",
                allow_empty=True,
                repo=repo,
            ),
        )


def test_change_sender_allow_empty_runs_apply_and_cleans_up_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``allow_empty=True`` stages ``apply`` edits on the setup branch and cleans up."""
    root, _bare, fake = _repo_rig(tmp_path)
    repo = fake.repository("acme", "ws")
    sender = _hooks.change_sender(root)

    real_run = git.run

    def _mirrored(cwd: Path, *args: str) -> str:
        out = real_run(cwd, *args)
        if args and args[0] == "push":
            branch = args[-1]
            fake.push("acme", "ws", branch, sha=_git(cwd, "rev-parse", branch))
        return out

    monkeypatch.setattr(git, "run", _mirrored)

    def _apply_edit(target_root: Path) -> None:
        (target_root / "seed.txt").write_text("updated\n", encoding="utf-8")

    opened = sender(
        root,
        ChangeRequest(
            branch="chore/setup-apply",
            type="chore",
            subject="setup check",
            apply=_apply_edit,
            allow_empty=True,
            repo=repo,
        ),
    )
    assert opened.kind == "pull-request"
    assert opened.pr_number == 1
    assert git.current_branch(root) == "main"
    assert (root / "seed.txt").read_text("utf-8") == "seed\n"
    assert _git(root, "show", "chore/setup-apply:seed.txt") == "updated"

    def _apply_explode(target_root: Path) -> None:
        (target_root / "seed.txt").write_text("dirty\n", encoding="utf-8")
        raise RuntimeError("setup apply failed")

    with pytest.raises(RuntimeError, match="setup apply failed"):
        sender(
            root,
            ChangeRequest(
                branch="chore/setup-fail",
                type="chore",
                subject="setup check",
                apply=_apply_explode,
                allow_empty=True,
                repo=repo,
            ),
        )
    assert git.is_clean(root)
    assert git.current_branch(root) == "main"
    assert (root / "seed.txt").read_text("utf-8") == "seed\n"


def test_change_sender_delivers_pr_and_restores_branch_or_detached_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Standard PR delivery applies, commits, submits, and restores the checkout."""
    root, _bare, fake = _repo_rig(tmp_path)
    repo = fake.repository("acme", "ws")
    sender = _hooks.change_sender(root)

    applied: list[Path] = []
    submitted: list[dict[str, object]] = []

    def _fake_start(target_root: Path, _repo: object, branch: str) -> None:
        _git(target_root, "checkout", "-q", "-b", branch)

    def _fake_submit(
        _repo: object,
        _root: Path,
        *,
        title: str = "",
        armed: bool = False,
        armed_reason: str = "",
        urgent: bool = False,
        local_check: bool = True,
        follow_to_verdict: bool = True,
    ) -> int:
        submitted.append(
            {
                "title": title,
                "armed": armed,
                "armed_reason": armed_reason,
                "urgent": urgent,
                "local_check": local_check,
                "follow_to_verdict": follow_to_verdict,
            }
        )
        return 7

    monkeypatch.setattr("livery.extensions.workflow._start.fetch_base", lambda _r: None)
    monkeypatch.setattr("livery.extensions.workflow._start.start_here", _fake_start)
    monkeypatch.setattr("livery.extensions.workflow._submit.submit_flow", _fake_submit)

    def _mutate(target_root: Path) -> None:
        applied.append(target_root)
        (target_root / "changed.txt").write_text("v1\n", encoding="utf-8")

    result = sender(
        root,
        ChangeRequest(
            branch="chore/auto-update",
            type="chore",
            scope="ci",
            subject="auto update",
            body="details",
            armed=True,
            armed_reason="auto",
            urgent=True,
            local_check=False,
            apply=_mutate,
            repo=repo,
        ),
    )
    assert applied == [root]
    assert result.kind == "pull-request"
    assert result.pr_number == 7
    assert result.armed is True
    assert submitted[0]["title"] == "chore(ci): auto update"
    assert submitted[0]["urgent"] is True
    assert git.current_branch(root) == "main"
    assert "back on main" in capsys.readouterr().out

    # Detached HEAD checkout restores to detached HEAD and cleans a dirty tree on error.
    head = git.head_sha(root)
    _git(root, "checkout", "-q", "--detach", head)

    def _dirty_fail(target_root: Path) -> None:
        (target_root / "seed.txt").write_text("dirty\n", encoding="utf-8")
        raise RuntimeError("apply exploded")

    with pytest.raises(RuntimeError, match="apply exploded"):
        sender(
            root,
            ChangeRequest(
                branch="chore/failing-update",
                type="chore",
                subject="failing",
                apply=_dirty_fail,
                repo=repo,
            ),
        )
    assert git.is_clean(root)
    assert git.current_branch(root) == ""
    assert git.head_sha(root) == head
    assert "detached as before" in capsys.readouterr().out


def test_sync_branch_hooks_skips_dirty_or_up_to_date_branches(tmp_path: Path) -> None:
    """``sync_branch_hooks`` leaves dirty and unmerged current branches alone."""
    root, _bare, _fake = _repo_rig(tmp_path)
    (hook,) = _hooks.sync_branch_hooks(root)

    _git(root, "checkout", "-q", "-b", "feat/work")
    _git(root, "push", "-q", "-u", "origin", "feat/work")
    assert hook(root, "feat/work") is False

    (root / "seed.txt").write_text("dirty\n", encoding="utf-8")
    assert hook(root, "feat/work") is False
