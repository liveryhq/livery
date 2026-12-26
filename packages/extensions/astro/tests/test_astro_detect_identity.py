"""Unit tests for ``astro`` ``package.detect`` and ``package.identity``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from livery.extensions.astro import _answers
from livery.workshop import ManifestIdentity, Package


def test_astro_package_detect_and_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    pkg_dir = root / "packages" / "site"
    pkg_dir.mkdir(parents=True)
    detect = _answers.package_detect(root)
    assert detect(pkg_dir) is False

    (pkg_dir / "package.json").write_text(
        json.dumps({"name": "@acme/plain"}), encoding="utf-8"
    )
    assert detect(pkg_dir) is False

    (pkg_dir / "astro.config.mjs").write_text("export default {};\n", encoding="utf-8")
    assert detect(pkg_dir) is True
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

    pkg = Package(directory=pkg_dir, path="packages/site", name="", depends=())
    assert _answers.package_identity(pkg) == ManifestIdentity(
        name="@acme/site", description="Docs site", publish=False
    )

    (pkg_dir / "package.json").write_text("not json", encoding="utf-8")
    assert _answers.package_identity(pkg) is None

    (pkg_dir / "package.json").write_text(json.dumps({"name": "  "}), encoding="utf-8")
    assert _answers.package_identity(pkg) is None

    # Detached missing manifest returns None cleanly.
    detached = Package(
        directory=tmp_path / "detached", path="packages/detached", name="", depends=()
    )
    assert _answers.package_identity(detached) is None

    # Sparse fallback path when package.json is not on disk.
    (pkg_dir / "package.json").unlink()
    monkeypatch.setattr(
        _answers,
        "_read_package_json",
        lambda _r, _d: {"name": "@acme/sparse", "description": "Sparse"},
    )
    assert _answers.package_identity(pkg) == ManifestIdentity(
        name="@acme/sparse", description="Sparse", publish=True
    )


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
    )
    assert _answers.manifest_edges(missing) == ()
    pkg = Package(directory=site, path="packages/site", name="@acme/site", depends=())
    assert _answers.manifest_edges(pkg) == ()
