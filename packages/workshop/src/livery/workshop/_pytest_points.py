"""Select the tests a CI trigger runs: a test declares where it runs.

Registered through livery-workshop's ``pytest11`` entry point, so every
pytest this venv starts carries it. A test without a marker runs at
the default triggers, ``pull-request``, ``merge``, and ``scheduled``;
``only_at`` names the triggers a test runs at and nowhere else;
``also_at`` adds triggers to the default ones. The trigger comes from
the job runner's environment (``WORKSHOP_TRIGGER``, set for every entry
it spawns) or from ``--workshop-trigger`` on the command line, and is
``pull-request`` when neither says. Tests outside the trigger's
selection are deselected, never skipped, so they leave no noise in the
summary. A trigger beyond the default ones that selects no test at all
is green: a scheduled or release run that selects no test has nothing
to run there, which is not a failure.
"""

from __future__ import annotations

import os

import pytest

from livery.workshop import POINT_VARIABLE, TRIGGER_VARIABLE

__all__ = ["POINT_VARIABLE", "TRIGGER_VARIABLE"]

#: The triggers a test runs at when it names none.
DEFAULT_TRIGGERS = frozenset({"pull-request", "merge", "scheduled"})

#: Every trigger a marker may name.
TRIGGERS = frozenset({"pull-request", "merge", "scheduled", "release"})

#: Transitional aliases for `DEFAULT_TRIGGERS` and `TRIGGERS`.
DEFAULT_POINTS = DEFAULT_TRIGGERS
POINTS = TRIGGERS


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add ``--workshop-trigger``, the trigger to select for on a local run."""
    parser.addoption(
        "--workshop-trigger",
        default=None,
        help="select the tests of this CI trigger (pull-request, merge, scheduled,"
        f" release); {TRIGGER_VARIABLE} in the environment says the same",
    )
    parser.addoption(
        "--workshop-point",
        default=None,
        help="alias for --workshop-trigger",
    )


def pytest_configure(config: pytest.Config) -> None:
    """Register the two markers, so an unregistered-marker warning never fires."""
    config.addinivalue_line(
        "markers", "only_at(*triggers): the test runs at the named CI triggers only"
    )
    config.addinivalue_line(
        "markers",
        "also_at(*triggers): the test runs at the named CI triggers as well as the"
        " default ones (pull-request, merge, scheduled)",
    )


def current_trigger(config: pytest.Config) -> str:
    """The trigger this run selects for: the option, else the env, else pull-request."""
    option = config.getoption("--workshop-trigger", default=None) or config.getoption(
        "--workshop-point", default=None
    )
    trigger = str(
        option
        or os.environ.get(TRIGGER_VARIABLE)
        or os.environ.get("WORKSHOP_POINT")
        or "pull-request"
    )
    if trigger not in TRIGGERS:
        raise pytest.UsageError(
            f"{trigger!r} is not a CI trigger; the triggers are"
            f" {', '.join(sorted(TRIGGERS))}"
        )
    return trigger


#: Transitional alias for `current_trigger`.
current_point = current_trigger


def points_of(item: pytest.Item) -> frozenset[str]:
    """The triggers *item* runs at, from its markers.

    Raises:
        pytest.UsageError: When a marker names no trigger or an unknown one.
    """
    only = item.get_closest_marker("only_at")
    also = item.get_closest_marker("also_at")
    for marker in (only, also):
        if marker is None:
            continue
        named = {str(trigger) for trigger in marker.args}
        if not named:
            raise pytest.UsageError(f"{item.nodeid}: {marker.name} names no trigger")
        unknown = sorted(named - TRIGGERS)
        if unknown:
            raise pytest.UsageError(
                f"{item.nodeid}: {marker.name} names {', '.join(unknown)}, not a"
                f" trigger; the triggers are {', '.join(sorted(TRIGGERS))}"
            )
    if only is not None:
        return frozenset(str(trigger) for trigger in only.args)
    if also is not None:
        return DEFAULT_TRIGGERS | frozenset(str(trigger) for trigger in also.args)
    return DEFAULT_TRIGGERS


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Keep the tests of the current trigger; deselect the rest."""
    trigger = current_trigger(config)
    kept: list[pytest.Item] = []
    dropped: list[pytest.Item] = []
    for item in items:
        (kept if trigger in points_of(item) else dropped).append(item)
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = kept


def pytest_sessionfinish(
    session: pytest.Session, exitstatus: int | pytest.ExitCode
) -> None:
    """Turn "no tests collected" into green at a trigger beyond the default ones.

    pytest exits 5 when nothing ran. At pull-request, merge, and scheduled
    that stands, since a workspace without tests is not proved by an
    empty run. At the release trigger an empty selection is the declared
    state: no test asked for the trigger, so the trigger has nothing to
    run and says so.
    """
    if exitstatus != pytest.ExitCode.NO_TESTS_COLLECTED:
        return
    trigger = current_trigger(session.config)
    if trigger in DEFAULT_TRIGGERS:
        return
    session.exitstatus = pytest.ExitCode.OK
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_line(
            f"no test declares the {trigger} trigger: nothing to run there, green"
        )
