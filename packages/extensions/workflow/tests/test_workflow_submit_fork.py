"""Fork checkout detection and fork-aware ``fm submit`` behaviour."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from livery import git
from livery.extensions.workflow._submit import submit_flow
from livery.footman import Failed
from livery.forge.testing import FakeForge
from livery.git.testing import seeded
from livery.workshop._forge_lane import ForkContext, fork_context, origin_owner

UPSTREAM_OWNER = "willemkokke"
FORK_OWNER = "contrib"
REPO_NAME = "demo"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def _wire_fork_pushes(
    monkeypatch: pytest.MonkeyPatch, fake: FakeForge, owner: str, name: str
) -> None:
    """Mirror git pushes to ``origin`` into *fake*'s fork repository."""
    real_push = git.push
    real_push_force = git.push_force

    def push(
        root: Path, branch: str, *, remote: str = "origin", force: bool = False
    ) -> None:
        real_push(root, branch, remote=remote, force=force)
        sha = git.head_sha(root)
        fake.push(owner, name, branch, sha=sha)

    def push_force(root: Path, branch: str) -> None:
        real_push_force(root, branch)
        sha = git.head_sha(root)
        fake.push(owner, name, branch, sha=sha)

    monkeypatch.setattr(git, "push", push)
    monkeypatch.setattr(git, "push_force", push_force)


def _seed_fork_rig(base: Path, *, contract_owner: str) -> None:
    upstream_bare = base / "upstream.git"
    fork_bare = base / "fork.git"
    upstream_bare.mkdir(parents=True)
    fork_bare.mkdir(parents=True)
    _git(upstream_bare, "init", "--bare", "--initial-branch=main")
    _git(fork_bare, "init", "--bare", "--initial-branch=main")

    seed = base / "seed"
    _git(base, "clone", str(upstream_bare), str(seed))
    (seed / "workshop.toml").write_text(
        f'[forge]\nkind = "github"\nowner = "{contract_owner}"\n',
        encoding="utf-8",
    )
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "chore: seed")
    _git(seed, "push", "-u", "origin", "main")
    _git(seed, "push", str(fork_bare), "main:main")

    clone = base / "clone"
    _git(base, "clone", str(fork_bare), str(clone))


def _build_fork_rig(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    add_upstream_remote: bool = True,
    upstream_url: str = f"https://github.com/{UPSTREAM_OWNER}/{REPO_NAME}.git",
    fork_url: str = f"https://github.com/{FORK_OWNER}/{REPO_NAME}.git",
    contract_owner: str = UPSTREAM_OWNER,
) -> tuple[FakeForge, Path, Path, Path]:
    """Create bare upstream + fork repos, a contributor clone, and a FakeForge."""
    seeded(_seed_fork_rig, tmp_path, contract_owner=contract_owner)
    upstream_bare = tmp_path / "upstream.git"
    fork_bare = tmp_path / "fork.git"
    seed_sha = _git(tmp_path / "seed", "rev-parse", "HEAD")
    clone = tmp_path / "clone"
    # Point origin (and optionally upstream) at realistic forge URLs while
    # routing actual git fetch/push locally via git's insteadOf config.
    _git(clone, "remote", "set-url", "origin", fork_url)
    _git(clone, "config", f"url.{fork_bare}.insteadOf", fork_url)
    if add_upstream_remote:
        _git(clone, "remote", "add", "upstream", upstream_url)
        _git(clone, "config", f"url.{upstream_bare}.insteadOf", upstream_url)
        _git(clone, "fetch", "upstream")

    fake = FakeForge(user=FORK_OWNER)
    fake.create_repo(contract_owner, REPO_NAME, private=False)
    fake.push(contract_owner, REPO_NAME, "main", sha=seed_sha)
    if FORK_OWNER.casefold() != contract_owner.casefold():
        fake.fork_repo(contract_owner, REPO_NAME, into=FORK_OWNER)
    _wire_fork_pushes(monkeypatch, fake, FORK_OWNER, REPO_NAME)

    return fake, clone, upstream_bare, fork_bare


# --- Refusals first ----------------------------------------------------------


def test_fork_submit_refuses_armed_before_push_naming_both_remotes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, clone, _up, fork_bare = _build_fork_rig(tmp_path, monkeypatch)
    _git(clone, "checkout", "-b", "feat/fork-arm")
    (clone / "change.txt").write_text("hi\n", encoding="utf-8")
    _git(clone, "add", ".")
    _git(clone, "commit", "-m", "feat: fork arm test")

    upstream_repo = fake.repository(UPSTREAM_OWNER, REPO_NAME)
    with pytest.raises(Failed) as err:
        submit_flow(
            upstream_repo,
            clone,
            armed=True,
            local_check=False,
            follow_to_verdict=False,
        )
    message = str(err.value)
    assert FORK_OWNER in message
    assert UPSTREAM_OWNER in message
    assert "upstream" in message
    assert "--no-armed" in message
    # Refused before push or PR open.
    assert upstream_repo.pr.list(state="all") == ()
    assert "feat/fork-arm" not in _git(fork_bare, "branch")


def test_fork_submit_refuses_when_no_commits_beyond_upstream_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, clone, _up, _fk = _build_fork_rig(tmp_path, monkeypatch)
    _git(clone, "checkout", "-b", "feat/empty")

    upstream_repo = fake.repository(UPSTREAM_OWNER, REPO_NAME)
    with pytest.raises(Failed) as err:
        submit_flow(
            upstream_repo,
            clone,
            armed=False,
            local_check=False,
            follow_to_verdict=False,
        )
    assert "upstream/main" in str(err.value)


# --- Fork detection ----------------------------------------------------------


def test_fork_context_detects_fork_same_owner_and_nested_gitlab_groups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, clone_fork, _, _ = _build_fork_rig(
        tmp_path / "with-upstream", monkeypatch, add_upstream_remote=True
    )
    assert fork_context(clone_fork) == ForkContext(
        is_fork=True,
        fork_owner=FORK_OWNER,
        upstream_owner=UPSTREAM_OWNER,
        base_remote="upstream",
    )

    _, clone_no_up, _, _ = _build_fork_rig(
        tmp_path / "no-upstream", monkeypatch, add_upstream_remote=False
    )
    assert fork_context(clone_no_up) == ForkContext(
        is_fork=True,
        fork_owner=FORK_OWNER,
        upstream_owner=UPSTREAM_OWNER,
        base_remote="origin",
    )

    # Same owner (different casing) is not a fork.
    _, clone_same, _, _ = _build_fork_rig(
        tmp_path / "same-owner",
        monkeypatch,
        fork_url=f"https://github.com/WillemKokke/{REPO_NAME}.git",
    )
    assert fork_context(clone_same).is_fork is False

    # GitLab nested group path parses cleanly.
    _git(
        clone_fork,
        "remote",
        "set-url",
        "origin",
        "https://gitlab.example.com/team/sub/demo.git",
    )
    assert origin_owner(clone_fork) == "team/sub"
    assert fork_context(clone_fork).fork_owner == "team/sub"


# --- Happy paths -------------------------------------------------------------


def test_fork_submit_pushes_to_fork_diffs_upstream_and_reuses_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, clone, upstream_bare, fork_bare = _build_fork_rig(tmp_path, monkeypatch)

    # Advance upstream/main ahead of fork's main to prove diff uses upstream/main.
    up_work = tmp_path / "up-work"
    _git(tmp_path, "clone", str(upstream_bare), str(up_work))
    (up_work / "upstream-only.txt").write_text("from upstream\n", encoding="utf-8")
    _git(up_work, "add", ".")
    _git(up_work, "commit", "-m", "chore: upstream advance")
    _git(up_work, "push", "origin", "main")
    up_main_sha = _git(up_work, "rev-parse", "HEAD")
    fake.push(UPSTREAM_OWNER, REPO_NAME, "main", sha=up_main_sha)

    # Cut contributor branch from updated upstream/main (not stale fork origin/main).
    _git(clone, "fetch", "upstream")
    _git(clone, "checkout", "-b", "feat/fork-happy", "upstream/main")
    (clone / "contrib.txt").write_text("hello from contributor\n", encoding="utf-8")
    _git(clone, "add", ".")
    _git(clone, "commit", "-m", "feat: contributor change")
    first_sha = _git(clone, "rev-parse", "HEAD")

    # Also open an upstream PR with the same branch name to prove no collision.
    upstream_repo = fake.repository(UPSTREAM_OWNER, REPO_NAME)
    fake.push(UPSTREAM_OWNER, REPO_NAME, "feat/fork-happy", sha=up_main_sha)
    same_name_up_pr = upstream_repo.pr.open(
        "feat/fork-happy", "main", "feat: unrelated upstream branch"
    )

    pr_num = submit_flow(
        upstream_repo,
        clone,
        armed=False,
        local_check=False,
        follow_to_verdict=False,
    )
    assert pr_num != same_name_up_pr.number
    # Branch pushed to fork, NOT upstream bare repo.
    assert "feat/fork-happy" in _git(fork_bare, "branch")
    assert "feat/fork-happy" not in _git(upstream_bare, "branch")

    pr = upstream_repo.pr.get(pr_num)
    assert pr is not None
    assert pr.head_sha == first_sha
    assert pr.title == "feat: contributor change"

    # Follow-up commit on the same branch reuses the fork PR.
    (clone / "contrib.txt").write_text("second revision\n", encoding="utf-8")
    _git(clone, "add", ".")
    _git(clone, "commit", "-m", "fix: address review")
    second_sha = _git(clone, "rev-parse", "HEAD")

    reused = submit_flow(
        upstream_repo,
        clone,
        armed=False,
        local_check=False,
        follow_to_verdict=False,
    )
    assert reused == pr_num
    assert (
        fake._repos[(FORK_OWNER, REPO_NAME)].branches["feat/fork-happy"] == second_sha
    )


def test_fork_submit_without_upstream_remote_still_opens_cross_repo_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, clone, _up, _fk = _build_fork_rig(
        tmp_path, monkeypatch, add_upstream_remote=False
    )
    _git(clone, "checkout", "-b", "feat/no-upstream-remote")
    (clone / "change.txt").write_text("hi\n", encoding="utf-8")
    _git(clone, "add", ".")
    _git(clone, "commit", "-m", "feat: submit without upstream remote")

    upstream_repo = fake.repository(UPSTREAM_OWNER, REPO_NAME)
    pr_num = submit_flow(
        upstream_repo,
        clone,
        armed=False,
        local_check=False,
        follow_to_verdict=False,
    )
    found = upstream_repo.pr.find_by_head(
        "feat/no-upstream-remote", head_repo=FORK_OWNER
    )
    assert found is not None and found.number == pr_num
