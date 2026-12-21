"""Tests for the ``lint.platform-scoping`` contradiction check.

Refusals and edge cases come first: OS branches, OS-only stdlib imports,
concrete ``PosixPath``/``WindowsPath``, PEP 508 OS markers, and unrouted
OS-gated ``@pytest.mark.skipif`` tests. Then happy paths: pure path
helpers, routed tests, OS-pinned packages, non-neutral packages, and
step-level integration.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from livery.extensions.python import _platform_scoping
from livery.footman import Failed
from livery.workshop import (
    WORKSPACE_TESTS,
    Package,
    PhaseContext,
    TestRoute,
    discover_packages,
)


def _pkg(
    root: Path,
    name: str,
    *,
    platform_neutral: bool | None = True,
    runners: tuple[str, ...] = (),
    test_routes: tuple[TestRoute, ...] = (),
    extensions: tuple[str, ...] = ("python",),
) -> Package:
    directory = root / "packages" / name
    directory.mkdir(parents=True, exist_ok=True)
    return Package(
        directory=directory,
        path=f"packages/{name}",
        name=f"acme-{name}",
        depends=(),
        extensions=extensions,
        platform_neutral=platform_neutral,
        runners=runners,
        test_routes=test_routes,
    )


# ---------------------------------------------------------------------------
# Refusal paths (tested before happy paths)
# ---------------------------------------------------------------------------


def test_refuses_explicit_os_branches_and_import_aliases() -> None:
    """``sys.platform``, ``os.name``, ``platform.system``, and aliases flag."""
    source = """
import sys
import sys as _sys
import os
import os as _os
import platform
import platform as _plat
from sys import platform as plat
from os import name as os_name
from platform import system as plat_sys

def checks():
    return (
        sys.platform,
        _sys.platform,
        os.name,
        _os.name,
        platform.system(),
        _plat.system(),
        plat,
        os_name,
        plat_sys(),
    )
"""
    found = _platform_scoping.python_file_problems(
        ast.parse(source), relative="packages/demo/src/demo/mod.py", is_test=False
    )
    assert len(found) == 9
    assert any("imports sys.platform" in m for m in found)
    assert any("imports os.name" in m for m in found)
    assert any("imports platform.system" in m for m in found)
    assert sum("references sys.platform" in m for m in found) == 2
    assert sum("references os.name" in m for m in found) == 2
    assert sum("references platform.system" in m for m in found) == 2


def test_refuses_os_only_stdlib_imports_and_concrete_pathlib_paths() -> None:
    """OS-only stdlib modules and concrete ``PosixPath``/``WindowsPath`` flag."""
    source = """
import fcntl
import winreg
import pathlib
import pathlib as pl
from msvcrt import getch
from _winapi import CreateJunction
from pathlib import PosixPath, WindowsPath, Path, PurePosixPath, PureWindowsPath

def make():
    return (
        pathlib.PosixPath("/tmp"),
        pl.WindowsPath("C:/"),
        Path("."),
        PurePosixPath("a/b"),
        PureWindowsPath("a/b"),
    )
"""
    found = _platform_scoping.python_file_problems(
        ast.parse(source), relative="packages/demo/src/demo/mod.py", is_test=False
    )
    assert len(found) == 8
    assert any("OS-only stdlib module 'fcntl'" in m for m in found)
    assert any("OS-only stdlib module 'winreg'" in m for m in found)
    assert any("OS-only stdlib module 'msvcrt'" in m for m in found)
    assert any("OS-only stdlib module '_winapi'" in m for m in found)
    assert any("imports concrete pathlib.PosixPath" in m for m in found)
    assert any("imports concrete pathlib.WindowsPath" in m for m in found)
    assert any("references concrete pathlib.PosixPath" in m for m in found)
    assert any("references concrete pathlib.WindowsPath" in m for m in found)


def test_refuses_unrouted_os_skipif_decorators_in_tests() -> None:
    """OS-gated ``pytest.mark.skipif`` (module, alias, keyword, string) flags once."""
    source = """
import os
import platform
import pytest
import sys
from os import environ
from pytest import fixture, mark
from sys import platform as sys_plat

@pytest.mark.skipif(sys.platform == "win32", reason="posix only")
def test_a():
    pass

@mark.skipif(condition=os.name == "nt", reason="posix only")
def test_b():
    pass

@pytest.mark.skipif("platform.system() == 'Darwin'", reason="not mac")
def test_c():
    pass

@pytest.mark.skipif(sys_plat == "linux", reason="not linux")
def test_d():
    pass

@pytest.mark.skipif("not valid python ===", reason="bad string")
def test_bad_string():
    pass

@pytest.mark.skipif(True, reason="unconditional")
def test_unconditional():
    pass

@pytest.mark.skipif(sys.version_info < (3, 12), reason="python version")
def test_version_only():
    pass

@pytest.mark.skipif()
def test_empty():
    pass

@pytest.mark.parametrize("x", [1])
def test_other_mark(x):
    pass
"""
    found = _platform_scoping.python_file_problems(
        ast.parse(source), relative="packages/demo/tests/test_a.py", is_test=True
    )
    skipif_msgs = [m for m in found if "unrouted OS-gated pytest.mark.skipif" in m]
    assert len(skipif_msgs) == 4
    assert any("sys.platform" in m for m in skipif_msgs)
    assert any("os.name" in m for m in skipif_msgs)
    assert any("platform.system" in m for m in skipif_msgs)
    # Direct sys.platform / os.name inside skipif must NOT double-report.
    assert not any("references sys.platform" in m for m in found)
    assert not any("references os.name" in m for m in found)


def test_refuses_pep508_os_markers_in_pyproject_and_handles_malformed(
    tmp_path: Path,
) -> None:
    """PEP 508 ``sys_platform``/``os_name``/``platform_system`` markers flag."""
    pkg = _pkg(tmp_path, "demo")
    # Missing pyproject.toml -> empty
    assert _platform_scoping.manifest_problems(pkg) == []
    # Broken TOML -> empty (syntax/toml lint owns it)
    (pkg.directory / "pyproject.toml").write_text("[project\nbroken", encoding="utf-8")
    assert _platform_scoping.manifest_problems(pkg) == []
    # Non-table [project] -> empty
    (pkg.directory / "pyproject.toml").write_text(
        'project = "oops"\n', encoding="utf-8"
    )
    assert _platform_scoping.manifest_problems(pkg) == []
    # Valid TOML with no dependencies table -> empty
    (pkg.directory / "pyproject.toml").write_text(
        '[project]\nname = "acme-demo"\n'
        "[project.optional-dependencies]\n"
        'dev = ["pytest>=8.0"]\n',
        encoding="utf-8",
    )
    assert _platform_scoping.manifest_problems(pkg) == []
    # Valid TOML with OS markers, non-OS markers, and non-string/non-list entries
    (pkg.directory / "pyproject.toml").write_text(
        "[project]\n"
        'name = "acme-demo"\n'
        "dependencies = [\n"
        "  \"pywin32>=300; sys_platform == 'win32'\",\n"
        "  \"tomli>=2.0; python_version < '3.11'\",\n"
        '  "os-name-utils>=1.0",\n'
        "  123,\n"
        "]\n"
        "[project.optional-dependencies]\n"
        "extra = [\n"
        '  "click>=8.0",\n'
        "  \"uvloop>=0.19; os_name != 'nt'\",\n"
        "  \"foo; platform_system == 'Linux'\",\n"
        "]\n"
        'weird = "not-a-list"\n',
        encoding="utf-8",
    )
    found = _platform_scoping.manifest_problems(pkg)
    assert len(found) == 3
    assert any("sys_platform" in m and "[project.dependencies]" in m for m in found)
    assert any(
        "os_name" in m and "[project.optional-dependencies.extra]" in m for m in found
    )
    assert any(
        "platform_system" in m and "[project.optional-dependencies.extra]" in m
        for m in found
    )


def test_step_refuses_neutral_package_violations_in_src_tests_and_manifest(
    tmp_path: Path,
) -> None:
    """``lint.platform-scoping`` fails when a neutral package violates any rule."""
    root = tmp_path / "ws"
    pkg = root / "packages" / "demo"
    (pkg / "src" / "demo").mkdir(parents=True)
    (pkg / "tests").mkdir(parents=True)
    (root / "tasks.py").write_text("import sys\nX = sys.platform\n", encoding="utf-8")
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["python"]\n',
        encoding="utf-8",
    )
    (pkg / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "demo-pkg"\n[ci]\nplatform-neutral = true\n',
        encoding="utf-8",
    )
    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "demo-pkg"\n'
        "dependencies = [\"colorama; os_name == 'nt'\"]\n",
        encoding="utf-8",
    )
    (pkg / "src" / "demo" / "mod.py").write_text(
        "import sys\ndef is_win() -> bool:\n    return sys.platform == 'win32'\n",
        encoding="utf-8",
    )
    (pkg / "tests" / "test_mod.py").write_text(
        "import pytest, sys\n"
        '@pytest.mark.skipif(sys.platform == "win32", reason="posix")\n'
        "def test_unix():\n    assert True\n",
        encoding="utf-8",
    )

    from livery.workshop import _steps
    from livery.workshop._extensions import installed_declaration, register_declared

    packages = discover_packages(root)
    declared = installed_declaration("python")
    assert declared is not None
    state = _steps.snapshot()
    try:
        _steps.restore(_steps.snapshot(initial=True))
        assert register_declared("python", declared.additions)
        assert _steps.step_for("lint.platform-scoping").platform_independent is True
        ctx = PhaseContext(root=root, packages=packages, step="lint.platform-scoping")
        with pytest.raises(Failed, match="platform-scoping rule") as exc_info:
            _platform_scoping.platform_scoping(ctx)
        text = str(exc_info.value)
        assert "packages/demo/src/demo/mod.py:3" in text
        assert "packages/demo/tests/test_mod.py:2" in text
        assert "packages/demo/pyproject.toml" in text
        # Root tasks.py is never judged by package platform-scoping.
        assert "tasks.py" not in text
    finally:
        _steps.restore(state)


# ---------------------------------------------------------------------------
# Happy paths: pure path helpers, routed tests, OS-pinned & non-neutral pkgs
# ---------------------------------------------------------------------------


def test_allows_pure_path_modules_and_unrelated_attributes() -> None:
    """``PurePosixPath``, ``PureWindowsPath``, ``posixpath``, ``ntpath`` are allowed."""
    source = """
import ntpath
import os
import pathlib
import platform
import posixpath
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath

def normalize(p: str) -> str:
    _ = (
        sys.version_info,
        os.environ,
        platform.python_version(),
        pathlib.Path(p),
        pathlib.PurePosixPath(p),
        pathlib.PureWindowsPath(p),
        Path(p),
        PurePosixPath(p),
        PureWindowsPath(p),
        posixpath.join("a", "b"),
        ntpath.join("a", "b"),
    )
    obj = type("O", (), {"platform": "x", "name": "y", "system": "z"})()
    return obj.platform + obj.name + obj.system + ("x".upper())
"""
    assert (
        _platform_scoping.python_file_problems(
            ast.parse(source), relative="packages/demo/src/demo/mod.py", is_test=False
        )
        == []
    )


def test_routed_tests_os_pinned_and_non_neutral_packages_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Routed tests, OS-pinned packages, workspace suite, and regular packages pass."""
    root = tmp_path / "ws"
    # 1. Neutral package with a routed Windows test file -> routed test is exempt!
    routed = _pkg(
        root,
        "routed",
        platform_neutral=True,
        test_routes=(TestRoute(paths=("tests/test_win.py",), runners=("windows",)),),
    )
    (routed.directory / "src" / "routed").mkdir(parents=True)
    (routed.directory / "src" / "routed" / "__init__.py").write_text(
        "import posixpath\nX = posixpath.join('a', 'b')\n", encoding="utf-8"
    )
    (routed.directory / "tests").mkdir(parents=True)
    (routed.directory / "tests" / "test_win.py").write_text(
        "import pytest, sys, winreg\n"
        '@pytest.mark.skipif(sys.platform != "win32", reason="win")\n'
        "def test_win():\n    assert winreg is not None\n",
        encoding="utf-8",
    )

    # 2. OS-pinned package with [ci] runners -> skipped even if platform_neutral=True!
    pinned = _pkg(
        root,
        "pinned",
        platform_neutral=True,
        runners=("windows",),
    )
    (pinned.directory / "src" / "pinned").mkdir(parents=True)
    (pinned.directory / "src" / "pinned" / "mod.py").write_text(
        "import winreg, sys\nX = sys.platform\n", encoding="utf-8"
    )

    # 3. Non-neutral Python package (platform_neutral=None -> python ext is not neutral)
    regular = _pkg(root, "regular", platform_neutral=None, extensions=("python",))
    (regular.directory / "src" / "regular").mkdir(parents=True)
    (regular.directory / "src" / "regular" / "mod.py").write_text(
        "import fcntl, sys\nX = sys.platform\n", encoding="utf-8"
    )

    # 4. Extension-inherited neutral package (astro declares platform-neutral = true)
    from livery.workshop import installed_declaration

    if installed_declaration("astro") is None:
        from types import SimpleNamespace
        from typing import Any

        def _fake_decl(name: str) -> Any:
            if name == "astro":
                return SimpleNamespace(platform_neutral=True)
            return installed_declaration(name)

        monkeypatch.setattr(_platform_scoping, "installed_declaration", _fake_decl)
    web = _pkg(root, "web", platform_neutral=None, extensions=("astro",))
    assert _platform_scoping.is_platform_neutral_package(web) is True
    assert _platform_scoping.is_platform_neutral_package(pinned) is False
    assert _platform_scoping.is_platform_neutral_package(regular) is False
    assert (
        _platform_scoping.is_platform_neutral_package(
            _pkg(root, "noext", platform_neutral=None, extensions=())
        )
        is False
    )
    ws_suite = Package(
        directory=root / WORKSPACE_TESTS,
        path=WORKSPACE_TESTS,
        name="ws-tests",
        depends=(),
        platform_neutral=True,
    )
    assert _platform_scoping.is_platform_neutral_package(ws_suite) is False

    # _is_routed_test non-matching prefix returns False cleanly.
    assert _platform_scoping._is_routed_test(routed, "other/tests/test_win.py") is False

    # No neutral packages -> fast empty return.
    assert _platform_scoping.problems(root, (pinned, regular)) == []

    # Neutral routed package passes completely!
    assert _platform_scoping.problems(root, (routed, pinned, regular, web)) == []

    # Narrowed file set excluding manifest passes cleanly.
    from livery.workshop import _steps
    from livery.workshop._extensions import installed_declaration, register_declared

    declared = installed_declaration("python")
    assert declared is not None
    state = _steps.snapshot()
    try:
        _steps.restore(_steps.snapshot(initial=True))
        assert register_declared("python", declared.additions)
        ctx = PhaseContext(
            root=root,
            packages=(routed, pinned, regular),
            files=("packages/routed/src/routed/__init__.py",),
            step="lint.platform-scoping",
        )
        _platform_scoping.platform_scoping(ctx)
    finally:
        _steps.restore(state)
