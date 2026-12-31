"""Unit tests for ``cmake`` ``package.detect``."""

from __future__ import annotations

from pathlib import Path

from livery.extensions.cmake import _build
from livery.workshop._queries import PACKAGE_DETECT, answer
from livery.workshop._sdk_host import bind_workshop_host


def test_cmake_package_detect(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    pkg_dir = root / "packages" / "native"
    pkg_dir.mkdir(parents=True)
    (root / "workshop.toml").write_text('[workspace]\nextensions = ["cmake"]\n')
    decl_detect = answer(root, PACKAGE_DETECT)["cmake"]
    with bind_workshop_host(root, extension="cmake"):
        detect = _build.package_detect(root)
        assert detect(pkg_dir) is False
        assert decl_detect(pkg_dir) is False

        (pkg_dir / "CMakeLists.txt").write_text("project(native)\n", encoding="utf-8")
        assert detect(pkg_dir) is True
        assert decl_detect(pkg_dir) is True

        (pkg_dir / "pyproject.toml").write_text(
            '[project]\nname = "native"\n', encoding="utf-8"
        )
        assert detect(pkg_dir) is False
        assert decl_detect(pkg_dir) is False

        (pkg_dir / "workshop.toml").write_text("not = [valid", encoding="utf-8")
        assert detect(pkg_dir) is False

        (pkg_dir / "workshop.toml").write_text(
            '[scikit-build-core]\nkind = "module"\n', encoding="utf-8"
        )
        assert detect(pkg_dir) is False

        (pkg_dir / "workshop.toml").write_text(
            '[scikit-build-core]\nkind = "library"\n', encoding="utf-8"
        )
        assert detect(pkg_dir) is False
