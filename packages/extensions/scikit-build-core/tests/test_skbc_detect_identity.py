"""Unit tests for ``scikit-build-core`` ``package.detect`` and ``package.identity``."""

from __future__ import annotations

from pathlib import Path

from livery.extensions.scikit.build.core import _ci
from livery.workshop import Package
from livery.workshop._sdk_host import bind_workshop_host
from livery.workshop_sdk import ManifestIdentity


def test_scikit_build_core_package_detect_and_identity(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    pkg_dir = root / "packages" / "mod"
    pkg_dir.mkdir(parents=True)
    with bind_workshop_host(root, extension="scikit-build-core"):
        detect = _ci.package_detect(root)
        assert detect(pkg_dir) is False

        (pkg_dir / "pyproject.toml").write_text("not = [valid", encoding="utf-8")
        assert detect(pkg_dir) is False

        (pkg_dir / "pyproject.toml").write_text(
            '[project]\nname = "mod"\n', encoding="utf-8"
        )
        assert detect(pkg_dir) is False

        (pkg_dir / "pyproject.toml").write_text(
            "[build-system]\n"
            'requires = [123, "", "nanobind>=2.5", "scikit-build-core"]\n',
            encoding="utf-8",
        )
        assert detect(pkg_dir) is False

        (pkg_dir / "pyproject.toml").write_text(
            '[build-system]\nrequires = ["scikit_build_core>=0.10"]\n'
            '[project]\nname = "acme-mod"\ndescription = "SK"\n',
            encoding="utf-8",
        )
        assert detect(pkg_dir) is True

        (pkg_dir / "pyproject.toml").write_text(
            '[build-system]\nbuild-backend = "scikit_build_core.build"\n'
            '[project]\nname = "acme-mod"\n',
            encoding="utf-8",
        )
        assert detect(pkg_dir) is True

        (pkg_dir / "pyproject.toml").write_text(
            "[build-system]\n"
            'build-backend = "uv_build"\n[project]\nname = "acme-mod"\n',
            encoding="utf-8",
        )
        assert detect(pkg_dir) is False

        (pkg_dir / "workshop.toml").write_text("broken = [\n", encoding="utf-8")
        assert detect(pkg_dir) is False
        (pkg_dir / "workshop.toml").write_text(
            '[scikit-build-core]\nkind = "module"\n', encoding="utf-8"
        )
        assert detect(pkg_dir) is False
        (pkg_dir / "workshop.toml").write_text(
            '[scikit-build-core]\nkind = "library"\n', encoding="utf-8"
        )
        assert detect(pkg_dir) is True

        pkg = Package(directory=pkg_dir, path="packages/mod", name="", depends=())
        assert _ci.package_identity(pkg) == ManifestIdentity(
            name="acme-mod", description="", publish=True
        )
