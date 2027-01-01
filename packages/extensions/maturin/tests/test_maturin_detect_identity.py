"""Unit tests for ``maturin`` ``package.detect`` and ``package.identity``."""

from __future__ import annotations

from pathlib import Path

from extensions_maturin_host import _bind_maturin_sdk_host as _bind_maturin_sdk_host
from livery.extensions.maturin import _ci
from livery.workshop import Package
from livery.workshop_sdk import ManifestIdentity


def test_maturin_package_detect_and_identity(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    pkg_dir = root / "packages" / "rsmod"
    pkg_dir.mkdir(parents=True)
    detect = _ci.package_detect(root)
    assert detect(pkg_dir) is False

    (pkg_dir / "pyproject.toml").write_text("not = [valid", encoding="utf-8")
    assert detect(pkg_dir) is False

    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "rsmod"\n', encoding="utf-8"
    )
    assert detect(pkg_dir) is False

    (pkg_dir / "pyproject.toml").write_text(
        '[build-system]\nrequires = [123, "", "maturin>=1.8,<2"]\n'
        '[project]\nname = "acme-rsmod"\ndescription = "Mat"\n',
        encoding="utf-8",
    )
    assert detect(pkg_dir) is True

    (pkg_dir / "pyproject.toml").write_text(
        '[build-system]\nbuild-backend = "maturin"\n[project]\nname = "acme-rsmod"\n',
        encoding="utf-8",
    )
    assert detect(pkg_dir) is True

    (pkg_dir / "pyproject.toml").write_text(
        '[build-system]\nbuild-backend = "maturin.pep517"\n'
        '[project]\nname = "acme-rsmod"\n',
        encoding="utf-8",
    )
    assert detect(pkg_dir) is True

    (pkg_dir / "pyproject.toml").write_text(
        '[build-system]\nbuild-backend = "uv_build"\n[project]\nname = "acme-rsmod"\n',
        encoding="utf-8",
    )
    assert detect(pkg_dir) is False

    pkg = Package(directory=pkg_dir, path="packages/rsmod", name="", depends=())
    assert _ci.package_identity(pkg) == ManifestIdentity(
        name="acme-rsmod", description="", publish=True
    )
