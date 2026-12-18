"""Regression tests for python run_test per-package verdict attribution (Phase P2)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from livery.extensions.python import _backend
from livery.footman import Failed, fail
from livery.workshop import Package, RunContext
from livery.workshop._phases import _UNIT_SKIPPED, _UNIT_TARGET_VERDICTS


def _make_pkgs(tmp_path: Path) -> tuple[Package, Package]:
    item_dir = tmp_path / "packages" / "item_pkg"
    (item_dir / "tests").mkdir(parents=True)
    sess_dir = tmp_path / "packages" / "sess_pkg"
    (sess_dir / "tests").mkdir(parents=True)
    p_item = Package(
        item_dir,
        "packages/item_pkg",
        "demo-item",
        (),
        extensions=("python",),
        test_selection="on",
    )
    p_sess = Package(
        sess_dir,
        "packages/sess_pkg",
        "demo-sess",
        (),
        extensions=("python",),
        test_selection="off",
    )
    return p_item, p_sess


def test_run_test_marks_unit_skipped_when_no_test_directories(tmp_path: Path) -> None:
    """run_test marks the unit skipped when none of the packages has tests/."""
    pkg_dir = tmp_path / "packages" / "notests"
    pkg_dir.mkdir(parents=True)
    pkg = Package(
        pkg_dir, "packages/notests", "demo-notests", (), extensions=("python",)
    )
    flag = [False]
    tok = _UNIT_SKIPPED.set(flag)
    try:
        _backend.run_test(packages=(pkg,), root=tmp_path)
    finally:
        _UNIT_SKIPPED.reset(tok)
    assert flag == [True]


def test_run_test_records_session_package_verdicts_in_ci_and_desk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mixed item + session runs record per-package verdicts for session packages."""
    p_item, p_sess = _make_pkgs(tmp_path)
    ci_ctx = RunContext(
        forge="github",
        run_id="42",
        event="pull_request",
        ref="refs/pull/1/merge",
        head_sha="a" * 40,
        base_ref="main",
        head_ref="feat/x",
    )

    # 1. CI run: item_runner passes, session pytest exits 0 -> session pkg green.
    monkeypatch.setattr("livery.workshop.ci_run", lambda: ci_ctx)
    monkeypatch.setattr(
        "livery.workshop.answer",
        lambda _r, q: (lambda *_a, **_kw: []) if q == _backend.ITEM_RUNNER else None,
    )
    monkeypatch.setattr(
        _backend,
        "pytest",
        SimpleNamespace(
            opts=lambda **_kw: lambda *_a: SimpleNamespace(code=0, stdout="", stderr="")
        ),
    )
    verdicts: dict[str, str] = {}
    tok = _UNIT_TARGET_VERDICTS.set(verdicts)
    try:
        _backend.run_test(packages=(p_item, p_sess), root=tmp_path)
    finally:
        _UNIT_TARGET_VERDICTS.reset(tok)
    assert verdicts == {"packages/sess_pkg": "green"}

    # 2. Desk run: session pytest raises Failed -> session pkg marked red.
    monkeypatch.setattr("livery.workshop.ci_run", lambda: None)

    def _boom(*_a: object) -> object:
        fail("session failed")

    monkeypatch.setattr(_backend, "pytest", SimpleNamespace(opts=lambda **_kw: _boom))
    verdicts_red: dict[str, str] = {}
    tok_red = _UNIT_TARGET_VERDICTS.set(verdicts_red)
    try:
        with pytest.raises(Failed):
            _backend.run_test(packages=(p_item, p_sess), root=tmp_path)
    finally:
        _UNIT_TARGET_VERDICTS.reset(tok_red)
    assert verdicts_red == {"packages/sess_pkg": "red"}

    # 3. Desk run: session pytest succeeds -> session pkg marked green.
    monkeypatch.setattr(
        _backend,
        "pytest",
        SimpleNamespace(
            opts=lambda **_kw: lambda *_a: SimpleNamespace(code=0, stdout="", stderr="")
        ),
    )
    verdicts_ok: dict[str, str] = {}
    tok_ok = _UNIT_TARGET_VERDICTS.set(verdicts_ok)
    try:
        _backend.run_test(packages=(p_item, p_sess), root=tmp_path)
    finally:
        _UNIT_TARGET_VERDICTS.reset(tok_ok)
    assert verdicts_ok == {"packages/sess_pkg": "green"}
