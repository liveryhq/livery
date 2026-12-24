"""Package-level answers for Rust release distributions and Cargo registry probing."""

from __future__ import annotations

from typing import TYPE_CHECKING

from livery.extensions.rust import _manifest
from livery.extensions.rust._cargo_registry import CargoSparseRegistry

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from livery.forge import Registry
    from livery.workshop import Package, PieceDigester

#: The ecosystem a Rust crate is released to, matching ``[registries.cargo]``.
ECOSYSTEM = "cargo"


def is_cargo_publishable(package: Package) -> bool:
    """Return whether *package* should be packaged and published to Cargo indexes.

    Returns False when ``[release] publish = false`` is set in
    ``workshop.toml`` or when ``[package] publish`` is ``false`` or ``[]``
    in ``Cargo.toml``.
    """
    if not package.publish:
        return False
    crate_dir = _manifest.primary_cargo_dir(package)
    if crate_dir is None:
        return False
    data = _manifest._read_cargo_toml(package.root, crate_dir)
    pkg_tbl = data.get("package")
    if not isinstance(pkg_tbl, dict):
        return False
    raw_publish = pkg_tbl.get("publish", True)
    if raw_publish is False:
        return False
    return not (isinstance(raw_publish, list) and not raw_publish)


def distributions(package: Package) -> tuple[tuple[str, str], ...]:
    """Return ``(("cargo", <crate-name>),)`` or ``()`` when ``publish = false``."""
    if not is_cargo_publishable(package):
        return ()
    return ((ECOSYSTEM, _manifest.crate_name_of(package)),)


def registry(package: Package) -> Registry | None:
    """Probe covering every writable Cargo target *package* releases to."""
    if not is_cargo_publishable(package):
        return None
    from livery.workshop import (
        CompositeRegistry,
        ReleaseRegistry,
        resolve_registries,
    )

    crate_name = _manifest.crate_name_of(package)
    aliases = {package.name: crate_name} if package.name != crate_name else None
    targets = resolve_registries(package.root, ECOSYSTEM)
    writable = tuple(target for target in targets if not target.read_only)
    chosen = writable or (targets[0],)
    probes: list[Registry] = [
        ReleaseRegistry(package.root, target=target)
        if target.releases
        else CargoSparseRegistry(target.url, token=target.token, aliases=aliases)
        for target in chosen
    ]
    return probes[0] if len(probes) == 1 else CompositeRegistry(probes)


def piece_digesters(root: Path) -> Mapping[str, PieceDigester]:
    """Answer ``graph.piece-digesters`` for Cargo manifests, locks, and ``.rs``."""
    from livery.extensions.rust import _lock, _splitter

    del root
    return {
        "Cargo.toml": _lock.digest_cargo_toml_piece,
        "Cargo.lock": _lock.digest_cargo_lock_piece,
        ".rs": _splitter.digest_rust_source_piece,
    }
