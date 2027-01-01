"""Contractless member tests for docs package readers and landing page."""

from __future__ import annotations

from pathlib import Path

from extensions_docs_host import (
    _bind_docs_sdk_host as _bind_docs_sdk_host,
)
from livery.extensions.docs._contract import package_generators
from livery.extensions.docs._packages_page import declared_place, write_packages_page
from livery.extensions.docs._site import package_coverage_reports, package_docs_extras
from livery.workshop import discover_packages


def test_docs_reads_contractless_packages_with_native_description(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ws"
    pkg_dir = root / "packages" / "alpha"
    (pkg_dir / "src" / "alpha").mkdir(parents=True)
    (pkg_dir / "src" / "alpha" / "__init__.py").write_text('"""Alpha."""\n')
    (pkg_dir / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["uv_build>=0.11"]\nbuild-backend = "uv_build"\n\n'
        '[project]\nname = "acme-alpha"\nversion = "0.1.0"\n'
        'description = "Native alpha description"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["python", "docs"]\n',
        encoding="utf-8",
    )
    (pkg,) = discover_packages(root)
    assert not (pkg_dir / "workshop.toml").exists()
    assert declared_place(pkg) is None
    assert package_generators(pkg) == []
    assert package_coverage_reports(pkg) == []
    assert package_docs_extras(pkg) == ([], [])
    landing = write_packages_page(root)
    assert landing is not None
    assert "Native alpha description" in landing.read_text("utf-8")
