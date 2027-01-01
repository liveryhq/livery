"""Unit tests for Rust's ``[ci.cache]`` declaration and cache hooks."""

from __future__ import annotations

from typing import TYPE_CHECKING

from extensions_rust_host import (
    _bind_rust_sdk_host as _bind_rust_sdk_host,
)
from livery.extensions.rust._cache import prepare_cargo_cache, prune_cargo_cache
from livery.workshop._extensions import installed_declaration

if TYPE_CHECKING:
    from pathlib import Path


def test_rust_declares_shared_cargo_cache_with_hooks() -> None:
    decl = installed_declaration("rust")
    assert decl is not None
    meta = decl.ci_cache
    assert meta is not None
    assert meta.key_prefix == "cargo"
    assert meta.env == "CARGO_HOME"
    assert meta.sharing == "shared"
    assert meta.path == "{place}/cargo"
    assert meta.hash_files == ("Cargo.lock",)
    assert meta.save_paths == ("registry/index", "registry/cache", "git/db")
    assert meta.prepare is not None
    assert meta.prune is not None


def test_prepare_cargo_cache_strips_volatile_entries_and_keeps_archives(
    tmp_path: Path,
) -> None:
    assert prepare_cargo_cache(tmp_path / "missing") == ""

    cargo_home = tmp_path / "cargo"
    for rel in (
        "registry/index/index.crates.io",
        "registry/cache/index.crates.io",
        "git/db/repo-abc",
        "registry/src/index.crates.io",
        "git/checkouts/repo-abc/rev",
        "bin",
    ):
        (cargo_home / rel).mkdir(parents=True)
    for keep in (
        "registry/index/index.crates.io/config.json",
        "registry/cache/index.crates.io/serde-1.0.crate",
        "git/db/repo-abc/HEAD",
    ):
        (cargo_home / keep).write_text("keep", encoding="utf-8")
    for drop in (
        "credentials",
        "credentials.toml",
        ".package-cache",
        ".package-cache-mutate",
        "registry/src/index.crates.io/lib.rs",
        "git/checkouts/repo-abc/rev/Cargo.toml",
        "bin/cargo-tool",
    ):
        (cargo_home / drop).write_text("drop", encoding="utf-8")

    note = prepare_cargo_cache(cargo_home)
    assert note == "cargo cache: stripped 4 file(s) and 3 dir(s)"

    for drop in (
        "credentials",
        "credentials.toml",
        ".package-cache",
        ".package-cache-mutate",
        "registry/src",
        "git/checkouts",
        "bin",
    ):
        assert not (cargo_home / drop).exists()
    for keep in (
        "registry/index/index.crates.io/config.json",
        "registry/cache/index.crates.io/serde-1.0.crate",
        "git/db/repo-abc/HEAD",
    ):
        assert (cargo_home / keep).read_text(encoding="utf-8") == "keep"

    assert prepare_cargo_cache(cargo_home) == (
        "cargo cache: stripped 0 file(s) and 0 dir(s)"
    )


def test_prune_cargo_cache_removes_unpacked_trees_only(tmp_path: Path) -> None:
    prune_cargo_cache(tmp_path / "missing")

    cargo_home = tmp_path / "cargo"
    (cargo_home / "registry" / "src").mkdir(parents=True)
    (cargo_home / "registry" / "cache").mkdir(parents=True)
    (cargo_home / "git" / "checkouts").mkdir(parents=True)
    (cargo_home / "git" / "db").mkdir(parents=True)
    (cargo_home / "bin").mkdir(parents=True)
    (cargo_home / "credentials.toml").write_text("token = 'x'\n", encoding="utf-8")

    prune_cargo_cache(cargo_home)

    assert not (cargo_home / "registry" / "src").exists()
    assert not (cargo_home / "git" / "checkouts").exists()
    assert (cargo_home / "registry" / "cache").is_dir()
    assert (cargo_home / "git" / "db").is_dir()
    assert (cargo_home / "bin").is_dir()
    assert (cargo_home / "credentials.toml").is_file()
    prune_cargo_cache(cargo_home)
