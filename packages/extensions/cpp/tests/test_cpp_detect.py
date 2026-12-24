"""Unit tests for ``cpp`` ``package.detect``."""

from __future__ import annotations

from pathlib import Path

from livery.extensions.cpp import _language


def test_cpp_package_detect(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    pkg_dir = root / "packages" / "native"
    pkg_dir.mkdir(parents=True)
    detect = _language.package_detect(root)
    assert detect(pkg_dir) is False

    (pkg_dir / "CMakeLists.txt").write_text("project(native)\n", encoding="utf-8")
    assert detect(pkg_dir) is True

    (pkg_dir / "pyproject.toml").write_text('[project]\nname = "x"\n')
    assert detect(pkg_dir) is False

    (pkg_dir / "pyproject.toml").unlink()
    (pkg_dir / "Cargo.toml").write_text('[package]\nname = "x"\n')
    assert detect(pkg_dir) is False
