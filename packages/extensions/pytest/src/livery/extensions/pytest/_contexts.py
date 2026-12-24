"""Name each test file's coverage context in a pooled metered pytest run.

Registered through livery-extensions-pytest's ``pytest11`` entry point,
so every pytest this venv starts carries it. It acts only in pooled runs
where coverage's process startup is measuring the process (inside a CI
check leg the test runner arms ``COVERAGE_PROCESS_START`` in pytest's
environment while coverage is listed, and in the gate's own never):
tests record under their workspace-relative test file path, switched
once per test file rather than once per test function, so context
granularity matches per-item subprocess runs across Python versions.

In per-item subprocess mode (`DISABLED_IN_ITEM_MODE` set, or the plugin
unloaded via ``-p no:livery-extensions-pytest-contexts``) every hook
returns at once because each subprocess runs one test file into its own
coverage database. Outside a metered run every hook returns at once,
and a meter that is not collecting is left alone.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

#: Coverage's own variable: set in pytest's environment by the test
#: runner inside CI, so pytest and every python it starts are metered
#: from interpreter start, and the meter is the one this plugin names
#: contexts on. A pytest-cov run has its own meter and is left alone.
ARMED = "COVERAGE_PROCESS_START"

#: Per-item runner variable: when set, this subprocess runs one test
#: file into its own isolated coverage database, so dynamic context
#: switching is disabled.
DISABLED_IN_ITEM_MODE = "LIVERY_OBSERVER"

#: Environment variable pointing a pooled pytest session at a JSON file where
#: the controller records failing node ids for per-package failure attribution.
SESSION_FAILURES_VARIABLE = "LIVERY_SESSION_FAILURES"

_active_meter: Any = None
_active_context: str = ""
_stay_in_file: bool = False
_failed_nodeids: set[str] = set()


def _recording_failures() -> bool:
    """Whether this pytest session records failing node ids for attribution."""
    return bool(os.environ.get(SESSION_FAILURES_VARIABLE, "").strip()) and not bool(
        os.environ.get(DISABLED_IN_ITEM_MODE)
    )


def _is_worker_config(config: Any) -> bool:
    """Whether *config* belongs to an xdist worker rather than the controller."""
    return config is not None and hasattr(config, "workerinput")


def pytest_configure(config: pytest.Config) -> None:
    """Reset collected session failure node ids at controller configure time."""
    if _recording_failures() and not _is_worker_config(config):
        _failed_nodeids.clear()


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Record failed test or crashed-worker node ids in pooled session mode."""
    if _recording_failures() and report.failed and report.nodeid:
        _failed_nodeids.add(report.nodeid)


def pytest_collectreport(report: pytest.CollectReport) -> None:
    """Record failed collection node ids in pooled session mode."""
    if _recording_failures() and report.failed and report.nodeid:
        _failed_nodeids.add(report.nodeid)


def _file_context(nodeid: str) -> str:
    """Return the test file path portion of *nodeid*."""
    return nodeid.partition("::")[0]


def _meter() -> Any | None:
    """The coverage object process startup began in this pooled metered run, or None."""
    if not os.environ.get(ARMED) or os.environ.get(DISABLED_IN_ITEM_MODE):
        return None
    try:
        import coverage
    except ImportError:
        return None
    return getattr(coverage.process_startup, "coverage", None)


def _switch(context: str) -> None:
    global _active_meter, _active_context
    meter = _meter()
    if meter is None:
        _active_meter = None
        _active_context = ""
        return
    if meter is _active_meter and context == _active_context:
        return
    if meter is not _active_meter and not context:
        return
    from coverage.exceptions import CoverageException

    try:
        meter.switch_context(context)
    except CoverageException:
        return
    _active_meter = meter
    _active_context = context


def pytest_runtest_setup(item: pytest.Item) -> None:
    """Record the test under its test file path, switching once per file.

    Switched in the process that runs the test, at its setup: the hooks
    that report on a test also run in the process that schedules the
    tests, whose own lines belong to no test.
    """
    global _stay_in_file
    _stay_in_file = False
    _switch(_file_context(item.nodeid))


def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None) -> None:
    """Keep the file context active while the next test belongs to the same file."""
    global _stay_in_file
    _stay_in_file = nextitem is not None and _file_context(
        nextitem.nodeid
    ) == _file_context(item.nodeid)


def pytest_runtest_logfinish(nodeid: str, location: object) -> None:
    """Return to the empty context when leaving a test file."""
    global _stay_in_file
    del nodeid, location
    if _stay_in_file:
        _stay_in_file = False
        return
    _switch("")


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Reset the active context to empty and flush recorded session failures."""
    global _stay_in_file
    _stay_in_file = False
    _switch("")
    if _recording_failures() and not _is_worker_config(
        getattr(session, "config", None)
    ):
        target = Path(os.environ[SESSION_FAILURES_VARIABLE].strip())
        payload = {
            "exitstatus": exitstatus,
            "failed": sorted(_failed_nodeids),
        }
        with contextlib.suppress(OSError):
            target.write_text(json.dumps(payload), encoding="utf-8")
        _failed_nodeids.clear()
