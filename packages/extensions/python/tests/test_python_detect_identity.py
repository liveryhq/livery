"""Unit tests for ``python`` extension ``package.detect`` and ``package.identity``."""

from __future__ import annotations

from pathlib import Path

import pytest

from livery.extensions.python import _answers
from livery.workshop import ManifestIdentity, Package


def test_python_package_detect_and_read_pyproject(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text('[workspace]\nextensions = ["python"]\n')
    pkg = root / "packages" / "demo"
    pkg.mkdir(parents=True)
    detect = _answers.package_detect(root)
    assert detect(pkg) is False
    assert _answers._read_pyproject(pkg, root=root) == {}

    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndescription = "Demo pkg"\n'
        'classifiers = ["Private :: Do Not Upload"]\n',
        encoding="utf-8",
    )
    assert detect(pkg) is True
    assert _answers._read_pyproject(pkg, root=root)["project"] == {
        "name": "demo",
        "description": "Demo pkg",
        "classifiers": ["Private :: Do Not Upload"],
    }


def test_python_pyproject_identity_variants(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    pkg_dir = root / "packages" / "demo"
    pkg_dir.mkdir(parents=True)
    pkg = Package(directory=pkg_dir, path="packages/demo", name="", depends=())

    assert _answers.pyproject_identity(pkg) is None

    (pkg_dir / "pyproject.toml").write_text(
        "[tool.other]\nflag = true\n", encoding="utf-8"
    )
    assert _answers.pyproject_identity(pkg) is None

    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "   "\n', encoding="utf-8"
    )
    assert _answers.pyproject_identity(pkg) is None

    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndescription = "Public"\n', encoding="utf-8"
    )
    assert _answers.pyproject_identity(pkg) == ManifestIdentity(
        name="demo", description="Public", publish=True
    )

    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nclassifiers = ["Private :: Do Not Upload"]\n',
        encoding="utf-8",
    )
    assert _answers.package_identity(pkg) == ManifestIdentity(
        name="demo", description="", publish=False
    )

    # Detached fake Package without matching root path still returns None cleanly.
    detached = Package(
        directory=tmp_path / "other", path="packages/other", name="", depends=()
    )
    assert _answers.pyproject_identity(detached) is None


def test_python_read_pyproject_with_root_sparse_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.python import _backend

    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text('[workspace]\nextensions = ["python"]\n')
    pkg_dir = root / "packages" / "ghost"
    monkeypatch.setattr(
        "livery.workshop.package_file_bytes",
        lambda _r, _d, _f: b'[project]\nname = "ghost"\n',
    )
    data = _answers._read_pyproject(pkg_dir, root=root)
    assert data == {"project": {"name": "ghost"}}

    monkeypatch.setattr(
        "livery.workshop.package_file_bytes",
        lambda _r, _d, _f: b"not = [valid",
    )
    assert _answers._read_pyproject(pkg_dir, root=root) == {}

    monkeypatch.setattr("livery.workshop.is_sparse_checkout", lambda _r: True)
    monkeypatch.setattr(
        "livery.workshop.sparse_file_bytes",
        lambda _r, _p: b"not = [valid",
    )
    ghost_pkg = Package(
        directory=pkg_dir, path="packages/ghost", name="ghost", depends=()
    )
    assert _backend.declared_test_requirements(ghost_pkg) == {}
