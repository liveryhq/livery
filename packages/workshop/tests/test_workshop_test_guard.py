"""The workshop's test guard: footman's plugin enters it around every test.

The guard rides footman's ``footman.test_guards`` entry-point group, and
footman's pytest plugin rides the ``pytest11`` one, so the inner sessions
carry the guard without a conftest.
"""

from __future__ import annotations

import os
from importlib.metadata import entry_points
from pathlib import Path

import pytest

from livery.workshop import _test_guard
from workshop_installed import skip_unless_installed

pytest_plugins = ("pytester",)


def _run(pytester: pytest.Pytester, *args: str) -> pytest.RunResult:
    """Run the inner session with a base temp of its own.

    Without one the inner session numbers a directory under the
    shared ``pytest-of-<user>`` base and prunes the oldest, which is
    the outer session's: a source a test wrote there is gone when the
    gate's coverage report reads it.
    """
    base = pytester.path / "basetemp"
    return pytester.runpytest("-p", "no:cacheprovider", f"--basetemp={base}", *args)


def test_the_guard_rides_footman_s_test_guard_group() -> None:
    points = {
        point.name: point.value for point in entry_points(group="footman.test_guards")
    }
    assert points["livery.workshop"] == "livery.workshop_guard._guard:guard"


def test_the_legs_label_is_scrubbed_so_a_test_runs_as_no_shard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The job runner names the leg, shard and all, to every child it
    # spawns; a test that drives the gate in-process must not inherit
    # it, or the walk leaves every step without the flag to the first
    # shard. A test that wants a leg sets the variable itself.
    from livery.workshop._ci_context import LEG_VARIABLE

    monkeypatch.setenv(LEG_VARIABLE, "check-windows-latest-3.14-3of4")
    returned = _test_guard.guard(
        data_dir=tmp_path, cache_dir=tmp_path, config_dir=tmp_path
    )
    assert returned is _test_guard.mount_state_stays
    assert LEG_VARIABLE not in os.environ


def test_the_trigger_is_scrubbed_around_each_test_and_restored_after(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The job runner sets WORKSHOP_TRIGGER for every entry it spawns so
    # pytest's triggers plugin selects the trigger's tests and xdist workers
    # inherit it. guard() leaves it for collection and xdist, while
    # mount_state_stays() scrubs it around each test and restores it
    # afterward so an in-process check() runs at the default pull-request
    # trigger unless the test sets one.
    from livery.workshop import _quality
    from livery.workshop._ci_context import TRIGGER_VARIABLE

    monkeypatch.setenv(TRIGGER_VARIABLE, "scheduled")
    returned = _test_guard.guard(
        data_dir=tmp_path, cache_dir=tmp_path, config_dir=tmp_path
    )
    assert returned is _test_guard.mount_state_stays
    assert os.environ.get(TRIGGER_VARIABLE) == "scheduled"

    with returned():
        assert TRIGGER_VARIABLE not in os.environ
        assert _quality._current_trigger() == "pull-request"
        os.environ[TRIGGER_VARIABLE] = "release"

    assert os.environ.get(TRIGGER_VARIABLE) == "scheduled"

    # When unset outside the test, any value set inside is cleared on exit.
    monkeypatch.delenv(TRIGGER_VARIABLE)
    with pytest.raises(RuntimeError, match="boom"), returned():
        os.environ[TRIGGER_VARIABLE] = "scheduled"
        raise RuntimeError("boom")
    assert TRIGGER_VARIABLE not in os.environ


def test_ambient_ci_and_snapshot_variables_are_scrubbed_per_test_and_opt_in_works(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Outer CI job-payload and WORKSHOP_SNAPSHOT vars never leak into unit tests."""
    from livery.workshop._ci_context import SNAPSHOT_VARIABLE, ci_run, state_store

    ambient_snap = tmp_path / "runner-snapshot.json"
    ambient_snap.write_text(
        '{"root": "/runner/work", "refs": {}, "local": []}', encoding="utf-8"
    )
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    ambient_scrubbed = {
        SNAPSHOT_VARIABLE: str(ambient_snap),
        "WORKSHOP_DEFERRED_SYNC": "1",
        "WORKSHOP_SKIP_NATIVE_SYNC": "1",
        "WORKSHOP_SKIP_TOOLS": "1",
        "WORKSHOP_SYNC_TOOLS": "uv,git",
        "WORKSHOP_CHECK_ROLE": "test",
        "WORKSHOP_COLLAPSED_CHECK": "1",
        "WORKSHOP_PINNED_DEGRADED": "macos-latest",
        "WORKSHOP_PINNED_SCOPE": "full",
        "GITEA_ACTIONS": "true",
        "GITLAB_CI": "true",
        "GITHUB_ACTOR": "octocat",
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": str(tmp_path / "event.json"),
        "GITHUB_RUN_ID": "999888",
        "GITHUB_RUN_NUMBER": "77",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_REF": "refs/pull/42/merge",
        "GITHUB_SHA": "a" * 40,
        "GITHUB_HEAD_REF": "feat/demo",
        "GITHUB_BASE_REF": "main",
        "GITHUB_JOB": "check (ubuntu-latest, 3.14)",
        "GITHUB_REPOSITORY": "liveryhq/livery",
        "GITHUB_WORKFLOW": "ci",
        "CI_PIPELINE_ID": "777",
        "CI_PIPELINE_SOURCE": "merge_request_event",
        "CI_COMMIT_REF_NAME": "feat/demo",
        "CI_COMMIT_SHA": "b" * 40,
        "CI_MERGE_REQUEST_IID": "42",
    }
    for key, val in ambient_scrubbed.items():
        monkeypatch.setenv(key, val)

    with _test_guard.mount_state_stays():
        assert os.environ.get("CI") == "true"
        assert os.environ.get("GITHUB_ACTIONS") == "true"
        for key in ambient_scrubbed:
            assert key not in os.environ
        run = ci_run()
        assert run is not None
        assert run.forge == "github" and run.run_id == "" and run.event == ""
        assert state_store(tmp_path).in_ci

    for key, val in ambient_scrubbed.items():
        assert os.environ.get(key) == val

    # End-to-end inside a child pytest session with ambient CI job + snapshot set:
    # default tests see the runner-shaped baseline (CI=true, GITHUB_ACTIONS=true)
    # with zero outer job/snapshot leaks, while monkeypatch opt-in works cleanly.
    pytester.makepyfile(
        """
        import os
        from livery.workshop._ci_context import SNAPSHOT_VARIABLE, ci_run, state_store

        def test_starts_with_runner_baseline_and_no_job_leak(tmp_path):
            assert SNAPSHOT_VARIABLE not in os.environ
            for key in (
                "WORKSHOP_DEFERRED_SYNC",
                "WORKSHOP_SKIP_NATIVE_SYNC",
                "WORKSHOP_SKIP_TOOLS",
                "WORKSHOP_SYNC_TOOLS",
                "WORKSHOP_CHECK_ROLE",
                "WORKSHOP_COLLAPSED_CHECK",
                "WORKSHOP_PINNED_DEGRADED",
                "WORKSHOP_PINNED_SCOPE",
            ):
                assert key not in os.environ
            assert os.environ.get("CI") == "true"
            assert os.environ.get("GITHUB_ACTIONS") == "true"
            assert "GITLAB_CI" not in os.environ
            assert "GITEA_ACTIONS" not in os.environ
            run = ci_run()
            assert run is not None and run.run_id == "" and run.ref == ""
            assert state_store(tmp_path).in_ci

        def test_can_opt_into_job_or_desk_with_monkeypatch(monkeypatch, tmp_path):
            monkeypatch.setenv("GITHUB_RUN_ID", "12345")
            monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
            monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
            run = ci_run()
            assert run is not None and run.run_id == "12345"
            monkeypatch.delenv("GITHUB_ACTIONS")
            assert ci_run() is None
            assert not state_store(tmp_path).in_ci

        def test_subsequent_test_has_baseline_restored():
            assert os.environ.get("GITHUB_ACTIONS") == "true"
            run = ci_run()
            assert run is not None and run.run_id == ""
        """
    )
    base = pytester.path / "basetemp"
    result = pytester.runpytest_subprocess(
        "-p", "no:cacheprovider", f"--basetemp={base}"
    )
    result.assert_outcomes(passed=3)


def test_a_scheduled_session_selects_scheduled_tests_without_leaking_trigger(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # End-to-end under WORKSHOP_TRIGGER=scheduled: `-m "not release or scheduled"`
    # selects @pytest.mark.scheduled tests, while inside every test body
    # WORKSHOP_TRIGGER is scrubbed and _current_trigger() returns pull-request.
    from livery.workshop._ci_context import TRIGGER_VARIABLE

    pytester.makepyfile(
        """
        import os
        import pytest
        from livery.workshop import _quality
        from livery.workshop._ci_context import TRIGGER_VARIABLE

        def test_default_sees_clean_trigger():
            assert TRIGGER_VARIABLE not in os.environ
            assert _quality._current_trigger() == "pull-request"

        @pytest.mark.scheduled
        def test_scheduled_only_runs_with_clean_trigger():
            assert TRIGGER_VARIABLE not in os.environ
            assert _quality._current_trigger() == "pull-request"
        """
    )
    monkeypatch.setenv(TRIGGER_VARIABLE, "scheduled")
    base = pytester.path / "basetemp"
    result = pytester.runpytest_subprocess(
        "-p",
        "no:cacheprovider",
        "-o",
        "markers=scheduled: runs on scheduled CI runs only",
        "-m",
        "not release or scheduled",
        f"--basetemp={base}",
    )
    result.assert_outcomes(passed=2)


def test_a_session_that_never_loads_the_mount_takes_nothing_from_it(
    pytester: pytest.Pytester,
) -> None:
    # The fallback first, in a process of its own: a suite that never
    # loads the workshop's extension module gets neither it nor the
    # registries it reads loaded by the guard.
    pytester.makepyfile(
        """
        import sys

        def test_plain():
            pass

        def test_after():
            loaded = [
                name
                for name in (
                    "livery.workshop._extensions",
                    "livery.workshop._steps",
                    "livery.workshop._triggers",
                )
                if name in sys.modules
            ]
            assert loaded == []
        """
    )
    base = pytester.path / "basetemp"
    result = pytester.runpytest_subprocess(
        "-p", "no:cacheprovider", f"--basetemp={base}"
    )
    result.assert_outcomes(passed=2)


def test_what_a_mount_registered_is_gone_before_the_next_test(
    pytester: pytest.Pytester,
) -> None:
    skip_unless_installed("docs")
    # A test that mounts the docs extension registers its steps, its CI
    # jobs and the mount's record in the process. A docs step reads git
    # for the changes it is shown, so a later test that judges changes
    # outside a repository failed on it. The next test finds the
    # registries as the first test found them.
    pytester.makepyfile(
        """
        from livery.footman import _registry as registry
        from livery.workshop import _extensions, _triggers, _steps

        BEFORE = {}

        def _now():
            return _steps.snapshot(), _triggers.snapshot(), _extensions.snapshot()

        def test_mounts(tmp_path):
            BEFORE["state"] = _now()
            (tmp_path / "workshop.toml").write_text(
                '[workspace]\\nextensions = ["docs", "acme.missing"]\\n'
            )
            with registry.capture():
                assert _extensions.mount_extensions(tmp_path) == ("docs",)
            assert "lint.doclinks" in _steps.steps_by_name()
            assert _now() != BEFORE["state"]

        def test_after():
            assert _now() == BEFORE["state"]
        """
    )
    result = _run(pytester)
    result.assert_outcomes(passed=2)


def test_registries_a_test_loaded_itself_go_back_as_a_process_starts(
    pytester: pytest.Pytester,
) -> None:
    skip_unless_installed("docs")
    # In a process of its own, the first test loads the mount and mounts
    # the docs extension; the next finds each registry as a process
    # starts with it: the builtin steps alone, no job, and no mount.
    pytester.makepyfile(
        """
        def test_mounts(tmp_path):
            from livery.footman import _registry as registry
            from livery.workshop import _extensions, _steps

            (tmp_path / "workshop.toml").write_text(
                '[workspace]\\nextensions = ["docs"]\\n'
            )
            with registry.capture():
                assert _extensions.mount_extensions(tmp_path) == ("docs",)
            assert "lint.doclinks" in _steps.steps_by_name()

        def test_after():
            from livery.workshop import _extensions, _triggers, _steps

            assert _steps.snapshot() == _steps.snapshot(initial=True)
            assert _triggers.snapshot() == _triggers.snapshot(initial=True)
            assert _extensions.snapshot() == _extensions.snapshot(initial=True)
        """
    )
    base = pytester.path / "basetemp"
    result = pytester.runpytest_subprocess(
        "-p", "no:cacheprovider", f"--basetemp={base}"
    )
    result.assert_outcomes(passed=2)


def test_mount_reset_only_touches_imported_mount_modules(
    pytester: pytest.Pytester,
) -> None:
    """Importing one MOUNT_MODULES entry never eagerly imports the other four."""
    pytester.makepyfile(
        """
        import sys

        def test_import_only_steps():
            import livery.workshop._steps as _steps
            assert _steps is not None

        def test_other_mount_modules_stay_unimported():
            unimported = [
                name
                for name in (
                    "livery.workshop._destinations",
                    "livery.workshop._extensions",
                    "livery.workshop._registries",
                    "livery.workshop._triggers",
                )
                if name in sys.modules
            ]
            assert unimported == []
        """
    )
    base = pytester.path / "basetemp"
    result = pytester.runpytest_subprocess(
        "-p", "no:cacheprovider", f"--basetemp={base}"
    )
    result.assert_outcomes(passed=2)
