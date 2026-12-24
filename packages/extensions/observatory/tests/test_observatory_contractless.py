"""Contractless member tests for observatory snapshot helpers."""

from __future__ import annotations

from pathlib import Path

from livery.extensions.observatory._snapshot import (
    _discover_schedules,  # pyright: ignore[reportPrivateUsage]
    _package_health,  # pyright: ignore[reportPrivateUsage]
)


def test_observatory_snapshot_handles_contractless_packages(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    pkg_dir = root / "packages" / "alpha"
    (pkg_dir / "src" / "alpha").mkdir(parents=True)
    (pkg_dir / "src" / "alpha" / "__init__.py").write_text("")
    (pkg_dir / "tests").mkdir()
    (pkg_dir / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    (pkg_dir / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["uv_build>=0.11"]\nbuild-backend = "uv_build"\n\n'
        '[project]\nname = "acme-alpha"\nversion = "0.1.0"\n'
        'requires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\n'
        'extensions = ["python", "coverage", "observatory"]\n'
        "\n[coverage]\nfloor = 80\n",
        encoding="utf-8",
    )
    rows, at_100, neutral = _package_health(root, {})
    assert rows == [{"path": "alpha", "floor": 80, "measured": None, "neutral": False}]
    assert at_100 == 0
    assert neutral == 0
    assert isinstance(_discover_schedules(root), list)
