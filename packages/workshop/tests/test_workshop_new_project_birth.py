"""Birth end to end: idempotent, interruption-proof, taught refusals."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from livery.forge.testing import FakeForge
from livery.workshop._new_project import new_project
from workshop_installed import skip_unless_installed
from workshop_new_project_rig import (  # noqa: F401
    _FAILURES,
    _REAL_HAND_OFF,
    ROOT,
    _birth,
    birth_rig_fixture,
)


def test_local_touches_no_forge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _never(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("--local must not touch the forge")

    monkeypatch.setattr("livery.workshop._new_project._connect", _never)
    _birth(local=True, owner="")
    out = capsys.readouterr().out
    assert "--local: done" in out and "Skipped" in out
    assert "pushed" not in out


def test_headless_without_owner_refuses_listing_the_answers() -> None:
    with pytest.raises(_FAILURES) as caught:
        _birth(owner="")
    text = str(caught.value)
    assert "--owner" in text and "--local" in text


def test_a_foreign_repository_refuses_before_any_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _birth_rig: FakeForge
) -> None:
    fake = _birth_rig
    fake.create_repo("acme", "acme-tools", private=True, description="foreign")
    # The bare origin gains history this checkout does not know.
    foreign = tmp_path / "foreign"
    subprocess.run(
        ["git", "clone", "-q", str(tmp_path / "origin.git"), str(foreign)],
        check=True,
        env={"GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"), "PATH": "/usr/bin:/bin"},
    )
    (foreign / "theirs.txt").write_text("foreign history\n")
    for args in (
        ["git", "add", "-A"],
        ["git", "commit", "-qm", "foreign"],
        ["git", "push", "-q", "origin", "main"],
    ):
        subprocess.run(
            args,
            cwd=foreign,
            check=True,
            env={
                "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"),
                "PATH": "/usr/bin:/bin",
            },
        )
    with pytest.raises(_FAILURES) as caught:
        _birth()
    assert "already exists on the forge with its own" in str(caught.value)


def test_gitea_without_a_url_teaches() -> None:
    with pytest.raises(_FAILURES) as caught:
        _birth(url="")
    assert "--url" in str(caught.value)


def test_a_bad_name_refuses() -> None:
    with pytest.raises(_FAILURES) as caught:
        _birth(name="Bad Name")
    assert "lowercase" in str(caught.value)


def test_the_extension_arm_scaffolds_a_self_hosting_home(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    skip_unless_installed("python")
    _birth(local=True, owner="", extension="brand")
    root = tmp_path / "acme-tools"
    member = root / "packages" / "brand"
    assert (member / "src" / "acme_tools" / "brand" / "_tasks.py").is_file()
    fragment = member / "src" / "acme_tools" / "brand" / "content" / "fragments"
    assert (fragment / "rules.brand.md").is_file()
    contract = (root / "workshop.toml").read_text()
    # The base is never listed, and the home joins the stock list, all
    # written as their canonical list.
    assert (
        'extensions = ["acme_tools.brand", "basedpyright", "changelog", "coverage",'
        ' "mkdocstrings", "pytest", "python", "ruff", "issues"]' in contract
    )
    pyproject = (member / "pyproject.toml").read_text()
    assert "footman.tasks" in pyproject
    assert '"acme_tools.brand" = "acme_tools.brand._tasks"' in pyproject
    # The member's contract names it; the home's dev group derives it.
    # The convention folds dots to dashes; the namespace keeps its
    # own spelling (acme_tools.brand is acme_tools-brand).
    assert '"acme_tools-brand' in (root / "pyproject.toml").read_text()
    out = capsys.readouterr().out
    assert "extensions: acme_tools.brand self-hosted" in out
    # The resume walks past the scaffold.
    _birth(local=True, owner="", extension="brand", resume=True)
    out = capsys.readouterr().out
    assert "already scaffolded" in out


def test_birth_push_uses_git_auth_env_with_clean_origin_url() -> None:
    """Birth pushes authenticate via origin-scoped git.auth_env, never URL tokens."""
    from livery import git
    from livery.workshop import _new_project

    assert not hasattr(_new_project, "_push_target")
    url = "http://gitea:3000/livery/loop.git"
    env = git.auth_env(url, "t", base_env={})
    assert env["GIT_CONFIG_KEY_0"] == "http.http://gitea:3000.extraHeader"
    assert env["GIT_CONFIG_VALUE_0"].startswith("AUTHORIZATION: Basic ")
    assert git.auth_env(url, "", base_env={}) == {}
    assert git.auth_env("git@gitea:livery/loop.git", "t", base_env={}) == {}


def test_a_newborn_names_the_index_and_holds_a_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A project born here can run its own gate on the machine that bore it.

    The gate's checkers come from the store, which supplies what a lock
    names, and nothing can be locked until the contract names a catalogue
    to resolve against. The birth seeds both, in that order, so the
    sequence a person had to run by hand is the birth's own.
    """
    import tomllib

    from livery.workshop._new_project import PUBLISHED_INDEX

    _birth(local=True)
    contract = (tmp_path / "acme-tools" / "workshop.toml").read_text()
    assert tomllib.loads(contract)["toolroom"] == {"index": PUBLISHED_INDEX}
    # The index is named before the lock is asked for, since the lock
    # resolves against it.
    assert contract.index("[toolroom]") < contract.index("[ci]")
    assert (tmp_path / "acme-tools" / "toolroom.lock").is_file()


def test_the_birth_finishes_with_the_runner_its_environment_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The birth runs inside a task, and a task may not change directory."""
    import sys

    from livery.workshop._pythons import scripts_dir

    # The refusal first: an environment with no runner of its own.
    with pytest.raises(_FAILURES) as caught:
        _REAL_HAND_OFF(tmp_path)
    assert "environment has no fm to finish the birth with" in str(caught.value)
    runner = scripts_dir(tmp_path / ".venv") / (
        "fm.exe" if sys.platform == "win32" else "fm"
    )
    runner.parent.mkdir(parents=True)
    runner.write_text("")
    seen: list[tuple[list[str], object, object]] = []

    def _run(
        argv: list[str], *, cwd: object = None, capture: object = True, **_: object
    ) -> None:
        seen.append((argv, cwd, capture))

    monkeypatch.setattr("livery.footman.run", _run)
    before = Path.cwd()
    _REAL_HAND_OFF(tmp_path, owner="acme", local=True)
    # Inside the project, sharing the console, passing what the
    # contract does not hold.
    argv = [str(runner), "new.project", "--resume", "--owner=acme", "--local"]
    assert seen == [(argv, tmp_path, False)]
    assert Path.cwd() == before


def test_a_resume_inside_the_project_finishes_it_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    skip_unless_installed("workflow")
    # A local birth, then its forge half from inside the project: this
    # process is the project's own runner, so nothing is handed off.
    _birth(local=True)
    root = tmp_path / "acme-tools"

    def _never(root: Path, **answers: object) -> None:
        raise AssertionError("a resume inside the project finishes in place")

    monkeypatch.setattr("livery.workshop._new_project._hand_off", _never)
    monkeypatch.chdir(root)
    capsys.readouterr()
    new_project(resume=True)
    assert "setup PR: opened" in capsys.readouterr().out


def test_a_birth_lists_the_stock_list_and_a_brand_s_own_canonically() -> None:
    from livery.workshop._new_project import birth_extensions

    skip_unless_installed("issues", "mkdocstrings")
    # The fallback first: an App with no builtins of its own is stock,
    # and lists the type checker's extension, the changelog's,
    # coverage's, the site's API reference, which requires the site's,
    # the test runner's, python for the workspace's own tests, and the
    # python formatter's.
    stock = [
        "basedpyright",
        "changelog",
        "coverage",
        "mkdocstrings",
        "pytest",
        "python",
        "ruff",
        "issues",
    ]
    assert birth_extensions(()) == stock
    assert birth_extensions(("footman.profile", "livery.workshop")) == stock
    # A brand's extension joins them in composition order: where it is
    # listed decides nothing.
    assert birth_extensions(("dummy.brandx", "livery.workshop")) == [
        "basedpyright",
        "changelog",
        "coverage",
        "dummy.brandx",
        "mkdocstrings",
        "pytest",
        "python",
        "ruff",
        "issues",
    ]
    # An App that does not carry the base lists its own alone.
    assert birth_extensions(("acme.only",)) == ["acme.only"]
