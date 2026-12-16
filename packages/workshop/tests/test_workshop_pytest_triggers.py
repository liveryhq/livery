"""A test declares its triggers: the refusals first, then the selection per trigger.

The plugin rides the ``pytest11`` entry point, so the inner sessions carry it
without naming it; naming it again would register it twice.
"""

from __future__ import annotations

from importlib.metadata import entry_points

import pytest

from livery.workshop import _pytest_triggers

pytest_plugins = ["pytester"]


def test_a_marker_without_a_trigger_or_with_an_unknown_one_refuses(
    pytester: pytest.Pytester,
) -> None:
    pytester.makepyfile(
        """
        import pytest

        @pytest.mark.only_at()
        def test_bare():
            pass
        """
    )
    result = pytester.runpytest("-p", "no:cacheprovider")
    assert result.ret != 0
    result.stderr.fnmatch_lines(["*only_at names no trigger*"])
    pytester.makepyfile(
        """
        import pytest

        @pytest.mark.also_at("weekly")
        def test_odd():
            pass
        """
    )
    result = pytester.runpytest("-p", "no:cacheprovider")
    assert result.ret != 0
    result.stderr.fnmatch_lines(["*also_at names weekly, not a trigger*"])


def test_an_unknown_trigger_refuses(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("def test_one():\n    pass\n")
    result = pytester.runpytest(
        "-p",
        "no:cacheprovider",
        "--workshop-trigger",
        "weekly",
    )
    assert result.ret != 0
    result.stderr.fnmatch_lines(["*'weekly' is not a CI trigger*"])
    legacy_flag = pytester.runpytest(
        "-p",
        "no:cacheprovider",
        "--workshop-point",
        "scheduled",
    )
    assert legacy_flag.ret == pytest.ExitCode.USAGE_ERROR


_SUITE = """
import pytest

def test_default():
    pass

@pytest.mark.only_at("scheduled")
def test_scheduled_only():
    pass

@pytest.mark.also_at("scheduled")
def test_pr_and_scheduled():
    pass

@pytest.mark.only_at("release", "scheduled")
def test_release_or_scheduled():
    pass
"""


def test_an_empty_selection_is_green_beyond_the_default_triggers_only(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(_pytest_triggers.TRIGGER_VARIABLE, raising=False)
    # Refusal first: at pull-request, a run with nothing to run keeps
    # pytest's own answer, exit 5.
    pytester.makepyfile("def test_default():\n    pass\n")
    result = pytester.runpytest("-p", "no:cacheprovider", "-k", "nothing_matches")
    assert result.ret == pytest.ExitCode.NO_TESTS_COLLECTED
    # Release with no test declaring it: nothing to run, green.
    result = pytester.runpytest(
        "-p", "no:cacheprovider", "--workshop-trigger", "release"
    )
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(
        ["*no test declares the release trigger: nothing to run there, green*"]
    )
    # A test that does declare it runs, and a failure there is red.
    pytester.makepyfile(
        """
        import pytest

        @pytest.mark.only_at("release")
        def test_release():
            assert False
        """
    )
    result = pytester.runpytest(
        "-p", "no:cacheprovider", "--workshop-trigger", "release"
    )
    assert result.ret == pytest.ExitCode.TESTS_FAILED


@pytest.mark.parametrize(
    ("trigger", "expected"),
    [
        ("pull-request", {"test_default", "test_pr_and_scheduled"}),
        ("merge", {"test_default", "test_pr_and_scheduled"}),
        (
            "scheduled",
            {
                "test_default",
                "test_scheduled_only",
                "test_pr_and_scheduled",
                "test_release_or_scheduled",
            },
        ),
        ("release", {"test_release_or_scheduled"}),
    ],
)
def test_each_trigger_selects_its_own_tests(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    trigger: str,
    expected: set[str],
) -> None:
    pytester.makepyfile(_SUITE)
    monkeypatch.setenv(_pytest_triggers.TRIGGER_VARIABLE, trigger)
    result = pytester.runpytest("-p", "no:cacheprovider", "-v")
    result.assert_outcomes(passed=len(expected), deselected=4 - len(expected))
    ran = {
        line.split("::")[1].split()[0]
        for line in result.outlines
        if "::test_" in line and "PASSED" in line
    }
    assert ran == expected


def test_the_option_wins_over_the_environment_and_gate_is_the_default(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytester.makepyfile(_SUITE)
    monkeypatch.delenv(_pytest_triggers.TRIGGER_VARIABLE, raising=False)
    result = pytester.runpytest("-p", "no:cacheprovider")
    result.assert_outcomes(passed=2, deselected=2)
    monkeypatch.setenv(_pytest_triggers.TRIGGER_VARIABLE, "pull-request")
    result = pytester.runpytest(
        "-p",
        "no:cacheprovider",
        "--workshop-trigger",
        "scheduled",
    )
    result.assert_outcomes(passed=4, deselected=0)


def test_the_plugin_rides_the_pytest11_entry_point() -> None:
    names = {ep.value for ep in entry_points(group="pytest11")}
    assert "livery.workshop._pytest_triggers" in names
