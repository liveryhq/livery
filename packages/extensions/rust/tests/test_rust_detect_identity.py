"""Unit tests for ``rust`` ``package.detect``, ``package.identity``, and sparse."""

from __future__ import annotations

from pathlib import Path

import pytest

from extensions_rust_host import (
    _bind_rust_sdk_host as _bind_rust_sdk_host,
)
from livery.extensions.rust import _answers, _conan, _lock, _manifest
from livery.workshop._sdk_host import bind_workshop_host
from livery.workshop_sdk import (
    ManifestEdge,
    ManifestIdentity,
    Package,
)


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
    assert _answers._has_cargo_package_table(b"not = [valid") is False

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
    monkeypatch.setattr("livery.workshop._packages.is_sparse_checkout", lambda _r: True)
    monkeypatch.setattr(
        "livery.extensions.rust._manifest.is_sparse_checkout", lambda _r: True
    )
    monkeypatch.setattr(
        "livery.workshop._packages.sparse_head_blobs",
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
    monkeypatch.setattr(
        "livery.workshop._packages.is_sparse_checkout", lambda _r: False
    )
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


def test_rust_manifest_edges_lock_piece_and_conan_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(_conan._on_windows(), bool)

    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["rust", "conan"]\n', encoding="utf-8"
    )

    pkg_no_cf = root / "packages" / "no-cf"
    pkg_no_cf.mkdir(parents=True)
    (pkg_no_cf / "Cargo.toml").write_text(
        '[package]\nname = "nocf"\nversion = "0.1.0"\n', encoding="utf-8"
    )

    pkg_empty_cf = root / "packages" / "empty-cf"
    pkg_empty_cf.mkdir(parents=True)
    (pkg_empty_cf / "Cargo.toml").write_text(
        '[package]\nname = "emptycf"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (pkg_empty_cf / "conanfile.py").write_text(
        "class Pkg:\n    pass\n", encoding="utf-8"
    )

    assert _conan.conan_consumer_packages(root) == ()

    empty_dir = root / "other" / "empty"
    empty_dir.mkdir(parents=True)
    empty_pkg = Package(directory=empty_dir, path="other/empty", name="", depends=())
    monkeypatch.setattr(_manifest, "is_sparse_checkout", lambda _r: True)
    monkeypatch.setattr(_manifest, "sparse_head_blobs", lambda _r, **_k: {})
    assert _manifest._package_crate_dirs(root, empty_pkg) == []
    assert _manifest.manifest_edges(empty_pkg) == ()

    monkeypatch.setattr(_manifest, "is_sparse_checkout", lambda _r: False)
    (root / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["packages/a", "packages/b"]\n'
        "[workspace.dependencies]\ncrate_b = 123\n",
        encoding="utf-8",
    )
    dir_a = root / "packages" / "a"
    dir_a.mkdir(parents=True)
    (dir_a / "Cargo.toml").write_text(
        '[package]\nname = "crate_a"\nversion = "0.1.0"\n'
        "[dependencies]\n"
        "crate_b = { workspace = true }\n"
        'b_path = { package = "crate_b", path = "../b" }\n'
        "[target.'cfg(unix)'.dependencies]\n"
        'b_dup = { package = "crate_b", path = "../b" }\n',
        encoding="utf-8",
    )
    dir_b = root / "packages" / "b"
    dir_b.mkdir(parents=True)
    (dir_b / "Cargo.toml").write_text(
        '[package]\nname = "crate_b"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    pkg_a = Package(directory=dir_a, path="packages/a", name="crate_a", depends=())
    # The host bound so far discovered the workspace before these two existed.
    with bind_workshop_host(root, extension="rust"):
        edges = _manifest.manifest_edges(pkg_a)
    assert edges == (ManifestEdge(target="packages/b", kind="runtime", floor=""),)

    monkeypatch.setattr(_manifest, "extension_set", lambda _p: frozenset({"rust"}))
    assert (
        _manifest._write_cargo_dependency(
            pkg_a, empty_pkg, "0.1.0", section="dependencies"
        )
        is None
    )

    digest_with_target = _lock.digest_cargo_toml_piece(
        root,
        "packages/a/Cargo.toml",
        "dependency-names",
        (
            b'[package]\nname = "a"\n'
            b'[target]\nbad = "str"\n'
            b"[target.x86_64]\nrustflags = []\n"
        ),
    )
    digest_plain = _lock.digest_cargo_toml_piece(
        root,
        "packages/a/Cargo.toml",
        "dependency-names",
        b'[package]\nname = "a"\n',
    )
    assert digest_with_target == digest_plain
