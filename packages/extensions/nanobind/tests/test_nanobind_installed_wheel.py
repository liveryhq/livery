"""The isolated leg: a built wheel in an environment of its own.

The package's tests run there, in an interpreter whose reads the observer
cannot record. Such a file runs on every change to anything nanobind depends
on, so this one holds no other test.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import livery.tools as tools
from extensions_nanobind_builds import (
    build_on_the_host,
    build_rig_fixture,  # noqa: F401
    extension_beside_its_library,
)
from extensions_nanobind_host import _bind_nanobind_sdk_host as _bind_nanobind_sdk_host
from extensions_nanobind_steps import python_steps_fixture  # noqa: F401
from livery.extensions.nanobind import _build
from livery.extensions.python import _backend as _python


def test_the_installed_wheel_imports_and_calls_the_library_beside_it(
    build_rig: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The isolated leg runs the package's tests against the installed wheel.

    The package's own test imports the compiled module and calls the library.
    The conan home is the test's own, so the packages it builds never reach the
    machine's cache, and nothing is registered in it.
    """
    package = extension_beside_its_library(tmp_path, monkeypatch)
    build_on_the_host(package)
    _build.build_dist(package, tmp_path)
    resolved = _python.run_isolated_test(package, tmp_path)
    assert "acme-ext" in resolved
    # The workspace file alone resolved the library: the home holds no
    # registration, asked from outside the workspace.
    from livery.workshop._tools import deployed_tool

    conan_bin = deployed_tool(tmp_path, "conan")
    existing_path = os.environ.get("PATH", "")
    outside_env = {
        **os.environ,
        "PATH": (
            f"{conan_bin.parent}{os.pathsep}{existing_path}"
            if existing_path
            else str(conan_bin.parent)
        ),
    }
    listed = tools.conan.opts(
        cwd=tmp_path.parent, env=outside_env, nofail=True, recorded=False
    )("editable", "list")
    assert "acme-geometry" not in listed.stdout + listed.stderr
