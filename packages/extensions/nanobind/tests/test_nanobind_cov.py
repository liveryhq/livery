"""Additional cross-platform coverage tests for livery-extensions-nanobind."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import livery.footman as footman
from livery.extensions import python
from livery.extensions.nanobind import _ci, _container, _stubtest
from livery.toolroom.env import Home
from livery.workshop import _tools
from livery.workshop._packages import Package


def test_conan_environment_linux_container_with_and_without_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux container mounts store, conan home, and optional workspace."""
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["nanobind"]\n',
        encoding="utf-8",
    )
    home = Home(tmp_path / "toolroom")
    provider = tmp_path / "provider" / "conan_provider.cmake"
    provider.parent.mkdir(parents=True)
    provider.write_text("# provider\n", encoding="utf-8")
    conan_home = tmp_path / "conan-home"

    monkeypatch.setattr(_tools, "store_home", lambda: home)
    monkeypatch.setattr(
        _container,
        "conan_tools",
        lambda _root: (str(provider), str(tmp_path / "bin"), ""),
    )
    monkeypatch.setattr(_container, "conan_version", lambda _root, _conan: "2.32.0")
    monkeypatch.setenv("CONAN_HOME", str(conan_home))
    monkeypatch.setattr(sys, "platform", "linux")

    # Without conanws.yml: Linux env sets mounts and before-all install only.
    env_no_ws = _container.conan_environment(root)
    assert env_no_ws["CMAKE_CONAN_PROVIDER"] == str(provider)
    assert env_no_ws["CONAN_HOME"] == str(conan_home)
    assert env_no_ws["CIBW_ENVIRONMENT_PASS_LINUX"] == (
        "CMAKE_CONAN_PROVIDER CONAN_HOME CONAN_INSTALL_ARGS"
        " SKBUILD_WHEEL_PY_API CMAKE_ARGS"
    )
    assert env_no_ws["CIBW_BEFORE_ALL_LINUX"] == _container.container_conan_install(
        "2.32.0"
    )
    assert env_no_ws["CIBW_CONTAINER_ENGINE"].startswith("docker; create_args: ")
    assert f"-v {root}:{root}" in env_no_ws["CIBW_CONTAINER_ENGINE"]
    assert f"-v {home.root}:{home.root}" in env_no_ws["CIBW_CONTAINER_ENGINE"]
    assert f"-v {conan_home}:{conan_home}" in env_no_ws["CIBW_CONTAINER_ENGINE"]
    assert _container.CONTAINER_WORKSPACE not in env_no_ws["CIBW_CONTAINER_ENGINE"]

    # With conanws.yml: Linux env mounts the generated workspace file read-only.
    (root / "conanws.yml").write_text("workspace_generator: true\n", encoding="utf-8")
    env_with_ws = _container.conan_environment(root)
    expected_ws = root / ".workshop" / ".cache" / "conan" / "conanws.yml"
    assert expected_ws.is_file()
    assert (
        f"-v {expected_ws}:{_container.CONTAINER_WORKSPACE}:ro"
        in env_with_ws["CIBW_CONTAINER_ENGINE"]
    )


def test_conan_environment_non_linux_omits_container_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-Linux platforms omit the Linux container engine and install variables."""
    root = tmp_path / "ws"
    root.mkdir()
    home = Home(tmp_path / "toolroom")
    provider = tmp_path / "provider" / "conan_provider.cmake"
    conan_home = tmp_path / "conan-home"

    monkeypatch.setattr(_tools, "store_home", lambda: home)
    monkeypatch.setattr(
        _container,
        "conan_tools",
        lambda _root: (str(provider), str(tmp_path / "bin"), ""),
    )
    monkeypatch.setenv("CONAN_HOME", str(conan_home))
    monkeypatch.setattr(sys, "platform", "darwin")

    env = _container.conan_environment(root)
    assert env == {
        "CMAKE_CONAN_PROVIDER": str(provider),
        "CONAN_HOME": str(conan_home),
    }
    assert conan_home.is_dir()


def test_declared_wheel_builder_and_stubtest_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Cover ``declared_wheel_builder`` and all branches of ``_stubtest.stubtest``."""
    ghost = Package(
        directory=tmp_path / "ghost",
        path="packages/ghost",
        name="ghost",
        depends=(),
        extensions=("nanobind",),
    )
    assert _ci.declared_wheel_builder(ghost) == "cibuildwheel"

    ext_dir = tmp_path / "packages" / "ext"
    (ext_dir / "src" / "acme" / "ext").mkdir(parents=True)
    (ext_dir / "workshop.toml").write_text(
        'extensions = ["nanobind"]\nname = "acme-ext"\n\n'
        '[nanobind]\nwheel-platforms = ["macos-latest"]\nwheel-builder = "host"\n',
        encoding="utf-8",
    )
    pkg = Package(
        directory=ext_dir,
        path="packages/ext",
        name="acme-ext",
        depends=(),
        extensions=("nanobind",),
    )
    assert _ci.declared_wheel_builder(pkg) == "host"

    ctx: Any = SimpleNamespace(member=pkg, root=tmp_path)

    # 1. Skips when WORKSHOP_SKIP_NATIVE_SYNC=1.
    monkeypatch.setenv("WORKSHOP_SKIP_NATIVE_SYNC", "1")
    _stubtest.stubtest(ctx)
    assert "skipped (WORKSHOP_SKIP_NATIVE_SYNC=1)" in capsys.readouterr().out
    monkeypatch.delenv("WORKSHOP_SKIP_NATIVE_SYNC")

    # 2. No .pyi stubs -> silent no-op.
    _stubtest.stubtest(ctx)
    assert capsys.readouterr().out == ""

    # 3. With _native.pyi, unavailable module/mypy skips gracefully.
    (ext_dir / "src" / "acme" / "ext" / "_native.pyi").write_text(
        "def native_hello() -> str: ...\n", encoding="utf-8"
    )
    probe_code = [1]
    verified: list[str] = []
    monkeypatch.setattr(
        footman,
        "run",
        lambda argv, **_kw: SimpleNamespace(
            code=probe_code[0], stdout=json.dumps(argv), stderr=""
        ),
    )
    monkeypatch.setattr(
        python,
        "verify_native_stubs",
        lambda member, *_a, **_kw: verified.append(member.name),
    )
    _stubtest.stubtest(ctx)
    assert "native module or mypy unavailable" in capsys.readouterr().out
    assert verified == []

    # 4. When probe succeeds, delegates to python.verify_native_stubs.
    probe_code[0] = 0
    _stubtest.stubtest(ctx)
    assert verified == ["acme-ext"]
