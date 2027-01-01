"""The context plugin: quiet outside pooled metered runs, one context per test file."""

from __future__ import annotations

import json
import sys
from importlib.metadata import entry_points
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import coverage
import pytest
from coverage.exceptions import CoverageException

from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
)
from livery.extensions.pytest import _contexts


class _Item:
    def __init__(self, nodeid: str = "packages/x/tests/test_mod.py::test_one") -> None:
        self.nodeid = nodeid


class _Meter:
    def __init__(self, *, started: bool = True) -> None:
        self.started = started
        self.contexts: list[str] = []

    def switch_context(self, context: str) -> str | None:
        if not self.started:
            raise CoverageException("Cannot switch context, coverage is not started")
        self.contexts.append(context)
        return None


def _reset_context_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_contexts, "_active_meter", None)
    monkeypatch.setattr(_contexts, "_active_context", "")
    monkeypatch.setattr(_contexts, "_stay_in_file", False)


def test_without_coverage_installed_the_plugin_finds_no_meter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The plugin loads in every pytest the venv starts, and a workspace
    # that lists no coverage installs none: armed by hand there, it
    # imports nothing it lacks. The import fails for the call alone, so
    # the meter of a measured run around this test is left alone.
    _reset_context_state(monkeypatch)
    monkeypatch.setenv(_contexts.ARMED, "pyproject.toml")
    monkeypatch.delenv(_contexts.DISABLED_IN_ITEM_MODE, raising=False)
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "coverage", None)
        assert _contexts._meter() is None


def test_without_a_process_meter_every_hook_is_quiet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _reset_context_state(monkeypatch)
    monkeypatch.setenv(_contexts.ARMED, "pyproject.toml")
    monkeypatch.delenv(_contexts.DISABLED_IN_ITEM_MODE, raising=False)
    monkeypatch.delattr(coverage.process_startup, "coverage", raising=False)
    item = _Item()
    _contexts.pytest_runtest_setup(item)  # type: ignore[arg-type]
    _contexts.pytest_runtest_teardown(item, None)  # type: ignore[arg-type]
    _contexts.pytest_runtest_logfinish(item.nodeid, None)
    _contexts.pytest_sessionfinish(None, 0)  # type: ignore[arg-type]


def test_an_unarmed_run_leaves_even_a_present_meter_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # pytest-cov's own workers carry a meter of their own; only a run
    # armed by coverage's variable is this plugin's to name.
    _reset_context_state(monkeypatch)
    monkeypatch.delenv(_contexts.ARMED, raising=False)
    monkeypatch.delenv(_contexts.DISABLED_IN_ITEM_MODE, raising=False)
    meter = _Meter()
    monkeypatch.setattr(coverage.process_startup, "coverage", meter, raising=False)
    _contexts.pytest_runtest_setup(_Item())  # type: ignore[arg-type]
    assert meter.contexts == []


def test_item_mode_disables_dynamic_context_switching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each per-item subprocess runs one test file into its own database,
    # so dynamic context switching is disabled whenever LIVERY_OBSERVER is set.
    _reset_context_state(monkeypatch)
    monkeypatch.setenv(_contexts.ARMED, ".coveragerc")
    monkeypatch.setenv(_contexts.DISABLED_IN_ITEM_MODE, "/tmp/observer.json")
    meter = _Meter()
    monkeypatch.setattr(coverage.process_startup, "coverage", meter, raising=False)
    assert _contexts._meter() is None
    item = _Item()
    _contexts.pytest_runtest_setup(item)  # type: ignore[arg-type]
    _contexts.pytest_runtest_teardown(item, None)  # type: ignore[arg-type]
    _contexts.pytest_runtest_logfinish(item.nodeid, None)
    _contexts.pytest_sessionfinish(None, 0)  # type: ignore[arg-type]
    assert meter.contexts == []


def test_a_meter_that_is_not_collecting_is_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _reset_context_state(monkeypatch)
    monkeypatch.setenv(_contexts.ARMED, "pyproject.toml")
    monkeypatch.delenv(_contexts.DISABLED_IN_ITEM_MODE, raising=False)
    meter = _Meter(started=False)
    monkeypatch.setattr(coverage.process_startup, "coverage", meter, raising=False)
    _contexts.pytest_runtest_setup(_Item())  # type: ignore[arg-type]
    assert meter.contexts == []


def test_pooled_mode_switches_context_once_per_test_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _reset_context_state(monkeypatch)
    monkeypatch.setenv(_contexts.ARMED, "pyproject.toml")
    monkeypatch.delenv(_contexts.DISABLED_IN_ITEM_MODE, raising=False)
    meter = _Meter()
    monkeypatch.setattr(coverage.process_startup, "coverage", meter, raising=False)
    # On an xdist controller, logfinish runs without setup and switches nothing.
    _contexts.pytest_runtest_logfinish("packages/x/tests/test_mod.py::test_one", None)
    assert meter.contexts == []

    first = _Item("packages/x/tests/test_mod.py::test_one")
    second = _Item("packages/x/tests/test_mod.py::test_two")
    other = _Item("packages/x/tests/test_other.py::test_three")

    # Consecutive tests in the same file switch context only once.
    _contexts.pytest_runtest_setup(first)  # type: ignore[arg-type]
    _contexts.pytest_runtest_teardown(first, second)  # type: ignore[arg-type]
    _contexts.pytest_runtest_logfinish(first.nodeid, None)
    _contexts.pytest_runtest_setup(second)  # type: ignore[arg-type]
    _contexts.pytest_runtest_teardown(second, other)  # type: ignore[arg-type]
    _contexts.pytest_runtest_logfinish(second.nodeid, None)
    assert meter.contexts == ["packages/x/tests/test_mod.py", ""]

    # Moving to the next file switches once, and session finish resets to empty
    # when a file ends without a prior logfinish reset.
    _contexts.pytest_runtest_setup(other)  # type: ignore[arg-type]
    _contexts.pytest_sessionfinish(None, 0)  # type: ignore[arg-type]
    assert meter.contexts == [
        "packages/x/tests/test_mod.py",
        "",
        "packages/x/tests/test_other.py",
        "",
    ]
    assert not hasattr(_contexts, "pytest_runtest_call")


def test_the_plugin_rides_the_pytest11_entry_point() -> None:
    names = {ep.value for ep in entry_points(group="pytest11")}
    assert "livery.extensions.pytest._contexts" in names


def test_session_failures_recorded_only_on_controller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pooled session controller writes failing node ids; workers and item mode skip."""
    _reset_context_state(monkeypatch)
    monkeypatch.delenv(_contexts.ARMED, raising=False)
    monkeypatch.delenv(_contexts.DISABLED_IN_ITEM_MODE, raising=False)
    out = tmp_path / "failures.json"

    # Unarmed: hooks are quiet and write nothing.
    monkeypatch.delenv(_contexts.SESSION_FAILURES_VARIABLE, raising=False)
    _contexts.pytest_configure(cast("pytest.Config", SimpleNamespace()))
    _contexts.pytest_runtest_logreport(
        cast(
            "pytest.TestReport",
            SimpleNamespace(failed=True, nodeid="packages/a/tests/test_a.py::test_1"),
        )
    )
    _contexts.pytest_collectreport(
        cast(
            "pytest.CollectReport",
            SimpleNamespace(failed=True, nodeid="packages/b/tests/test_b.py"),
        )
    )
    _contexts.pytest_sessionfinish(
        cast("pytest.Session", SimpleNamespace(config=SimpleNamespace())), 1
    )
    assert not out.exists()

    # Item mode disables recording even when env var is set.
    monkeypatch.setenv(_contexts.SESSION_FAILURES_VARIABLE, str(out))
    monkeypatch.setenv(_contexts.DISABLED_IN_ITEM_MODE, "/tmp/obs.json")
    _contexts.pytest_runtest_logreport(
        cast(
            "pytest.TestReport",
            SimpleNamespace(failed=True, nodeid="packages/a/tests/test_a.py::test_1"),
        )
    )
    _contexts.pytest_sessionfinish(
        cast("pytest.Session", SimpleNamespace(config=SimpleNamespace())), 1
    )
    assert not out.exists()

    # Armed controller: records failed runtest & collect reports, ignores passed/empty.
    monkeypatch.delenv(_contexts.DISABLED_IN_ITEM_MODE, raising=False)
    _contexts._failed_nodeids.add("stale::node")
    _contexts.pytest_configure(cast("pytest.Config", SimpleNamespace()))
    assert _contexts._failed_nodeids == set()

    # Worker configure does not clear controller state; worker finish does not write.
    _contexts.pytest_runtest_logreport(
        cast(
            "pytest.TestReport",
            SimpleNamespace(
                failed=False, nodeid="packages/a/tests/test_ok.py::test_ok"
            ),
        )
    )
    _contexts.pytest_runtest_logreport(
        cast("pytest.TestReport", SimpleNamespace(failed=True, nodeid=""))
    )
    _contexts.pytest_runtest_logreport(
        cast(
            "pytest.TestReport",
            SimpleNamespace(
                failed=True, nodeid="packages/a/tests/test_a.py::test_fail"
            ),
        )
    )
    _contexts.pytest_collectreport(
        cast(
            "pytest.CollectReport",
            SimpleNamespace(failed=False, nodeid="packages/b/tests/test_ok.py"),
        )
    )
    _contexts.pytest_collectreport(
        cast(
            "pytest.CollectReport",
            SimpleNamespace(failed=True, nodeid="packages/b/tests/test_collect.py"),
        )
    )
    worker_cfg = SimpleNamespace(workerinput={"workerid": "gw0"})
    _contexts.pytest_configure(cast("pytest.Config", worker_cfg))
    _contexts.pytest_sessionfinish(
        cast("pytest.Session", SimpleNamespace(config=worker_cfg)), 1
    )
    assert not out.exists()

    _contexts.pytest_sessionfinish(
        cast("pytest.Session", SimpleNamespace(config=SimpleNamespace())), 1
    )
    assert json.loads(out.read_text(encoding="utf-8")) == {
        "exitstatus": 1,
        "failed": [
            "packages/a/tests/test_a.py::test_fail",
            "packages/b/tests/test_collect.py",
        ],
    }
    assert _contexts._failed_nodeids == set()

    # OSError while writing failures file is silently ignored and state cleared.
    monkeypatch.setenv(_contexts.SESSION_FAILURES_VARIABLE, str(tmp_path))
    _contexts.pytest_runtest_logreport(
        cast(
            "pytest.TestReport",
            SimpleNamespace(failed=True, nodeid="packages/c/tests/test_c.py::test_c"),
        )
    )
    _contexts.pytest_sessionfinish(
        cast("pytest.Session", SimpleNamespace(config=SimpleNamespace())), 1
    )
    assert _contexts._failed_nodeids == set()
