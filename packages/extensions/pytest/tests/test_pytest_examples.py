"""Documentation examples as files: the opt-in collector loaded via ``-p``."""

from __future__ import annotations

from importlib.metadata import entry_points
from pathlib import Path

import pytest

from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
)
from livery.extensions.pytest._examples import MARKER
from livery.workshop_sdk import is_example

pytest_plugins = ("pytester",)

PLUGIN = "livery.extensions.pytest._examples"


def _examples(root: Path) -> Path:
    base = root / "packages" / "x" / "docs" / "examples"
    base.mkdir(parents=True)
    (base / "ok.py").write_text(
        "from dataclasses import dataclass\n\n\n@dataclass\nclass Pair:\n"
        "    a: int\n\n\nassert Pair(1).a == 1\n"
    )
    (base / "conftest.py").write_text(
        "import pytest\n\n\n@pytest.hookimpl(wrapper=True)\n"
        "def pytest_runtest_call(item):\n"
        f"    assert item.get_closest_marker({MARKER!r}) is not None\n"
        "    item.config.stash.setdefault('seen', []).append(item.name)\n"
        "    return (yield)\n"
    )
    return base


def test_the_examples_plugin_is_opt_in_and_not_auto_loaded(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    values = {ep.value for ep in entry_points(group="pytest11")}
    assert PLUGIN not in values
    (pytester.path / "test_plain.py").write_text(
        "import sys\n\n"
        "def test_not_loaded():\n"
        f"    assert {PLUGIN!r} not in sys.modules\n"
    )
    monkeypatch.setenv("LIVERY_PYTEST", "1")
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-q")
    result.assert_outcomes(passed=1)


def test_an_example_that_raises_reports_its_own_file_and_line(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _examples(pytester.path)
    (base / "bad.py").write_text("x = 1\ny = 2\nz = x / 0\n")
    monkeypatch.setenv("LIVERY_PYTEST", "1")
    result = pytester.runpytest(
        "-p",
        "no:cacheprovider",
        "-p",
        "no:livery-extensions-pytest-contexts",
        "-p",
        PLUGIN,
        str(base),
    )
    result.assert_outcomes(passed=1, failed=1)
    out = result.stdout.str()
    assert "bad.py:3" in out and "ZeroDivisionError" in out


def test_a_named_example_runs_whole_once_and_its_test_functions_never(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pytest collects a file named on its command line as a test module,
    # and one matching python_files by pattern in a directory it walks;
    # either would import the example outside its setup and run its
    # test functions as the workspace's tests.
    base = _examples(pytester.path)
    ran = pytester.path / "ran.txt"
    body = (
        "from pathlib import Path\n\n"
        f"with Path({str(ran)!r}).open('a') as out:\n"
        "    out.write('ran\\n')\n\n\n"
        "def test_boom() -> None:\n"
        "    raise SystemExit('an example function ran as a test')\n"
    )
    (base / "guide.py").write_text(body)
    (base / "test_guide.py").write_text(body)
    # A normal test file outside docs/examples/ stays collected normally
    # when the examples plugin is active alongside it.
    plain = pytester.path / "tests"
    plain.mkdir()
    (plain / "test_plain.py").write_text(
        "def test_normal() -> None:\n    assert True\n"
    )
    monkeypatch.setenv("LIVERY_PYTEST", "1")
    result = pytester.runpytest(
        "-p",
        "no:cacheprovider",
        "-p",
        "no:livery-extensions-pytest-contexts",
        "-p",
        PLUGIN,
        "-v",
        str(base / "guide.py"),
        str(base / "test_guide.py"),
        str(plain / "test_plain.py"),
    )
    result.assert_outcomes(passed=3)
    out = result.stdout.str()
    assert "guide.py::guide PASSED" in out
    assert "test_guide.py::test_guide PASSED" in out
    assert "test_normal PASSED" in out
    assert "test_boom" not in out
    assert ran.read_text() == "ran\nran\n"
    ran.unlink()
    result = pytester.runpytest(
        "-p",
        "no:cacheprovider",
        "-p",
        "no:livery-extensions-pytest-contexts",
        "-p",
        PLUGIN,
        "-v",
        str(base),
    )
    result.assert_outcomes(passed=3)
    assert "test_boom" not in result.stdout.str()
    assert ran.read_text() == "ran\nran\n"


def test_only_example_files_are_collected_and_a_conftest_never_is(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The refusals first: the examples' setup, a page beside them, a
    # stub, a test, and an examples directory that is not under docs.
    assert not is_example(Path("packages/x/docs/examples/conftest.py"))
    assert not is_example(Path("packages/x/docs/examples/notes.md"))
    assert not is_example(Path("packages/x/docs/examples/guide.pyi"))
    assert not is_example(Path("packages/x/tests/test_examples.py"))
    assert not is_example(Path("packages/x/docs/pages/examples/guide.py"))
    assert is_example(Path("packages/x/docs/examples/guide.py"))
    assert is_example(Path("docs/examples/deep/er/guide.py"))
    assert is_example(
        pytester.path / "packages" / "x" / "docs" / "examples" / "guide.py"
    )
    base = _examples(pytester.path)
    monkeypatch.setenv("LIVERY_PYTEST", "1")
    result = pytester.runpytest(
        "-p",
        "no:cacheprovider",
        "-p",
        "no:livery-extensions-pytest-contexts",
        "-p",
        PLUGIN,
        "-v",
        str(base),
    )
    result.assert_outcomes(passed=1)
    out = result.stdout.str()
    assert "collected 1 item" in out
    assert "ok.py::ok PASSED" in out
    assert "conftest.py" not in out
