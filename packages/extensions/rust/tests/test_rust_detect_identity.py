"""Unit tests for ``rust`` ``package.detect``, ``package.identity``, and sparse."""

from __future__ import annotations

from pathlib import Path

import pytest

from livery.extensions.rust import _answers, _manifest
from livery.workshop import ManifestIdentity, Package


def test_rust_package_detect_and_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text('[workspace]\nextensions = ["rust"]\n')
    detect = _answers.package_detect(root)

    empty = root / "packages" / "empty"
    empty.mkdir(parents=True)
    assert detect(empty) is False

    virt = root / "packages" / "virt"
    virt.mkdir(parents=True)
    (virt / "Cargo.toml").write_text('[workspace]\nmembers = ["a"]\n')
    assert detect(virt) is False

    broken = root / "packages" / "broken"
    broken.mkdir(parents=True)
    (broken / "Cargo.toml").write_text("not = [valid")
    assert detect(broken) is False

    # crates/*-only directory on disk (with non-dir file & empty child first).
    sub_only = root / "packages" / "sub-only"
    (sub_only / "crates" / "empty-child").mkdir(parents=True)
    (sub_only / "crates" / "README.md").write_text("hi\n", encoding="utf-8")
    assert detect(sub_only) is False
    (sub_only / "crates" / "inner").mkdir(parents=True)
    (sub_only / "crates" / "inner" / "Cargo.toml").write_text(
        '[package]\nname = "inner"\nversion = "0.1.0"\n'
    )
    assert detect(sub_only) is True

    # Outside workspace root returns False cleanly.
    outside = tmp_path / "outside"
    outside.mkdir()
    assert detect(outside) is False

    # Sparse crates/* fallback for both package_detect and primary_cargo_dir.
    ghost = root / "packages" / "ghost"
    monkeypatch.setattr(_answers, "__name__", _answers.__name__)
    monkeypatch.setattr("livery.workshop.is_sparse_checkout", lambda _r: True)
    monkeypatch.setattr(
        "livery.extensions.rust._manifest.is_sparse_checkout", lambda _r: True
    )
    monkeypatch.setattr(
        "livery.workshop.sparse_head_blobs",
        lambda _r, **_k: {
            "packages/ghost/crates/c1/Cargo.toml": (
                b'[package]\nname = "c1"\nversion = "0.1.0"\n'
            )
        },
    )
    monkeypatch.setattr(
        "livery.extensions.rust._manifest.sparse_head_blobs",
        lambda _r, **_k: {
            "packages/ghost/crates/c1/Cargo.toml": (
                b'[package]\nname = "c1"\nversion = "0.1.0"\n'
            )
        },
    )
    assert detect(outside) is False
    assert detect(ghost) is True
    ghost_pkg = Package(directory=ghost, path="packages/ghost", name="", depends=())
    assert _manifest.primary_cargo_dir(ghost_pkg) == ghost / "crates" / "c1"

    # package_identity variants.
    detached = Package(
        directory=tmp_path / "detached", path="packages/detached", name="", depends=()
    )
    assert _answers.package_identity(detached) is None

    empty_pkg = Package(directory=empty, path="packages/empty", name="", depends=())
    monkeypatch.setattr("livery.workshop.is_sparse_checkout", lambda _r: False)
    monkeypatch.setattr(
        "livery.extensions.rust._manifest.is_sparse_checkout", lambda _r: False
    )
    assert _answers.package_identity(empty_pkg) is None

    virt_pkg = Package(directory=virt, path="packages/virt", name="", depends=())
    assert _answers.package_identity(virt_pkg) is None

    unnamed = root / "packages" / "unnamed"
    unnamed.mkdir(parents=True)
    (unnamed / "Cargo.toml").write_text('[package]\nname = "  "\n')
    assert (
        _answers.package_identity(
            Package(directory=unnamed, path="packages/unnamed", name="", depends=())
        )
        is None
    )

    (root / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["packages/wsdesc"]\n'
        '[workspace.package]\ndescription = "WS desc"\n'
    )
    wsdesc = root / "packages" / "wsdesc"
    wsdesc.mkdir(parents=True)
    (wsdesc / "Cargo.toml").write_text(
        '[package]\nname = "wsdesc"\nversion = "0.1.0"\n'
        "description = { workspace = true }\npublish = false\n"
    )
    assert _answers.package_identity(
        Package(directory=wsdesc, path="packages/wsdesc", name="", depends=())
    ) == ManifestIdentity(name="wsdesc", description="WS desc", publish=False)

    plain = root / "packages" / "plain"
    plain.mkdir(parents=True)
    (plain / "Cargo.toml").write_text(
        '[package]\nname = "plain"\nversion = "0.1.0"\n'
        'description = "Direct"\npublish = []\n'
    )
    assert _answers.package_identity(
        Package(directory=plain, path="packages/plain", name="", depends=())
    ) == ManifestIdentity(name="plain", description="Direct", publish=False)

    # description = { workspace = true } without root [workspace.package].description
    # and non-string description fall back cleanly to "".
    (root / "Cargo.toml").write_text('[workspace]\nmembers = ["packages/wsdesc"]\n')
    assert _answers.package_identity(
        Package(directory=wsdesc, path="packages/wsdesc", name="", depends=())
    ) == ManifestIdentity(name="wsdesc", description="", publish=False)

    nondesc = root / "packages" / "nondesc"
    nondesc.mkdir(parents=True)
    (nondesc / "Cargo.toml").write_text(
        '[package]\nname = "nondesc"\nversion = "0.1.0"\n'
        "description = { workspace = false }\n"
    )
    assert _answers.package_identity(
        Package(directory=nondesc, path="packages/nondesc", name="", depends=())
    ) == ManifestIdentity(name="nondesc", description="", publish=True)
