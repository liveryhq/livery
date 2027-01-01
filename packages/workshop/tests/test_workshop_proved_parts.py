"""Tests for the extension-agnostic proved-parts store and proved unit keys."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from livery import git
from livery.git.testing import seeded
from livery.workshop import Package, _proved, _series, _steps
from livery.workshop._influence import InputEntry, Inputs
from livery.workshop._phases import PhaseContext
from livery.workshop._proved import (
    PROVED_PARTS,
    proved_parts_prefixes,
    proved_parts_series,
    proved_unit_key,
    proved_unit_keys,
    put_proved_part,
    read_proved_part,
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def _build_repo(base: Path) -> None:
    origin = base / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-q")
    work = base / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test")
    _git(work, "remote", "add", "origin", str(origin))
    (work / "pyproject.toml").write_text(
        '[project]\nname = "w"\nrequires-python = ">=3.14"\n'
    )
    (work / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python"]\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.14"]\n'
    )
    pkg = work / "packages" / "alpha"
    (pkg / "src" / "alpha").mkdir(parents=True)
    (pkg / "tests").mkdir()
    (pkg / "src" / "alpha" / "mod.py").write_text("x = 1\n")
    (pkg / "tests" / "test_mod.py").write_text("def test_x():\n    assert True\n")
    (pkg / "workshop.toml").write_text('name = "alpha"\n')
    (pkg / "pyproject.toml").write_text('[project]\nname = "alpha"\nversion = "0"\n')
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "init")
    _git(work, "push", "-q", "-u", "origin", "main")


def _repo(tmp_path: Path) -> Path:
    seeded(_build_repo, tmp_path)
    work = tmp_path / "work"
    return work


def test_proved_parts_are_opaque_and_separate_from_proved_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parts live under proved-parts/, separate from proved/, and stay opaque."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    work = _repo(tmp_path)
    assert PROVED_PARTS in _series.BASE
    series = proved_parts_series("myext", "main", "check-ubuntu-latest-3.14")
    assert series.ref.startswith(f"{git.NAMESPACE}proved-parts/myext/main/")
    assert not series.ref.startswith(_proved.FAMILY.prefix)
    assert proved_parts_prefixes("myext", ("feat/a", "main")) == (
        f"{git.NAMESPACE}proved-parts/myext/feat-a/",
        f"{git.NAMESPACE}proved-parts/myext/main/",
    )

    # Validation refusals come before writes.
    assert "extension" in put_proved_part(
        work,
        extension="",
        base="main",
        leg="check-ubuntu-latest-3.14",
        unit="packages/alpha",
        row_key="a" * 64,
        payload={"opaque": 1},
    )
    assert "base" in put_proved_part(
        work,
        extension="myext",
        base="",
        leg="check-ubuntu-latest-3.14",
        unit="packages/alpha",
        row_key="a" * 64,
        payload={"opaque": 1},
    )
    assert "leg" in put_proved_part(
        work,
        extension="myext",
        base="main",
        leg="",
        unit="packages/alpha",
        row_key="a" * 64,
        payload={"opaque": 1},
    )
    assert "unit" in put_proved_part(
        work,
        extension="myext",
        base="main",
        leg="check-ubuntu-latest-3.14",
        unit="",
        row_key="a" * 64,
        payload={"opaque": 1},
    )

    # Round-trip opaque payload under matching key; mismatched key returns None.
    payload = {"custom-format": 7, "nested": ["a", "b"]}
    assert (
        put_proved_part(
            work,
            extension="myext",
            base="main",
            leg="check-ubuntu-latest-3.14",
            unit="packages/alpha",
            row_key="a" * 64,
            payload=payload,
        )
        == ""
    )
    assert (
        read_proved_part(
            work,
            extension="myext",
            base="main",
            leg="check-ubuntu-latest-3.14",
            unit="packages/alpha",
            row_key="a" * 64,
        )
        == payload
    )
    assert (
        read_proved_part(
            work,
            extension="myext",
            base="main",
            leg="check-ubuntu-latest-3.14",
            unit="packages/alpha",
            row_key="b" * 64,
        )
        is None
    )
    assert (
        read_proved_part(
            work,
            extension="",
            base="main",
            leg="check-ubuntu-latest-3.14",
            unit="packages/alpha",
            row_key="a" * 64,
        )
        is None
    )

    # Asking the proved family lists nothing: parts live on their own refs.
    assert _proved.FAMILY.listed(_proved_store(work)) == []


def _proved_store(work: Path) -> git.StateStore:
    from livery.workshop import state_store

    return state_store(work)


def test_proved_unit_key_matches_single_step_and_combines_multiple_steps(
    tmp_path: Path,
) -> None:
    """One test step gives its exact fingerprint; two combine deterministically."""
    work = _repo(tmp_path)
    alpha = Package(
        directory=work / "packages" / "alpha",
        path="packages/alpha",
        name="alpha",
        depends=(),
        extensions=("python",),
    )
    # Without steps registered, key is empty.
    state = _steps.snapshot()
    try:
        _steps.restore({})
        assert proved_unit_key(work, (alpha,), "packages/alpha") == ""
        assert proved_unit_keys(work, (alpha,), ()) == {}

        step_one = _steps.StepRecord(
            step="one",
            phase="test",
            run=lambda _ctx: None,
            scope=_steps.PACKAGE,
            extensions=("python",),
            inputs=Inputs(
                reads=(InputEntry(category="source"), InputEntry(category="test"))
            ),
        )
        step_two = _steps.StepRecord(
            step="two",
            phase="test",
            run=lambda _ctx: None,
            scope=_steps.PACKAGE,
            extensions=("python",),
            inputs=Inputs(reads=(InputEntry(category="source"),)),
        )
        ctx = PhaseContext(root=work, packages=(alpha,))
        _steps.register_step(step_one)
        expected = _proved.step_fingerprint(step_one, ctx, "packages/alpha")
        assert proved_unit_key(work, (alpha,), "packages/alpha") == expected
        assert proved_unit_key(work, (alpha,), "packages/missing") == ""

        _steps.register_step(step_two)
        combined = proved_unit_key(work, (alpha,), "packages/alpha")
        assert len(combined) == 64
        assert combined != _proved.step_fingerprint(step_one, ctx, "packages/alpha")
        assert combined != _proved.step_fingerprint(step_two, ctx, "packages/alpha")
    finally:
        _steps.restore(state)


def test_workspace_without_extension_has_no_parts_in_current_keys(
    tmp_path: Path,
) -> None:
    """An unlisted extension is absent from current_parts_keys."""
    work = _repo(tmp_path)
    keys = _proved.current_parts_keys(work)
    assert keys == {("python", "main", "test-ubuntu-latest-3-14")}
