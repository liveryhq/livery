"""Contractless member tests for pytest layout scoping and sys.path."""

from __future__ import annotations

from pathlib import Path

from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
)
from livery.extensions.pytest._layout import (
    _is_layout_package_dir,
    _scoped_packages,
    _test_sys_paths,
    offenders,
)


def test_pytest_layout_handles_contractless_members(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    pkg_dir = root / "packages" / "alpha"
    (pkg_dir / "src" / "alpha").mkdir(parents=True)
    (pkg_dir / "src" / "alpha" / "__init__.py").write_text("")
    (pkg_dir / "tests").mkdir()
    (pkg_dir / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    (pkg_dir / "tests" / "bad_helper.py").write_text("VALUE = 1\n")
    (pkg_dir / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["uv_build>=0.11"]\nbuild-backend = "uv_build"\n\n'
        '[project]\nname = "acme-alpha"\nversion = "0.1.0"\n'
        'requires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["python", "pytest"]\n',
        encoding="utf-8",
    )
    assert _scoped_packages(root, ["packages/alpha/tests/test_ok.py"]) == (
        pkg_dir.resolve(),
    )
    assert (pkg_dir / "tests") in _test_sys_paths(root, [])
    found = offenders(root)
    assert [(path.name, wanted) for path, wanted in found] == [
        ("bad_helper.py", "alpha_bad_helper.py")
    ]
    # Pure-stdlib Cargo.toml marker check distinguishes package from virtual workspace.
    crate = root / "packages" / "rs-crate"
    crate.mkdir()
    (crate / "Cargo.toml").write_text('[package]\nname = "rs"\n', encoding="utf-8")
    assert _is_layout_package_dir(crate) is True
    virtual = root / "packages" / "rs-ws"
    virtual.mkdir()
    (virtual / "Cargo.toml").write_text("[workspace]\nmembers = []\n", encoding="utf-8")
    assert _is_layout_package_dir(virtual) is False
