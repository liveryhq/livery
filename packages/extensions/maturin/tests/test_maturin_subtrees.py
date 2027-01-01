"""Subtree inheritance tests for maturin."""

from __future__ import annotations

from pathlib import Path

import pytest

from extensions_maturin_host import _bind_maturin_sdk_host as _bind_maturin_sdk_host
from livery.extensions.maturin import _ci
from livery.footman import Failed
from livery.workshop import Package, discover_packages


def _write_maturin_pkg(root: Path, rel_path: str, *, contract: str = "") -> Path:
    directory = root / rel_path
    slug = directory.name.replace("-", "_")
    (directory / "src" / slug).mkdir(parents=True, exist_ok=True)
    (directory / "src" / slug / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    (directory / "pyproject.toml").write_text(
        "[build-system]\n"
        'requires = ["maturin>=1.8,<2"]\n'
        'build-backend = "maturin"\n\n'
        f'[project]\nname = "demo-{directory.name}"\nversion = "0.1.0"\n'
        'requires-python = ">=3.12"\n',
        encoding="utf-8",
    )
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


def test_maturin_inherits_subtree_policy(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["maturin"]\n\n'
        '[subtrees."packages/rs".maturin]\n'
        'wheel-platforms = ["ubuntu-latest", "macos-latest"]\n'
        'wheel-builder = "host"\n',
        encoding="utf-8",
    )
    _write_maturin_pkg(root, "packages/rs/bind")
    _write_maturin_pkg(
        root,
        "packages/rs/override",
        contract=(
            '[maturin]\nwheel-platforms = ["windows-latest"]\n'
            'wheel-builder = "cibuildwheel"\n'
        ),
    )
    _write_py_pkg(root, "packages/rs/pure")
    _write_py_pkg(
        root,
        "packages/rs/bad-pure",
        contract='[maturin]\nwheel-platforms = ["ubuntu-latest"]\n',
    )
    pkgs = {p.path: p for p in discover_packages(root)}

    assert _ci.declared_wheel_platforms(pkgs["packages/rs/bind"]) == [
        "ubuntu-latest",
        "macos-latest",
    ]
    assert _ci.declared_wheel_builder(pkgs["packages/rs/bind"]) == "host"

    assert _ci.declared_wheel_platforms(pkgs["packages/rs/override"]) == [
        "windows-latest"
    ]
    assert _ci.declared_wheel_builder(pkgs["packages/rs/override"]) == "cibuildwheel"

    # Pure sibling ignores inherited subtree [maturin] wheel-platforms.
    assert _ci.declared_wheel_platforms(pkgs["packages/rs/pure"]) == []
    with pytest.raises(Failed, match="holds no maturin"):
        _ci.declared_wheel_platforms(pkgs["packages/rs/bad-pure"])

    # Detached package fallback branch.
    detached = Package(
        directory=tmp_path / "nowhere",
        path="packages/nowhere",
        name="nowhere",
        depends=(),
        extensions=("maturin",),
    )
    assert _ci.declared_wheel_builder(detached) == "cibuildwheel"
