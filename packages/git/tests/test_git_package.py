"""The package imports, carries its version, and pins its surface."""

from __future__ import annotations

import livery.git as package
from livery.git import _environment, _marks, _ops, _ssh, _store


def test_imports_and_carries_a_version() -> None:
    from importlib.metadata import version

    # Against the installed metadata, never a literal: the release
    # train stamps the version, and a spelled copy here would need a
    # hand edit every release.
    assert package.__version__ == version("livery-git")


def test_the_public_surface_is_every_function_of_the_root() -> None:
    functions = {
        name
        for module in (_ops, _ssh, _environment, _marks, _store)
        for name, value in vars(module).items()
        if callable(value)
        and not name.startswith("_")
        and getattr(value, "__module__", "") == module.__name__
    }
    constants = {
        "testing",
        "__version__",
        "FETCHED",
        "WHOLE",
        "NAMESPACE",
        "LOCAL_NAMESPACE",
        "TRACE_NAMESPACE",
        "FETCHED_NAMESPACE",
        "RUN_PREFIX",
    }
    assert set(package.__all__) == functions | constants
    assert "GitError" in functions
    for name in package.__all__:
        assert getattr(package, name) is not None
    import pytest

    missing = "_does_not_exist_export"
    with pytest.raises(AttributeError, match="no attribute"):
        getattr(package, missing)


def test_importing_pytest_isolation_loads_no_other_git_module() -> None:
    """Loading the pytest11 plugin leaves ``livery.git`` completely unimported."""
    import subprocess
    import sys

    code = (
        "import sys, livery.git_pytest._isolation; "
        "loaded = sorted("
        "    m for m in sys.modules if m == 'livery.git' or m.startswith('livery.git.')"
        "); "
        "assert loaded == [], loaded"
    )
    subprocess.run([sys.executable, "-c", code], check=True)
