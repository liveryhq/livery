"""Tests for Rust ``Cargo.toml`` and ``Cargo.lock`` piece digesters."""

from __future__ import annotations

from pathlib import Path

from livery.extensions.rust import _answers, _lock
from livery.workshop import digest_piece


def test_cargo_toml_and_lock_piece_digesters(tmp_path: Path) -> None:
    dig = _answers.piece_digesters(tmp_path)
    assert set(dig) == {"Cargo.toml", "Cargo.lock", ".rs"}

    cargo_v1 = (
        b'[package]\nname = "demo"\nversion = "0.1.0"\n'
        b'[lib]\nname = "demo_lib"\n'
        b'[dependencies]\nserde = "1.0"\n'
        b'[dev-dependencies]\ninsta = "1.0"\n'
        b'[build-dependencies]\ncc = "1.0"\n'
        b'[target."cfg(unix)".dependencies]\nlibc = "0.2"\n'
    )
    cargo_v2 = (
        cargo_v1.decode()
        .replace('version = "0.1.0"', 'version = "0.2.0"')
        .replace('serde = "1.0"', 'serde = "1.1"')
        .encode()
    )
    cargo_v3 = (
        cargo_v2.decode()
        .replace('insta = "1.0"', 'insta = "1.0"\nanyhow = "1.0"')
        .encode()
    )

    assert digest_piece(
        tmp_path,
        "packages/demo/Cargo.toml",
        "interface",
        content=cargo_v1,
        digesters=dig,
    ) == digest_piece(
        tmp_path,
        "packages/demo/Cargo.toml",
        "interface",
        content=cargo_v2,
        digesters=dig,
    )
    assert digest_piece(
        tmp_path,
        "packages/demo/Cargo.toml",
        "dependency-names",
        content=cargo_v1,
        digesters=dig,
    ) == digest_piece(
        tmp_path,
        "packages/demo/Cargo.toml",
        "dependency-names",
        content=cargo_v2,
        digesters=dig,
    )
    assert digest_piece(
        tmp_path,
        "packages/demo/Cargo.toml",
        "dependency-names",
        content=cargo_v2,
        digesters=dig,
    ) != digest_piece(
        tmp_path,
        "packages/demo/Cargo.toml",
        "dependency-names",
        content=cargo_v3,
        digesters=dig,
    )
    assert digest_piece(
        tmp_path,
        "packages/demo/Cargo.toml",
        "package.name",
        content=cargo_v1,
        digesters=dig,
    ) == digest_piece(
        tmp_path,
        "packages/demo/Cargo.toml",
        "package.name",
        content=cargo_v2,
        digesters=dig,
    )
    assert digest_piece(
        tmp_path,
        "packages/demo/Cargo.toml",
        "build-inputs",
        content=cargo_v1,
        digesters=dig,
    ) == digest_piece(
        tmp_path,
        "packages/demo/Cargo.toml",
        "build-inputs",
        content=cargo_v2,
        digesters=dig,
    )
    assert digest_piece(
        tmp_path,
        "packages/demo/Cargo.toml",
        "build-inputs",
        content=cargo_v2,
        digesters=dig,
    ) != digest_piece(
        tmp_path,
        "packages/demo/Cargo.toml",
        "build-inputs",
        content=cargo_v3,
        digesters=dig,
    )
    assert _lock.digest_cargo_toml_piece(
        tmp_path, "Cargo.toml", "dependency-names", b"[bad"
    ) == (digest_piece(tmp_path, "Cargo.toml", "", content=b"[bad", digesters=dig))

    lock_v1 = (
        b"version = 4\n"
        b'[[package]]\nname = "demo_crate"\nversion = "0.1.0"\n'
        b'dependencies = ["serde"]\n'
        b'[[package]]\nname = "other_crate"\nversion = "0.1.0"\n'
        b'dependencies = ["rand"]\n'
        b'[[package]]\nname = "serde"\nversion = "1.0.0"\n'
        b'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
        b'[[package]]\nname = "rand"\nversion = "0.8.0"\n'
        b'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
    )
    lock_v2 = (
        lock_v1.decode()
        .replace(
            'name = "demo_crate"\nversion = "0.1.0"',
            'name = "demo_crate"\nversion = "0.2.0"',
        )
        .replace('name = "rand"\nversion = "0.8.0"', 'name = "rand"\nversion = "0.9.0"')
        .encode()
    )
    lock_v3 = (
        lock_v2.decode()
        .replace(
            'name = "serde"\nversion = "1.0.0"', 'name = "serde"\nversion = "1.0.1"'
        )
        .encode()
    )

    assert digest_piece(
        tmp_path, "Cargo.lock", "demo_crate", content=lock_v1, digesters=dig
    ) == digest_piece(
        tmp_path, "Cargo.lock", "demo-crate", content=lock_v2, digesters=dig
    )
    assert digest_piece(
        tmp_path, "Cargo.lock", "demo_crate", content=lock_v2, digesters=dig
    ) != digest_piece(
        tmp_path, "Cargo.lock", "demo_crate", content=lock_v3, digesters=dig
    )
    assert digest_piece(
        tmp_path, "Cargo.lock", "absent_crate", content=lock_v1, digesters=dig
    ) != digest_piece(
        tmp_path, "Cargo.lock", "demo_crate", content=lock_v1, digesters=dig
    )
    assert digest_piece(
        tmp_path, "Cargo.lock", "demo_crate", content=b"\xff\xfe", digesters=dig
    ) == digest_piece(tmp_path, "Cargo.lock", "", content=b"\xff\xfe", digesters=dig)
    assert digest_piece(
        tmp_path, "Cargo.lock", "demo_crate", content=b"[bad", digesters=dig
    ) == digest_piece(tmp_path, "Cargo.lock", "", content=b"[bad", digesters=dig)
    # Path-form lookup when workspace package exists.
    pkg_dir = tmp_path / "packages" / "demo"
    pkg_dir.mkdir(parents=True)
    (tmp_path / "workshop.toml").write_text('[workspace]\nextensions = ["rust"]\n')
    (pkg_dir / "workshop.toml").write_text(
        'extensions = ["rust"]\nname = "demo_crate"\n'
    )
    (pkg_dir / "Cargo.toml").write_text(
        '[package]\nname = "demo_crate"\nversion = "0.1.0"\n'
    )
    assert digest_piece(
        tmp_path, "Cargo.lock", "packages/demo", content=lock_v1, digesters=dig
    ) == digest_piece(
        tmp_path, "Cargo.lock", "demo_crate", content=lock_v1, digesters=dig
    )
