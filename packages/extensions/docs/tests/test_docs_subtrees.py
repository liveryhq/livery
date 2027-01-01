"""Subtree inheritance tests for docs.prefix, docs.api, and docs digest."""

from __future__ import annotations

from pathlib import Path

import pytest

from extensions_docs_host import (
    _bind_docs_sdk_host as _bind_docs_sdk_host,
)
from livery.extensions.docs._digest import docs_input_digest
from livery.extensions.docs._packages_page import declared_place
from livery.footman import Failed
from livery.workshop import discover_packages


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


def test_docs_prefix_cascade_override_and_malformed_refusal(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["python", "docs"]\n\n'
        '[subtrees."packages/extensions".docs]\n'
        'prefix = "workshop.extensions"\n\n'
        '[subtrees."packages/extensions/experimental".docs]\n'
        'prefix = "workshop.experimental"\n\n'
        '[subtrees."packages/bad".docs]\n'
        'prefix = "not valid prefix"\n',
        encoding="utf-8",
    )
    _write_py_pkg(root, "packages/extensions/ruff")
    _write_py_pkg(root, "packages/extensions/experimental/beta")
    _write_py_pkg(
        root,
        "packages/extensions/custom",
        contract='[docs]\nname = "custom.place"\n',
    )
    _write_py_pkg(root, "packages/bad/pkg")
    pkgs = {p.path: p for p in discover_packages(root)}

    assert declared_place(pkgs["packages/extensions/ruff"]) == (
        "workshop",
        "extensions",
        "ruff",
    )
    assert declared_place(pkgs["packages/extensions/experimental/beta"]) == (
        "workshop",
        "experimental",
        "beta",
    )
    assert declared_place(pkgs["packages/extensions/custom"]) == ("custom", "place")
    with pytest.raises(Failed, match=r"workshop\.toml: \[docs\] prefix"):
        declared_place(pkgs["packages/bad/pkg"])


def test_docs_digest_changes_with_subtree_api_and_prefix(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["python", "docs"]\n\n'
        '[subtrees."packages/extensions".docs]\n'
        'prefix = "workshop.extensions"\n'
        "api = true\n",
        encoding="utf-8",
    )
    _write_py_pkg(root, "packages/extensions/alpha")
    digest_on = docs_input_digest(root)

    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["python", "docs"]\n\n'
        '[subtrees."packages/extensions".docs]\n'
        'prefix = "workshop.extensions"\n'
        "api = false\n",
        encoding="utf-8",
    )
    digest_off = docs_input_digest(root)
    assert digest_on != digest_off


def test_effective_docs_table_handles_detached_package(tmp_path: Path) -> None:
    from livery.extensions.docs._contract import effective_docs_table
    from livery.workshop_sdk import Package

    detached = Package(
        directory=tmp_path / "nowhere",
        path="packages/nowhere",
        name="nowhere",
        depends=(),
    )
    assert effective_docs_table(detached) == {}
