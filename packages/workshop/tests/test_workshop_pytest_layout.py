"""The layout plugin: helpers carry their package's name; test names may repeat.

The plugin rides the ``pytest11`` entry point, so the inner sessions
carry it without a conftest.
"""

from __future__ import annotations

from importlib.metadata import entry_points
from pathlib import Path

import pytest

from livery.workshop._pytest_layout import offenders

pytest_plugins = ("pytester",)


def _workspace(root: Path, *packages: str) -> None:
    for name in packages:
        package = root / "packages" / name
        (package / "tests").mkdir(parents=True)
        (package / "workshop.toml").write_text(
            f'extensions = ["python"]\nname = "{name}"\n'
        )


def test_the_plugin_rides_the_entry_point() -> None:
    names = {point.name for point in entry_points(group="pytest11")}
    assert "livery-workshop-layout" in names


def test_a_helper_without_its_packages_name_is_refused_before_any_test(
    pytester: pytest.Pytester,
) -> None:
    _workspace(pytester.path, "x", "tool-room")
    (pytester.path / "packages" / "x" / "tests" / "helper.py").write_text("HELP = 1\n")
    (pytester.path / "packages" / "x" / "tests" / "test_a.py").write_text(
        "def test_a(): pass\n"
    )
    (pytester.path / "packages" / "tool-room" / "tests" / "rig.py").write_text(
        "R = 1\n"
    )
    # The files every tests directory may hold under any name.
    (pytester.path / "packages" / "x" / "tests" / "conftest.py").write_text("")
    (pytester.path / "packages" / "x" / "tests" / "__init__.py").write_text("")
    found = offenders(pytester.path)
    assert [(path.name, wanted) for path, wanted in found] == [
        ("rig.py", "tool_room_rig.py"),
        ("helper.py", "x_helper.py"),
    ]
    result = pytester.runpytest("-p", "no:cacheprovider")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*helper.py: rename to x_helper.py*"])
    result.stderr.fnmatch_lines(["*rig.py: rename to tool_room_rig.py*"])


def test_helpers_with_their_packages_name_pass(pytester: pytest.Pytester) -> None:
    _workspace(pytester.path, "x")
    (pytester.path / "packages" / "x" / "tests" / "x_helper.py").write_text(
        "HELP = 1\n"
    )
    (pytester.path / "packages" / "x" / "tests" / "test_a.py").write_text(
        "def test_a(): pass\n"
    )
    assert offenders(pytester.path) == []
    result = pytester.runpytest("-p", "no:cacheprovider")
    result.assert_outcomes(passed=1)


def test_two_packages_may_share_a_test_files_name_in_importlib_mode(
    pytester: pytest.Pytester,
) -> None:
    _workspace(pytester.path, "x", "y")
    for name in ("x", "y"):
        (pytester.path / "packages" / name / "tests" / "test_lifecycle.py").write_text(
            f"def test_{name}(): pass\n"
        )
    # The default import mode names a test module by its basename, so
    # the second file is a mismatch: the reason the template sets the
    # importlib mode.
    result = pytester.runpytest("-p", "no:cacheprovider", "--import-mode=prepend")
    assert result.ret != 0
    result.stdout.fnmatch_lines(["*import file mismatch*"])
    result = pytester.runpytest("-p", "no:cacheprovider", "--import-mode=importlib")
    result.assert_outcomes(passed=2)


def test_pytest_session_loads_no_workshop_cycle_modules(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every pytest session in this environment loads livery-workshop's pytest11
    # plugins and test guard. None of them may pull livery.workshop's non-leaf
    # modules (the workshop cycle) or livery.git into another package's session.
    _workspace(pytester.path, "other")
    (pytester.path / "packages" / "other" / "tests" / "test_clean.py").write_text(
        "import sys\n"
        "def test_workshop_stays_leaf():\n"
        "    loaded = sorted(\n"
        "        name for name in sys.modules\n"
        "        if name == 'livery.workshop' or name.startswith('livery.workshop.')\n"
        "    )\n"
        "    allowed = {\n"
        "        'livery.workshop',\n"
        "        'livery.workshop._pytest_common',\n"
        "        'livery.workshop._pytest_console',\n"
        "        'livery.workshop._pytest_examples',\n"
        "        'livery.workshop._pytest_layout',\n"
        "        'livery.workshop._pytest_triggers',\n"
        "        'livery.workshop._pytest_speed',\n"
        "        'livery.workshop._test_guard',\n"
        "    }\n"
        "    extra = [name for name in loaded if name not in allowed]\n"
        "    assert extra == [], f'unexpected workshop modules loaded: {extra}'\n"
    )
    monkeypatch.setenv("LIVERY_PYTEST", "1")
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-q")
    result.assert_outcomes(passed=1)


def test_scoped_pytest_invocation_ignores_unrelated_package_helpers(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running a single package's test file only checks that package's layout."""
    _workspace(pytester.path, "alpha", "beta")
    (pytester.path / "packages" / "alpha" / "tests" / "test_ok.py").write_text(
        "def test_ok(): pass\n"
    )
    # Offending helper in an unrelated package must not pull beta into alpha's run.
    (pytester.path / "packages" / "beta" / "tests" / "helper.py").write_text("X = 1\n")
    (pytester.path / "packages" / "beta" / "tests" / "test_beta.py").write_text(
        "def test_beta(): pass\n"
    )
    monkeypatch.setenv("LIVERY_PYTEST", "1")
    scoped = pytester.runpytest(
        "-p", "no:cacheprovider", "packages/alpha/tests/test_ok.py"
    )
    scoped.assert_outcomes(passed=1)
    # Targeting beta directly still catches beta's offending helper.
    beta = pytester.runpytest(
        "-p", "no:cacheprovider", "packages/beta/tests/test_beta.py"
    )
    assert beta.ret == pytest.ExitCode.USAGE_ERROR
    beta.stderr.fnmatch_lines(["*helper.py: rename to beta_helper.py*"])


def test_dynamic_sys_path_resolves_package_and_dependency_helpers(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Packages' tests/ dirs join sys.path dynamically without pytest.toml."""
    _workspace(pytester.path, "base", "consumer", "unrelated")
    (pytester.path / "packages" / "base" / "tests" / "base_helper.py").write_text(
        "VALUE = 42\n"
    )
    (pytester.path / "packages" / "consumer" / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "consumer"\n\n'
        '[[depends]]\npath = "packages/base"\nkind = "runtime"\nfloor = "0.1.0"\n'
    )
    (
        pytester.path / "packages" / "consumer" / "tests" / "consumer_helper.py"
    ).write_text("LOCAL = 7\n")
    (pytester.path / "packages" / "consumer" / "tests" / "test_uses.py").write_text(
        "import base_helper\n"
        "import consumer_helper\n\n"
        "def test_imports():\n"
        "    assert base_helper.VALUE == 42\n"
        "    assert consumer_helper.LOCAL == 7\n"
    )
    # Offending helper in an unrelated package must not block a scoped consumer run.
    (pytester.path / "packages" / "unrelated" / "tests" / "helper.py").write_text(
        "BAD = 1\n"
    )
    monkeypatch.setenv("LIVERY_PYTEST", "1")
    scoped = pytester.runpytest_subprocess(
        "-p",
        "no:cacheprovider",
        "--import-mode=importlib",
        "packages/consumer/tests/test_uses.py",
    )
    scoped.assert_outcomes(passed=1)
    # Root tests/ can also import package helpers when targeted directly.
    (pytester.path / "tests").mkdir()
    (pytester.path / "tests" / "test_root.py").write_text(
        "import base_helper\n\ndef test_root():\n    assert base_helper.VALUE == 42\n"
    )
    (pytester.path / "packages" / "unrelated" / "tests" / "helper.py").unlink()
    root_run = pytester.runpytest_subprocess(
        "-p", "no:cacheprovider", "--import-mode=importlib", "tests/test_root.py"
    )
    root_run.assert_outcomes(passed=1)


def test_cycle_breaking_imports_stay_absent() -> None:
    import ast

    import livery.workshop as workshop_module

    source_dir = Path(workshop_module.__file__).parent

    def _runtime_imported_modules(filename: str) -> set[str]:
        tree = ast.parse((source_dir / filename).read_text(encoding="utf-8"))
        found: set[str] = set()

        def _walk(stmts: list[ast.stmt]) -> None:
            for node in stmts:
                if (
                    isinstance(node, ast.If)
                    and isinstance(node.test, ast.Name)
                    and node.test.id == "TYPE_CHECKING"
                ):
                    continue
                if isinstance(node, ast.Import):
                    found.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    found.add(node.module)
                else:
                    for field in ("body", "orelse", "finalbody"):
                        children = getattr(node, field, None)
                        if isinstance(children, list):
                            _walk([c for c in children if isinstance(c, ast.stmt)])
                    for handler in getattr(node, "handlers", ()):
                        _walk(handler.body)

        _walk(tree.body)
        return found

    assert "livery.workshop._tool_tasks" not in _runtime_imported_modules(
        "_templates.py"
    )
    assert "livery.workshop._registries" not in _runtime_imported_modules(
        "_lifecycle.py"
    )
