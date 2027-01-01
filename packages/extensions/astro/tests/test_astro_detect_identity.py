"""Unit tests for ``astro`` ``package.detect`` and ``package.identity``."""

from __future__ import annotations

import json
from pathlib import Path

from livery.extensions.astro import _answers
from livery.workshop import ManifestIdentity, Package
from livery.workshop._queries import (
    GRAPH_MANIFEST_EDGES,
    PACKAGE_DETECT,
    PACKAGE_IDENTITY,
    answer,
)
from livery.workshop_sdk import PackageInfo, bind_host
from livery.workshop_sdk.testing import MemoryHost


def test_astro_package_detect_and_identity(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    pkg_dir = root / "packages" / "site"
    pkg_dir.mkdir(parents=True)
    (root / "workshop.toml").write_text('[workspace]\nextensions = ["astro"]\n')
    detectors = answer(root, PACKAGE_DETECT)
    detect = detectors["astro"]
    direct_detect = _answers.package_detect(root)
    assert detect(pkg_dir) is False
    assert direct_detect(pkg_dir) is False

    (pkg_dir / "package.json").write_text("{bad", encoding="utf-8")
    assert direct_detect(pkg_dir) is False
    (pkg_dir / "package.json").write_text("[]", encoding="utf-8")
    assert direct_detect(pkg_dir) is False

    (pkg_dir / "package.json").write_text(
        json.dumps({"name": "@acme/plain"}), encoding="utf-8"
    )
    assert detect(pkg_dir) is False
    assert direct_detect(pkg_dir) is False

    (pkg_dir / "astro.config.mjs").write_text("export default {};\n", encoding="utf-8")
    assert detect(pkg_dir) is True
    assert direct_detect(pkg_dir) is True
    (pkg_dir / "astro.config.mjs").unlink()

    (pkg_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "@acme/site",
                "description": "Docs site",
                "private": True,
                "dependencies": {"astro": "^5.0.0"},
            }
        ),
        encoding="utf-8",
    )
    assert detect(pkg_dir) is True

    pkg = Package(
        directory=pkg_dir,
        path="packages/site",
        name="",
        depends=(),
        extensions=("astro",),
    )
    assert answer(pkg, PACKAGE_IDENTITY) == ManifestIdentity(
        name="@acme/site", description="Docs site", publish=False
    )

    (pkg_dir / "package.json").write_text("not json", encoding="utf-8")
    assert answer(pkg, PACKAGE_IDENTITY) is None

    (pkg_dir / "package.json").write_text(json.dumps({"name": "  "}), encoding="utf-8")
    assert answer(pkg, PACKAGE_IDENTITY) is None

    # Sparse/VFS host path when package.json is served from MemoryHost.
    mem = MemoryHost(
        files={
            "packages/site/package.json": json.dumps(
                {"name": "@acme/sparse", "description": "Sparse"}
            ).encode("utf-8")
        }
    )
    with bind_host(mem):
        assert _answers.package_identity(
            PackageInfo(path="packages/site", name="site", version="0.0.0")
        ) == {
            "name": "@acme/sparse",
            "description": "Sparse",
            "publish": True,
        }


def test_astro_manifest_edges_skips_empty_sibling_name(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text('[workspace]\nextensions = ["astro"]\n')
    site = root / "packages" / "site"
    site.mkdir(parents=True)
    (site / "package.json").write_text(
        json.dumps({"name": "@acme/site", "dependencies": {"astro": "^5.0.0"}}),
        encoding="utf-8",
    )
    unnamed = root / "packages" / "unnamed"
    unnamed.mkdir(parents=True)
    (unnamed / "astro.config.mjs").write_text("export default {};\n", encoding="utf-8")
    (unnamed / "package.json").write_text(
        json.dumps({"dependencies": {"astro": "^5.0.0"}}), encoding="utf-8"
    )
    missing = Package(
        directory=root / "packages" / "missing",
        path="packages/missing",
        name="",
        depends=(),
        extensions=("astro",),
    )
    assert answer(missing, GRAPH_MANIFEST_EDGES) == ()
    pkg = Package(
        directory=site,
        path="packages/site",
        name="@acme/site",
        depends=(),
        extensions=("astro",),
    )
    assert answer(pkg, GRAPH_MANIFEST_EDGES) == ()
