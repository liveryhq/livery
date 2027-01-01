"""Unit tests for ``python`` extension ``package.detect`` and ``package.identity``."""

from __future__ import annotations

from pathlib import Path

import pytest

from extensions_python_host import (
    _bind_python_sdk_host as _bind_python_sdk_host,
)
from livery.extensions.python import _answers
from livery.workshop._influence import Changes
from livery.workshop._packages import _root_package_detectors
from livery.workshop_sdk import (
    ManifestIdentity,
    Package,
)


def test_python_package_detect_and_read_pyproject(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text('[workspace]\nextensions = ["python"]\n')
    pkg = root / "packages" / "demo"
    pkg.mkdir(parents=True)
    detect = _root_package_detectors(root)["python"]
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


def test_the_layering_steps_widen_on_a_manifest_and_on_no_source(
    tmp_path: Path,
) -> None:
    from livery.extensions.python._parse import graph_changed

    (tmp_path / "packages" / "a").mkdir(parents=True)
    source = Changes(tmp_path, ("packages/a/src/a/__init__.py",))
    assert graph_changed(source) is False
    assert graph_changed(Changes(tmp_path, ("packages/a/workshop.toml",))) is True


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
        "livery.workshop._packages.package_file_bytes",
        lambda _r, _d, _f: b'[project]\nname = "ghost"\n',
    )
    data = _answers._read_pyproject(pkg_dir, root=root)
    assert data == {"project": {"name": "ghost"}}

    monkeypatch.setattr(
        "livery.workshop._packages.package_file_bytes",
        lambda _r, _d, _f: b"not = [valid",
    )
    assert _answers._read_pyproject(pkg_dir, root=root) == {}

    monkeypatch.setattr("livery.workshop._packages.is_sparse_checkout", lambda _r: True)
    monkeypatch.setattr(
        "livery.workshop._packages.sparse_file_bytes",
        lambda _r, _p: b"not = [valid",
    )
    ghost_pkg = Package(
        directory=pkg_dir, path="packages/ghost", name="ghost", depends=()
    )
    assert _backend.declared_test_requirements(ghost_pkg) == {}
