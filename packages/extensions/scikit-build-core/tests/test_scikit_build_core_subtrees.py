"""Subtree inheritance tests for scikit-build-core."""

from __future__ import annotations

from pathlib import Path

import pytest

from livery.extensions.scikit.build.core import _ci
from livery.footman import Failed
from livery.workshop import Package, discover_packages
from livery.workshop._sdk_host import bind_workshop_host


def _write_sbc_pkg(root: Path, rel_path: str, *, contract: str = "") -> Path:
    directory = root / rel_path
    slug = directory.name.replace("-", "_")
    (directory / "src" / slug).mkdir(parents=True, exist_ok=True)
    (directory / "src" / slug / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    (directory / "pyproject.toml").write_text(
        "[build-system]\n"
        'requires = ["scikit-build-core>=0.10"]\n'
        'build-backend = "scikit_build_core.build"\n\n'
        f'[project]\nname = "demo-{directory.name}"\nversion = "0.1.0"\n'
        'requires-python = ">=3.12"\n',
        encoding="utf-8",
    )
    (directory / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.20)\n")
    if contract:
        (directory / "workshop.toml").write_text(contract, encoding="utf-8")
    return directory


def test_scikit_build_core_inherits_subtree_policy(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["scikit-build-core"]\n\n'
        '[subtrees."packages/native".scikit-build-core]\n'
        'wheel-platforms = ["ubuntu-latest", "windows-latest"]\n'
        'wheel-builder = "host"\n'
        "allow-pure-fallback = true\n",
        encoding="utf-8",
    )
    _write_sbc_pkg(root, "packages/native/mod")
    _write_sbc_pkg(
        root,
        "packages/native/override",
        contract=(
            '[scikit-build-core]\nwheel-platforms = ["macos-latest"]\n'
            'wheel-builder = "cibuildwheel"\nallow-pure-fallback = false\n'
        ),
    )
    _write_sbc_pkg(
        root,
        "packages/native/headers",
        contract='[scikit-build-core]\nkind = "library"\n',
    )
    _write_sbc_pkg(
        root,
        "packages/native/bad-headers",
        contract=(
            '[scikit-build-core]\nkind = "library"\n'
            'wheel-platforms = ["ubuntu-latest"]\n'
        ),
    )
    pkgs = {p.path: p for p in discover_packages(root)}

    with bind_workshop_host(root, extension="scikit-build-core"):
        assert _ci.declared_wheel_platforms(pkgs["packages/native/mod"]) == [
            "ubuntu-latest",
            "windows-latest",
        ]
        assert _ci.declared_wheel_builder(pkgs["packages/native/mod"]) == "host"
        assert _ci.declared_allow_pure_fallback(pkgs["packages/native/mod"]) is True

        assert _ci.declared_wheel_platforms(pkgs["packages/native/override"]) == [
            "macos-latest"
        ]
        assert (
            _ci.declared_wheel_builder(pkgs["packages/native/override"])
            == "cibuildwheel"
        )
        assert (
            _ci.declared_allow_pure_fallback(pkgs["packages/native/override"]) is False
        )

        # Library sibling ignores inherited wheel-platforms.
        assert _ci.declared_wheel_platforms(pkgs["packages/native/headers"]) == []
        with pytest.raises(Failed, match="builds no scikit-build-core module"):
            _ci.declared_wheel_platforms(pkgs["packages/native/bad-headers"])

        # Detached package fallback branch.
        detached = Package(
            directory=tmp_path / "nowhere",
            path="packages/nowhere",
            name="nowhere",
            depends=(),
            extensions=("scikit-build-core",),
        )
        assert _ci.declared_wheel_builder(detached) == "cibuildwheel"
        assert _ci.declared_allow_pure_fallback(detached) is False
