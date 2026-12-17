"""Shared birth rig for the new-project test suites."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from livery.forge.testing import FakeForge
from livery.workshop import _new_project as _newborn_module
from livery.workshop._new_project import new_project

#: The hand-off to the newborn's own runner, bound at import, before the
#: module's fixture stubs it for every birth below: the tests of the
#: real function call this.
_REAL_HAND_OFF = _newborn_module._hand_off

ROOT = Path(__file__).resolve().parents[3]

_FAILURES = (BaseException,)


@pytest.fixture(autouse=True, name="_birth_rig")
def birth_rig_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeForge:
    """A fake forge, a bare origin, and a local template source."""
    fake = FakeForge()
    origin = tmp_path / "origin.git"
    origin.mkdir()
    subprocess.run(
        ["git", "init", "-q", "--bare", "--initial-branch=main"],
        cwd=origin,
        check=True,
    )
    monkeypatch.setattr(
        "livery.workshop._new_project._connect", lambda kind, url: (fake, "")
    )
    monkeypatch.setattr(
        "livery.workshop._new_project._clone_url",
        lambda kind, url, owner, name: str(origin),
    )
    monkeypatch.setattr(
        "livery.workshop._governance.assert_configuration",
        lambda root: print("  repository configuration asserted from the contract"),
    )
    from livery import git as git_module
    from livery.workshop import _new_project as birth

    real_git = birth._git
    real_git_run = git_module.run

    def _mirror_push(args: tuple[str, ...]) -> None:
        if args and args[0] == "push":
            for ref in args[1:]:
                if not ref.startswith("-") and ref != "origin":
                    fake.push("acme", "acme-tools", ref)

    def informed(root: Path, *args: str, **kwargs: Any) -> str:
        # The fake never sees a real push; mirror pushes into its
        # branch state so pr.open finds the head, as the forge would.
        out = real_git(root, *args, **kwargs)
        _mirror_push(args)
        return out

    def informed_git_run(root: Path, *args: str, **kwargs: Any) -> str:
        out = real_git_run(root, *args, **kwargs)
        _mirror_push(args)
        return out

    monkeypatch.setattr("livery.workshop._new_project._git", informed)
    monkeypatch.setattr("livery.git.run", informed_git_run)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("livery.workshop._uv.run_uv", lambda *args, root: None)

    # A lock resolves against the published index over the network and
    # installs what it names. Every step of a birth reaches it through
    # one engine, the newborn's first lock and a wired member's alike,
    # so the suite fakes the engine and writes an empty lock.
    def _locked(root: Path, **_flags: object) -> None:
        # A lock of the schema with nothing in it: the sync's renders read
        # it, and a file that is not a lock would refuse there.
        (root / "toolroom.lock").write_text("schema = 1\nhosts = []\n\n[tools]\n")

    monkeypatch.setattr("livery.workshop._tool_tasks.sync_tools", _locked)

    # The finish runs with the runner the newborn's environment holds,
    # which the suite never builds: here it runs in this process.
    monkeypatch.setattr(
        "livery.workshop._new_project._hand_off",
        lambda root, **answers: birth._finish(root, **answers),
    )

    # Nothing in a birth test reaches the network: a fetch that escapes
    # the fakes refuses here, naming its host, instead of reading the
    # live site, whose answers a deploy can change mid-run.
    def offline(address: object, *_args: object, **_kwargs: object) -> object:
        raise AssertionError(f"a birth test reached the network: {address}")

    monkeypatch.setattr("socket.create_connection", offline)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    (tmp_path / "gitconfig").write_text(
        "[user]\n\temail = t@l\n\tname = T\n[init]\n\tdefaultBranch = main\n"
    )
    return fake


def _birth(**overrides: Any) -> None:
    arguments: dict[str, Any] = {
        "folder": "acme-tools",
        "forge": "gitea",
        "owner": "acme",
        "url": "https://forge.acme.example",
    }
    arguments.update(overrides)
    new_project(**arguments)
