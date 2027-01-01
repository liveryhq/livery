"""The guard plugin: bare pytest refuses; --as-livery and LIVERY_PYTEST admit."""

from __future__ import annotations

import os
import subprocess
import sys
from importlib.metadata import entry_points
from pathlib import Path
from types import SimpleNamespace

import pytest

from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
)
from livery.extensions.pytest import _guard


class _Config:
    def __init__(self, *, help_flag: bool = False, as_livery: bool = False) -> None:
        self._values = {"help": help_flag, _guard.FLAG: as_livery}

    def getoption(self, name: str, default: object = False) -> object:
        return self._values.get(name, default)


def test_a_bare_run_refuses_with_the_commands_that_wrap_pytest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Refusal first: neither --as-livery nor LIVERY_PYTEST stops collection
    # in unit form and in a real subprocess.
    monkeypatch.delenv(_guard.VARIABLE, raising=False)
    with pytest.raises(pytest.UsageError, match="fm test"):
        _guard.pytest_configure(_Config())  # type: ignore[arg-type]

    suite = tmp_path / "test_sample.py"
    suite.write_text("def test_one() -> None:\n    assert True\n")
    scrubbed = {k: v for k, v in os.environ.items() if k != _guard.VARIABLE}
    bare = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-n",
            "0",
            str(suite),
        ],
        cwd=tmp_path,
        env=scrubbed,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bare.returncode == 4, bare.stdout + bare.stderr
    assert "fm test" in bare.stderr and _guard.FLAG in bare.stderr


def test_help_still_prints_usage_and_lists_the_option(tmp_path: Path) -> None:
    _guard.pytest_configure(_Config(help_flag=True))  # type: ignore[arg-type]
    scrubbed = {k: v for k, v in os.environ.items() if k != _guard.VARIABLE}
    shown = subprocess.run(
        [sys.executable, "-m", "pytest", "--help"],
        cwd=tmp_path,
        env=scrubbed,
        capture_output=True,
        text=True,
        check=False,
    )
    assert shown.returncode == 0, shown.stdout + shown.stderr
    assert _guard.FLAG in shown.stdout


def test_as_livery_admits_the_run_and_exports_the_variable_for_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(_guard.VARIABLE, raising=False)
    _guard.pytest_configure(_Config(as_livery=True))  # type: ignore[arg-type]
    assert os.environ.get(_guard.VARIABLE) == "1"

    # End-to-end: --as-livery passes a real subprocess run, and the test
    # itself sees LIVERY_PYTEST=1 so nested pytest calls inherit it.
    suite = tmp_path / "test_admitted.py"
    suite.write_text(
        "import os\n\n\n"
        f"def test_inherits() -> None:\n"
        f"    assert os.environ.get({_guard.VARIABLE!r}) == '1'\n"
    )
    scrubbed = {k: v for k, v in os.environ.items() if k != _guard.VARIABLE}
    admitted = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-n",
            "0",
            _guard.FLAG,
            str(suite),
        ],
        cwd=tmp_path,
        env=scrubbed,
        capture_output=True,
        text=True,
        check=False,
    )
    assert admitted.returncode == 0, admitted.stdout + admitted.stderr


def test_the_environment_variable_admits_without_the_option(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_guard.VARIABLE, "1")
    _guard.pytest_configure(_Config())  # type: ignore[arg-type]
    assert os.environ.get(_guard.VARIABLE) == "1"


def test_addoption_registers_as_livery_and_the_plugin_rides_pytest11() -> None:
    added: list[tuple[tuple[object, ...], dict[str, object]]] = []
    inis: list[tuple[tuple[object, ...], dict[str, object]]] = []
    parser = SimpleNamespace(
        addoption=lambda *args, **kwargs: added.append((args, kwargs)),
        addini=lambda *args, **kwargs: inis.append((args, kwargs)),
    )
    # With cacheprovider loaded, cache_dir is owned by pytest itself.
    pm_with_cache = SimpleNamespace(has_plugin=lambda name: name == "cacheprovider")
    _guard.pytest_addoption(parser, pm_with_cache)  # type: ignore[arg-type]
    assert len(added) == 1
    assert added[0][0] == (_guard.FLAG,)
    assert added[0][1]["action"] == "store_true"
    assert added[0][1]["default"] is False
    assert inis == []

    # With cacheprovider disabled, guard registers cache_dir so strict_config passes.
    pm_no_cache = SimpleNamespace(has_plugin=lambda _name: False)
    _guard.pytest_addoption(parser, pm_no_cache)  # type: ignore[arg-type]
    assert len(inis) == 1
    assert inis[0][0][0] == "cache_dir"

    names = {ep.value for ep in entry_points(group="pytest11")}
    assert "livery.extensions.pytest._guard" in names


def test_runtest_teardown_unseals_read_only_directories_in_tmp_path(
    tmp_path: Path,
) -> None:
    import stat

    sealed = tmp_path / "sealed"
    sealed.mkdir()
    sealed.chmod(0o555)
    try:
        _guard.pytest_runtest_teardown(SimpleNamespace())  # type: ignore[arg-type]
        _guard.pytest_runtest_teardown(
            SimpleNamespace(funcargs={"tmp_path": tmp_path / "absent"})  # type: ignore[arg-type]
        )
        _guard.pytest_runtest_teardown(
            SimpleNamespace(funcargs={"tmp_path": tmp_path})  # type: ignore[arg-type]
        )
        assert bool(sealed.stat().st_mode & stat.S_IWUSR)
    finally:
        sealed.chmod(0o755)
