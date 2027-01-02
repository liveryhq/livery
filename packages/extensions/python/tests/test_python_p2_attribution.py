"""Regression tests for python run_test per-package verdict attribution (Phase P2)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from extensions_python_host import (
    _bind_python_sdk_host as _bind_python_sdk_host,
)
from livery.extensions.python import _backend
from livery.footman import Failed, fail
from livery.workshop._phases import _UNIT_SKIPPED, _UNIT_TARGET_VERDICTS
from livery.workshop_sdk import (
    Package,
    RunContext,
)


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
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: ci_ctx)
    monkeypatch.setattr(
        "livery.workshop._queries.answer",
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
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: None)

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


def test_attribute_session_verdicts_and_pooled_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pooled session failures blame failing pkgs and mark siblings unfinished."""
    import json

    # Direct unit tests for helper branches.
    assert _backend._attribute_session_verdicts((), code=1) == {}
    assert _backend._attribute_session_verdicts(
        ("packages/a", "packages/b"), code=0
    ) == {"packages/a": "green", "packages/b": "green"}
    assert _backend._attribute_session_verdicts(
        ("packages/a", "packages/b"), code=_backend.EXIT_NO_TESTS
    ) == {"packages/a": "skipped", "packages/b": "skipped"}

    # JSON attribution isolates the failing package, including nested paths.
    pkgs = ("packages/forge", "packages/extensions/nanobind", "tests")
    failures_file = tmp_path / "failures.json"
    failures_file.write_text(
        json.dumps(
            {
                "exitstatus": 1,
                "failed": [
                    "packages/extensions/nanobind/tests/test_nanobind_kind.py::test_x",
                    "./packages/extensions/nanobind/tests/test_other.py::test_y",
                    "unrelated/tests/test_ignored.py::test_z",
                    123,
                ],
            }
        ),
        encoding="utf-8",
    )
    assert _backend._attribute_session_verdicts(
        pkgs, code=1, failures_file=failures_file
    ) == {
        "packages/forge": "unfinished",
        "packages/extensions/nanobind": "red",
        "tests": "unfinished",
    }

    # Stdout summary and xdist crash regex fallbacks work without JSON.
    bad_file = tmp_path / "corrupt.json"
    bad_file.write_text("{corrupt", encoding="utf-8")
    assert _backend._attribute_session_verdicts(
        pkgs,
        code=1,
        failures_file=bad_file,
        stdout=(
            "FAILED packages/extensions/nanobind/tests/test_nanobind_kind.py::test_a"
            " - AssertionError\n"
        ),
    ) == {
        "packages/forge": "unfinished",
        "packages/extensions/nanobind": "red",
        "tests": "unfinished",
    }
    non_dict = tmp_path / "list.json"
    non_dict.write_text("[]", encoding="utf-8")
    assert _backend._attribute_session_verdicts(
        pkgs,
        code=1,
        failures_file=non_dict,
        stderr=(
            "worker 'gw1' crashed while running"
            " 'packages/extensions/nanobind/tests/test_nanobind_kind.py::test_wheel'\n"
        ),
    ) == {
        "packages/forge": "unfinished",
        "packages/extensions/nanobind": "red",
        "tests": "unfinished",
    }
    assert _backend._attribute_session_verdicts(
        pkgs, code=1, failures_file=None, stdout="no nodeids here\n"
    ) == dict.fromkeys(pkgs, "red")

    # Longest matching package path wins over a shorter prefix.
    assert (
        _backend._nodeid_owner(
            "packages/extensions/nanobind/tests/test_a.py::test_1",
            ("packages", "packages/extensions/nanobind"),
        )
        == "packages/extensions/nanobind"
    )

    # Pure CI selection="off" batch attributes per-package verdicts.
    p1_dir = tmp_path / "packages" / "forge"
    p2_dir = tmp_path / "packages" / "extensions" / "nanobind"
    (p1_dir / "tests").mkdir(parents=True)
    (p2_dir / "tests").mkdir(parents=True)
    p1 = Package(
        p1_dir,
        "packages/forge",
        "demo-forge",
        (),
        extensions=("python",),
        test_selection="off",
    )
    p2 = Package(
        p2_dir,
        "packages/extensions/nanobind",
        "demo-nanobind",
        (),
        extensions=("python",),
        test_selection="off",
    )
    ci_ctx = RunContext(
        forge="github",
        run_id="99",
        event="pull_request",
        ref="refs/pull/1/merge",
        head_sha="b" * 40,
        base_ref="main",
        head_ref="feat/y",
    )
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: ci_ctx)
    monkeypatch.setattr("livery.workshop._queries.answer", lambda _r, _q: None)

    def _ci_crash(**kw: object) -> object:
        env = kw["env"]
        assert isinstance(env, dict)
        assert _backend.SESSION_FAILURES_VARIABLE in env
        return lambda *_a: SimpleNamespace(
            code=1,
            stdout=(
                "FAILED packages/extensions/nanobind/tests/test_kind.py::test_w"
                " - worker 'gw1' crashed while running"
                " 'packages/extensions/nanobind/tests/test_kind.py::test_w'\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(_backend, "pytest", SimpleNamespace(opts=_ci_crash))
    ci_verdicts: dict[str, str] = {}
    tok_ci = _UNIT_TARGET_VERDICTS.set(ci_verdicts)
    try:
        with pytest.raises(Failed):
            _backend.run_test(packages=(p1, p2), root=tmp_path)
    finally:
        _UNIT_TARGET_VERDICTS.reset(tok_ci)
    assert ci_verdicts == {
        "packages/forge": "unfinished",
        "packages/extensions/nanobind": "red",
    }

    # Desk mixed run reads LIVERY_SESSION_FAILURES on exception.
    p_item, _p_sess = _make_pkgs(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: None)
    monkeypatch.setattr(
        "livery.workshop._queries.answer",
        lambda _r, q: (lambda *_a, **_kw: []) if q == _backend.ITEM_RUNNER else None,
    )

    def _desk_fail(**kw: object) -> object:
        env = kw["env"]
        assert isinstance(env, dict)
        target = Path(env[_backend.SESSION_FAILURES_VARIABLE])
        target.write_text(
            json.dumps(
                {
                    "exitstatus": 1,
                    "failed": [
                        "packages/extensions/nanobind/tests/test_kind.py::test_w"
                    ],
                }
            ),
            encoding="utf-8",
        )

        def _raise(*_a: object) -> object:
            fail("desk session failed")

        return _raise

    monkeypatch.setattr(_backend, "pytest", SimpleNamespace(opts=_desk_fail))
    desk_verdicts: dict[str, str] = {}
    tok_desk = _UNIT_TARGET_VERDICTS.set(desk_verdicts)
    try:
        with pytest.raises(Failed):
            _backend.run_test(packages=(p_item, p1, p2), root=tmp_path)
    finally:
        _UNIT_TARGET_VERDICTS.reset(tok_desk)
    assert desk_verdicts == {
        "packages/forge": "unfinished",
        "packages/extensions/nanobind": "red",
    }


def test_a_released_member_s_tests_import_its_source_in_a_session_of_their_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One session imports one copy of a module, so the two never share one."""
    import os
    from dataclasses import replace

    plain, codec = _make_pkgs(tmp_path)
    codec = replace(codec, use_release=True)
    source = str(codec.directory / "src")
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: None)
    sessions: list[tuple[tuple[str, ...], str]] = []
    items: list[tuple[str, ...]] = []

    def _items(*_args: str, dirs: tuple[str, ...], **_options: object) -> list[str]:
        items.append(dirs)
        return []

    monkeypatch.setattr(
        "livery.workshop._queries.answer",
        lambda _r, q: _items if q == _backend.ITEM_RUNNER else None,
    )

    def _opts(**options: Any) -> Any:
        def _call(*args: str) -> object:
            dirs = tuple(arg for arg in args if arg.startswith("packages/"))
            sessions.append((dirs, options["env"].get("PYTHONPATH", "")))
            return SimpleNamespace(code=0, stdout="", stderr="")

        return _call

    monkeypatch.setattr(_backend, "pytest", SimpleNamespace(opts=_opts))

    # A filtered run is one session, so each package gets its own.
    _backend.run_test("-k", "x", packages=(plain, codec), root=tmp_path)
    assert sessions == [
        ((f"{plain.path}/tests",), ""),
        ((f"{codec.path}/tests",), source),
    ]

    # A test named on the command line decides for its session.
    named = codec.directory / "tests" / "test_named.py"
    named.write_text("")
    target = f"{codec.path}/tests/test_named.py"
    sessions.clear()
    _backend.run_test(target, packages=(plain, codec), root=tmp_path)
    assert sessions == [((target,), source)]
    other = f"{plain.path}/tests"
    sessions.clear()
    _backend.run_test(other, packages=(plain, codec), root=tmp_path)
    assert sessions == [((other,), "")]

    # With no filter its files run one process each, whatever it selects.
    sessions.clear()
    _backend.run_test(packages=(replace(codec, test_selection="off"),), root=tmp_path)
    assert sessions == []
    assert items == [(f"{codec.path}/tests",)]
    assert os.environ.get("PYTHONPATH") is None
