"""Subtree inheritance tests for mkdocstrings ``declines_api``."""

from __future__ import annotations

from pathlib import Path

from livery.extensions.mkdocstrings import _pages as mk_pages
from livery.workshop import Package, discover_packages
from livery.workshop._sdk_host import bind_workshop_host


def _write_py_pkg(root: Path, rel_path: str, *, contract: str = "") -> Path:
    directory = root / rel_path
    slug = directory.name.replace("-", "_")
    (directory / "src" / slug).mkdir(parents=True, exist_ok=True)
    (directory / "src" / slug / "__init__.py").write_text('"""Demo."""\n')
    (directory / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["uv_build>=0.11"]\nbuild-backend = "uv_build"\n\n'
        f'[project]\nname = "demo-{directory.name}"\nversion = "0.1.0"\n'
        'requires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    if contract:
        (directory / "workshop.toml").write_text(contract, encoding="utf-8")
    return directory


def test_mkdocstrings_declines_api_inherits_subtree(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["python", "docs"]\n\n'
        '[subtrees."packages/noapi".docs]\napi = false\n',
        encoding="utf-8",
    )
    _write_py_pkg(root, "packages/noapi/py")
    _write_py_pkg(root, "packages/noapi/py-on", contract="[docs]\napi = true\n")
    pkgs = {p.path: p for p in discover_packages(root)}
    with bind_workshop_host(root, extension="mkdocstrings"):
        assert mk_pages.declines_api(pkgs["packages/noapi/py"]) is True
        assert mk_pages.declines_api(pkgs["packages/noapi/py-on"]) is False

        detached = Package(
            directory=tmp_path / "nowhere",
            path="packages/nowhere",
            name="nowhere",
            depends=(),
        )
        assert mk_pages.declines_api(detached) is False
