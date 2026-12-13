"""Shared fake-forge and git rig for the submit test suites."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from livery.extensions.workflow._submit import (
    submit_flow,
)
from livery.footman import Failed
from livery.forge import (
    PullRequest,
    Repository,
)
from livery.forge.testing import FakeForge
from workshop_seeds import (  # noqa: F401
    ForgePushes,
    Seeds,
    _seed_home,
    seed_copier,
    wire_pushes,
)

OWNER, NAME = "willemkokke", "livery"

_FAILURES = (SystemExit, Failed)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def _seed(base: Path) -> None:
    """A bare origin and a clone on a feature branch, built once per session."""
    origin = base / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "--initial-branch=main")
    clone = base / "clone"
    _git(
        base,
        "clone",
        str(origin),
        "clone",
    )
    (clone / "seed.txt").write_text("seed\n")
    _git(clone, "add", ".")
    _git(clone, "commit", "-m", "chore: seed")
    _git(clone, "push", "-u", "origin", "main")
    _git(clone, "checkout", "-b", "feat/1-first")
    (clone / "work.txt").write_text("work\n")
    _git(clone, "add", ".")
    _git(clone, "commit", "-m", "feat: the first change")


def _stays(root: Path, cause: str) -> None:
    """The handoff to a fresh process, standing in: it cannot start here.

    A heal hands the submit to a fresh ``fm submit`` on the merged code;
    under test that would exec a real one, so the submit carries on in
    this process, as it does when the handoff cannot start.
    """


@pytest.fixture(name="pushes")
def pushes_fixture(monkeypatch: pytest.MonkeyPatch) -> ForgePushes:
    """The fake forge, with every push through livery.git reaching it."""
    fake = FakeForge()
    fake.create_repo(OWNER, NAME, private=True, description="test")
    return wire_pushes(monkeypatch, fake, OWNER, NAME)


@pytest.fixture(name="rig")
def rig_fixture(
    seeds: Seeds, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pushes: ForgePushes
) -> tuple[FakeForge, Path]:
    """A bare origin, a clone on a feature branch, and the fake."""
    from livery.workshop import _reconcile

    seeds("submit", _seed)
    monkeypatch.setattr(_reconcile, "_reexec", _stays)
    clone = tmp_path / "clone"
    monkeypatch.chdir(clone)
    return pushes.fake, clone


def _repo(fake: FakeForge):
    return fake.repository(OWNER, NAME)


def _pr(fake: FakeForge, number: int = 1) -> PullRequest:
    repo: Repository = _repo(fake)
    pr = repo.pr.get(number)
    assert pr is not None
    return pr


def _submit(fake: FakeForge, root: Path, **kwargs: object):
    # The watch polls through git subprocesses, and a loaded runner
    # (Windows, four workers) spends seconds on a handful of polls.
    # The deadline only has to outlast the polls a test forces; a test
    # that wants the deadline passes its own short timeout.
    defaults: dict[str, object] = {
        "local_check": False,
        "interval": 0,
        "timeout": 60,
    }
    defaults.update(kwargs)
    return submit_flow(_repo(fake), root, **defaults)  # type: ignore[arg-type]
