"""Regression tests for per-package test.pytest verdict attribution (Phase P2)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from livery.extensions.pytest import _runner, _steps
from livery.workshop import Package, PhaseContext
from livery.workshop._phases import _UNIT_SKIPPED, _UNIT_TARGET_VERDICTS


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
            f'name = "demo-{name}"\nextensions = []\n', encoding="utf-8"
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """judge_test marks the unit skipped when suites or runner are absent or omitted."""
    pkg = Package(
        tmp_path / "packages" / "a",
        "packages/a",
        "demo-a",
        (),
        extensions=("python",),
    )
    ctx = PhaseContext(root=tmp_path, packages=(pkg,))

    # 1. No suites selected -> marked skipped.
    monkeypatch.setattr(_steps, "scoped_packages", lambda _c, _s: ())
    monkeypatch.setattr(_steps, "scoped_suite", lambda _c, _s: None)
    flag = [False]
    tok = _UNIT_SKIPPED.set(flag)
    try:
        _steps.judge_test(ctx)
    finally:
        _UNIT_SKIPPED.reset(tok)
    assert flag == [True]

    # 2. No SUITE_RUNNER answer -> marked skipped.
    monkeypatch.setattr(_steps, "scoped_packages", lambda _c, _s: (pkg,))
    monkeypatch.setattr(_steps, "answer", lambda _r, _q: None)
    flag2 = [False]
    tok2 = _UNIT_SKIPPED.set(flag2)
    try:
        _steps.judge_test(ctx)
    finally:
        _UNIT_SKIPPED.reset(tok2)
    assert flag2 == [True]

    # 3. Every suite omitted by test routes -> unit marked skipped + target skipped.
    routed_pkg = Package(
        tmp_path / "packages" / "a",
        "packages/a",
        "demo-a",
        (),
        extensions=("python",),
        test_routes=(object(),),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(_steps, "scoped_packages", lambda _c, _s: (routed_pkg,))
    monkeypatch.setattr(_steps, "answer", lambda _r, _q: lambda *_a, **_kw: None)
    monkeypatch.setattr(_steps, "step_option", lambda *_a, **_kw: True)
    monkeypatch.setattr(_steps, "contributions_for", lambda *_a, **_kw: ())
    monkeypatch.setattr(_steps, "_collected", lambda _s: ("tests/test_a.py",))
    monkeypatch.setattr(
        _steps,
        "filter_routed_files",
        lambda _c, _s, _b, announce=True: ((), ("tests/test_a.py",)),
    )
    flag3 = [False]
    verdicts3: dict[str, str] = {}
    tok3 = _UNIT_SKIPPED.set(flag3)
    vtok3 = _UNIT_TARGET_VERDICTS.set(verdicts3)
    try:
        _steps.judge_test(ctx)
    finally:
        _UNIT_SKIPPED.reset(tok3)
        _UNIT_TARGET_VERDICTS.reset(vtok3)
    assert flag3 == [True]
    assert verdicts3 == {"packages/a": "skipped"}

    # 4. Empty ctx.tests entry skips both routed and unrouted suites.
    ctx_empty_routed = PhaseContext(
        root=tmp_path, packages=(routed_pkg,), tests={"packages/a": ()}
    )
    flag4 = [False]
    verdicts4: dict[str, str] = {}
    tok4 = _UNIT_SKIPPED.set(flag4)
    vtok4 = _UNIT_TARGET_VERDICTS.set(verdicts4)
    try:
        _steps.judge_test(ctx_empty_routed)
    finally:
        _UNIT_SKIPPED.reset(tok4)
        _UNIT_TARGET_VERDICTS.reset(vtok4)
    assert flag4 == [True]
    assert verdicts4 == {"packages/a": "skipped"}

    plain_pkg = Package(
        tmp_path / "packages" / "b",
        "packages/b",
        "demo-b",
        (),
        extensions=("python",),
    )
    monkeypatch.setattr(_steps, "scoped_packages", lambda _c, _s: (plain_pkg,))
    ctx_empty_plain = PhaseContext(
        root=tmp_path, packages=(plain_pkg,), tests={"packages/b": ()}
    )
    flag5 = [False]
    verdicts5: dict[str, str] = {}
    tok5 = _UNIT_SKIPPED.set(flag5)
    vtok5 = _UNIT_TARGET_VERDICTS.set(verdicts5)
    try:
        _steps.judge_test(ctx_empty_plain)
    finally:
        _UNIT_SKIPPED.reset(tok5)
        _UNIT_TARGET_VERDICTS.reset(vtok5)
    assert flag5 == [True]
    assert verdicts5 == {"packages/b": "skipped"}
    assert isinstance(ctx.root, Path)
    assert Any is not None
