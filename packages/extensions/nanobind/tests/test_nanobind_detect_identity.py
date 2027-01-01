"""Unit tests for ``nanobind`` ``package.detect`` and ``package.identity``."""

from __future__ import annotations

from pathlib import Path

from extensions_nanobind_host import _bind_nanobind_sdk_host as _bind_nanobind_sdk_host
from livery.extensions.nanobind import _ci
from livery.workshop import Package
from livery.workshop_sdk import ManifestIdentity


def test_nanobind_package_detect_and_identity(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    pkg_dir = root / "packages" / "ext"
    pkg_dir.mkdir(parents=True)
    detect = _ci.package_detect(root)
    assert detect(pkg_dir) is False

    (pkg_dir / "pyproject.toml").write_text("not = [valid", encoding="utf-8")
    assert detect(pkg_dir) is False

    (pkg_dir / "pyproject.toml").write_text(
        "[build-system]\nrequires = 'not-a-list'\n", encoding="utf-8"
    )
    assert detect(pkg_dir) is False

    (pkg_dir / "pyproject.toml").write_text(
        '[build-system]\nrequires = [123, "scikit-build-core>=0.10", ""]\n',
        encoding="utf-8",
    )
    assert detect(pkg_dir) is False

    (pkg_dir / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["scikit-build-core>=0.10", "nanobind>=2.7"]\n'
        '[project]\nname = "acme-ext"\ndescription = "NB"\n',
        encoding="utf-8",
    )
    assert detect(pkg_dir) is True

    pkg = Package(directory=pkg_dir, path="packages/ext", name="", depends=())
    assert _ci.package_identity(pkg) == ManifestIdentity(
        name="acme-ext", description="NB", publish=True
    )
