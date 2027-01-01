"""Regression tests for per-package test.pytest verdict attribution (Phase P2)."""

from __future__ import annotations

from pathlib import Path

import pytest

from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
)
from livery.extensions.pytest import _runner, _steps
from livery.workshop import PhaseContext
from livery.workshop._phases import _UNIT_SKIPPED, _UNIT_TARGET_VERDICTS
from livery.workshop_sdk import Package


def test_record_package_verdicts_attributes_red_green_and_skipped(
    tmp_path: Path,
) -> None:
    """Each package gets its own verdict from its items (red > green > skipped)."""
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n', encoding="utf-8"
    )
    for name in ("a", "b", "c"):
        pkg_dir = tmp_path / "packages" / name
        (pkg_dir / "tests").mkdir(parents=True)
        (pkg_dir / "workshop.toml").write_text(
            f'name = "demo-{name}"\n', encoding="utf-8"
        )
    (tmp_path / "tests").mkdir()

    items = (
        "packages/a/tests/test_pass.py",
        "packages/a/tests/test_proved_skipped.py",
        "packages/b/tests/test_fail.py",
        "packages/c/tests/test_empty.py",
        "unowned/test_orphan.py",
    )
    outcomes = (
        _runner.ItemOutcome(
            item="packages/a/tests/test_pass.py",
            code=0,
            collected=True,
            verdict="green",
            stdout="",
            stderr="",
            read_set=None,
            duration=0.1,
        ),
        _runner.ItemOutcome(
            item="packages/b/tests/test_fail.py",
            code=1,
            collected=True,
            verdict="red",
            stdout="",
            stderr="",
            read_set=None,
            duration=0.1,
        ),
        _runner.ItemOutcome(
            item="packages/c/tests/test_empty.py",
            code=5,
            collected=False,
            verdict="skipped",
            stdout="",
            stderr="",
            read_set=None,
            duration=0.1,
        ),
    )

    recorded: dict[str, str] = {}
    token = _UNIT_TARGET_VERDICTS.set(recorded)
    try:
        _runner._record_package_verdicts(tmp_path, items, outcomes)
    finally:
        _UNIT_TARGET_VERDICTS.reset(token)

    assert recorded == {
        "packages/a": "green",
        "packages/b": "red",
        "packages/c": "skipped",
    }

    # Empty workspace / no packages returns cleanly without recording.
    empty = tmp_path / "empty"
    empty.mkdir()
    recorded_empty: dict[str, str] = {}
    token2 = _UNIT_TARGET_VERDICTS.set(recorded_empty)
    try:
        _runner._record_package_verdicts(empty, ("unowned/test_x.py",), ())
    finally:
        _UNIT_TARGET_VERDICTS.reset(token2)
    assert recorded_empty == {}

    # All items outside known packages records nothing.
    recorded_none: dict[str, str] = {}
    token3 = _UNIT_TARGET_VERDICTS.set(recorded_none)
    try:
        _runner._record_package_verdicts(tmp_path, ("outside/test_x.py",), ())
    finally:
        _UNIT_TARGET_VERDICTS.reset(token3)
    assert recorded_none == {}


def test_discover_suites_handles_corrupt_contract_and_suite_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_discover_suites fails open when discovery raises ValueError/OSError."""
    (tmp_path / "packages").mkdir()
    monkeypatch.setattr(
        _runner,
        "discover_packages",
        lambda _r: (_ for _ in ()).throw(ValueError("bad")),
    )
    monkeypatch.setattr(
        _runner,
        "workspace_suite",
        lambda _r: (_ for _ in ()).throw(OSError("unreadable")),
    )
    assert _runner._discover_suites(tmp_path) == ()


def test_judge_test_marks_skipped_when_nothing_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """judge_test marks the unit skipped when suites or runner are absent or omitted."""
    from livery.workshop import _steps as registry
    from livery.workshop._extensions import declaration, register_declared
    from livery.workshop._sdk_host import invoke_step_body

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["pytest", "python"]\n',
        encoding="utf-8",
    )
    found = declaration("pytest")
    assert found is not None
    state = registry.snapshot()
    request.addfinalizer(lambda: registry.restore(state))
    register_declared("pytest", found.additions)
    step = registry.step_for("test.pytest")

    def _run(ctx: PhaseContext) -> tuple[bool, dict[str, str]]:
        skipped = [False]
        verdicts: dict[str, str] = {}
        skip_token = _UNIT_SKIPPED.set(skipped)
        verdict_token = _UNIT_TARGET_VERDICTS.set(verdicts)
        try:
            invoke_step_body(ctx, step, _steps.judge_test)
        finally:
            _UNIT_SKIPPED.reset(skip_token)
            _UNIT_TARGET_VERDICTS.reset(verdict_token)
        return skipped[0], verdicts

    pkg_dir = tmp_path / "packages" / "a"
    (pkg_dir / "tests").mkdir(parents=True)
    (pkg_dir / "tests" / "test_a.py").write_text("def test_a(): pass\n")
    pkg = Package(pkg_dir, "packages/a", "demo-a", (), extensions=("python",))

    # 1. No suite in the run.
    assert _run(PhaseContext(root=tmp_path, packages=()))[0]

    # 2. Nothing answers with a runner.
    with monkeypatch.context() as patched:
        patched.setattr(_steps, "ask", lambda _r, _q: None)
        assert _run(PhaseContext(root=tmp_path, packages=(pkg,)))[0]

    # 3. The run names the package with no test file of it.
    empty = PhaseContext(root=tmp_path, packages=(pkg,), tests={"packages/a": ()})
    assert _run(empty) == (True, {"packages/a": "skipped"})
