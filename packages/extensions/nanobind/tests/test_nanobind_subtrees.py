"""Subtree inheritance tests for nanobind and [wheels] abi."""

from __future__ import annotations

from pathlib import Path

import pytest

from extensions_nanobind_host import _bind_nanobind_sdk_host as _bind_nanobind_sdk_host
from livery.extensions.nanobind import _ci
from livery.extensions.python import _wheels
from livery.footman import Failed
from livery.workshop import Package, discover_packages


def _write_nanobind_pkg(root: Path, rel_path: str, *, contract: str = "") -> Path:
    directory = root / rel_path
    slug = directory.name.replace("-", "_")
    (directory / "src" / slug).mkdir(parents=True, exist_ok=True)
    (directory / "src" / slug / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    (directory / "pyproject.toml").write_text(
        "[build-system]\n"
        'requires = ["scikit-build-core>=0.10", "nanobind>=2.7"]\n'
        'build-backend = "scikit_build_core.build"\n\n'
        f'[project]\nname = "demo-{directory.name}"\nversion = "0.1.0"\n'
        'requires-python = ">=3.12"\n',
        encoding="utf-8",
    )
    (directory / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.20)\n")
    (directory / "conanfile.py").write_text("from conan import ConanFile\n")
    if contract:
        (directory / "workshop.toml").write_text(contract, encoding="utf-8")
    return directory


def _write_py_pkg(root: Path, rel_path: str, *, contract: str = "") -> Path:
    directory = root / rel_path
    slug = directory.name.replace("-", "_")
    (directory / "src" / slug).mkdir(parents=True, exist_ok=True)
    (directory / "src" / slug / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    (directory / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["uv_build>=0.11"]\nbuild-backend = "uv_build"\n\n'
        f'[project]\nname = "demo-{directory.name}"\nversion = "0.1.0"\n'
        'requires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    if contract:
        (directory / "workshop.toml").write_text(contract, encoding="utf-8")
    return directory


def test_nanobind_and_wheels_abi_inherit_from_subtree(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["nanobind"]\n\n'
        '[subtrees."packages/native".nanobind]\n'
        'wheel-platforms = ["ubuntu-latest", "macos-latest"]\n'
        'wheel-builder = "host"\n\n'
        '[subtrees."packages/native".wheels]\n'
        'abi = "stable"\n',
        encoding="utf-8",
    )
    _write_nanobind_pkg(root, "packages/native/geo")
    _write_nanobind_pkg(
        root,
        "packages/native/override",
        contract=(
            '[nanobind]\nwheel-platforms = ["windows-latest"]\n'
            'wheel-builder = "cibuildwheel"\n\n'
            '[wheels]\nabi = "per-interpreter"\n'
        ),
    )
    _write_py_pkg(root, "packages/native/pure")
    _write_py_pkg(
        root,
        "packages/native/bad-pure",
        contract='[nanobind]\nwheel-platforms = ["ubuntu-latest"]\n',
    )
    pkgs = {p.path: p for p in discover_packages(root)}

    assert _ci.declared_wheel_platforms(pkgs["packages/native/geo"]) == [
        "ubuntu-latest",
        "macos-latest",
    ]
    assert _ci.declared_wheel_builder(pkgs["packages/native/geo"]) == "host"
    assert _wheels.declared_wheel_abi(pkgs["packages/native/geo"]) == "stable"

    assert _ci.declared_wheel_platforms(pkgs["packages/native/override"]) == [
        "windows-latest"
    ]
    assert (
        _ci.declared_wheel_builder(pkgs["packages/native/override"]) == "cibuildwheel"
    )
    assert (
        _wheels.declared_wheel_abi(pkgs["packages/native/override"])
        == "per-interpreter"
    )

    # Pure sibling ignores inherited subtree [nanobind] wheel-platforms.
    assert _ci.declared_wheel_platforms(pkgs["packages/native/pure"]) == []
    with pytest.raises(Failed, match="holds no nanobind"):
        _ci.declared_wheel_platforms(pkgs["packages/native/bad-pure"])

    # Detached package fallback branches.
    detached = Package(
        directory=tmp_path / "nowhere",
        path="packages/nowhere",
        name="nowhere",
        depends=(),
        extensions=("nanobind",),
    )
    assert _ci.declared_wheel_builder(detached) == "cibuildwheel"
    assert _wheels.declared_wheel_abi(detached) == "mixed"
    with pytest.raises(Failed, match="missing"):
        _ci.declared_wheel_platforms(detached)
