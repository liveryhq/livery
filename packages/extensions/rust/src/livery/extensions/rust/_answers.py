"""Package-level answers for Rust release distributions and Cargo registry probing."""

from __future__ import annotations

from typing import TYPE_CHECKING

from livery.extensions.rust import _manifest
from livery.extensions.rust._cargo_registry import CargoSparseRegistry

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from livery.forge import Registry
    from livery.workshop_sdk import ManifestIdentity, Package, PieceDigester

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
    from livery.workshop_sdk import (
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


def _has_cargo_package_table(raw: bytes) -> bool:
    """Whether TOML *raw* declares a ``[package]`` table (not virtual workspace)."""
    from livery.workshop_sdk import TOMLDecodeError, parse_toml_text

    try:
        data = parse_toml_text(raw.decode("utf-8", errors="replace"))
    except TOMLDecodeError:
        return False
    return isinstance(data.get("package"), dict)


def _file_has_cargo_package_table(manifest: Path) -> bool:
    from livery.workshop_sdk import TOMLDecodeError, read_toml_file

    try:
        return isinstance(read_toml_file(manifest, "package"), dict)
    except (OSError, TOMLDecodeError, UnicodeDecodeError):
        return False


def _is_rust_package_dir(root: Path, directory: Path) -> bool:
    """Whether *directory* holds a non-virtual ``Cargo.toml`` or ``crates/*`` crate."""
    from livery.workshop_sdk import (
        is_sparse_checkout,
        package_file_bytes,
        sparse_head_blobs,
    )

    direct = directory / "Cargo.toml"
    if direct.is_file():
        return _file_has_cargo_package_table(direct)
    raw = package_file_bytes(root, directory, "Cargo.toml")
    if raw is not None:
        return _has_cargo_package_table(raw)
    crates_dir = directory / "crates"
    if crates_dir.is_dir():
        for child in sorted(crates_dir.iterdir(), key=lambda p: p.as_posix()):
            if child.is_dir():
                sub_manifest = child / "Cargo.toml"
                if sub_manifest.is_file():
                    if _file_has_cargo_package_table(sub_manifest):
                        return True
                    continue
                sub_raw = package_file_bytes(root, child, "Cargo.toml")
                if sub_raw is not None and _has_cargo_package_table(sub_raw):
                    return True
    if (root / "workshop.toml").is_file() and is_sparse_checkout(root):
        try:
            rel = directory.relative_to(root).as_posix()
        except ValueError:
            return False
        blobs = sparse_head_blobs(
            root, roots=(f"{rel}/crates",), filenames=("Cargo.toml",)
        )
        return any(_has_cargo_package_table(blob) for blob in blobs.values())
    return False


def package_detect(root: Path) -> Callable[[Path], bool]:
    """Answer ``package.detect`` for non-virtual Rust crate directories."""
    return lambda directory: _is_rust_package_dir(root, directory)


def package_identity(package: Package) -> ManifestIdentity | None:
    """Read ``ManifestIdentity`` from *package*'s primary ``Cargo.toml``."""
    from livery.workshop_sdk import ManifestIdentity

    try:
        ws_root = package.root
    except ValueError:
        return None
    crate_dir = _manifest.primary_cargo_dir(package)
    if crate_dir is None:
        return None
    manifest_file = crate_dir / "Cargo.toml"
    if manifest_file.is_file():
        from livery.workshop_sdk import TOMLDecodeError, read_toml_file

        try:
            pkg_tbl = read_toml_file(manifest_file, "package")
        except (OSError, TOMLDecodeError, UnicodeDecodeError):
            pkg_tbl = None
    else:
        pkg_tbl = _manifest._read_cargo_toml(ws_root, crate_dir).get("package")
    if not isinstance(pkg_tbl, dict):
        return None
    raw_name = pkg_tbl.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return None
    raw_desc = pkg_tbl.get("description", "")
    description = ""
    if isinstance(raw_desc, str):
        description = raw_desc.strip()
    elif isinstance(raw_desc, dict) and raw_desc.get("workspace") is True:
        root_cargo = _manifest._read_cargo_toml(ws_root, ws_root)
        ws_tbl = root_cargo.get("workspace")
        ws_pkg = ws_tbl.get("package") if isinstance(ws_tbl, dict) else None
        ws_desc = ws_pkg.get("description") if isinstance(ws_pkg, dict) else None
        if isinstance(ws_desc, str):
            description = ws_desc.strip()
    raw_publish = pkg_tbl.get("publish", True)
    publish = not (
        raw_publish is False or (isinstance(raw_publish, list) and not raw_publish)
    )
    return ManifestIdentity(
        name=raw_name.strip(),
        description=description,
        publish=publish,
    )


def piece_digesters(root: Path) -> Mapping[str, PieceDigester]:
    """Answer ``graph.piece-digesters`` for Cargo manifests, locks, and ``.rs``."""
    from livery.extensions.rust import _lock, _splitter

    del root
    return {
        "Cargo.toml": _lock.digest_cargo_toml_piece,
        "Cargo.lock": _lock.digest_cargo_lock_piece,
        ".rs": _splitter.digest_rust_source_piece,
    }
