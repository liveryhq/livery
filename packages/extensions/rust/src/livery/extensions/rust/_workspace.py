"""Rendered root ``Cargo.toml``, ``.cargo/config.toml``, and sparse projection."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

from livery.workshop import (
    discover_packages,
    extension_set,
    is_sparse_checkout,
    sparse_head_blobs,
)

if TYPE_CHECKING:
    from livery.workshop import Package

#: Extension name listed on Rust workspace members.
EXTENSION = "rust"

#: Region marker names preserved across `fm sync` and `fm rebase`.
TABLES_REGION = (
    "# -- workshop: region tables, yours to edit; the render keeps it --\n"
    "# -- workshop: end tables --\n"
)
CONFIG_REGION = (
    "# -- workshop: region config, yours to edit; the render keeps it --\n"
    "# -- workshop: end config --\n"
)


def package_cargo_manifests(root: Path, package: Package) -> tuple[str, ...]:
    """Return root-relative Cargo member directories owned by *package*."""
    if EXTENSION not in extension_set(package):
        return ()
    found: list[str] = []
    if (package.directory / "Cargo.toml").is_file():
        found.append(package.path)
    elif is_sparse_checkout(root):
        blobs = sparse_head_blobs(
            root, roots=(package.path,), filenames=("Cargo.toml",)
        )
        for blob_path in sorted(blobs):
            member_dir = blob_path.removesuffix("/Cargo.toml")
            if member_dir == package.path or member_dir.startswith(
                f"{package.path}/crates/"
            ):
                found.append(member_dir)
        return tuple(dict.fromkeys(found))
    crates_dir = package.directory / "crates"
    if crates_dir.is_dir():
        for child in sorted(crates_dir.iterdir(), key=lambda p: p.as_posix()):
            if child.is_dir() and (child / "Cargo.toml").is_file():
                found.append(child.relative_to(root).as_posix())
    return tuple(found)


def discover_cargo_members(root: Path) -> tuple[str, ...]:
    """Return sorted root-relative Cargo workspace member paths across *root*."""
    if not (root / "workshop.toml").is_file():
        return ()
    members: list[str] = []
    for package in discover_packages(root):
        members.extend(package_cargo_manifests(root, package))
    return tuple(dict.fromkeys(members))


def render_workspace_cargo_toml(root: Path) -> str:
    """Render root ``Cargo.toml`` across ``[workspace] package-roots``."""
    from livery.workshop import generated_header

    members = discover_cargo_members(root)
    header = generated_header("#")
    if not members:
        members_block = "members = []\n"
    else:
        items = "".join(f'    "{member}",\n' for member in members)
        members_block = f"members = [\n{items}]\n"
    return f'{header}[workspace]\nresolver = "2"\n{members_block}\n{TABLES_REGION}'


def render_cargo_config(root: Path) -> str:
    """Render ``.cargo/config.toml`` preserving its repository-owned region."""
    from livery.workshop import generated_header

    del root
    header = generated_header("#")
    return f"{header}\n{CONFIG_REGION}"


def project_sparse_cargo(root: Path, materialized: tuple[Package, ...]) -> None:
    """Project a cone-scoped Cargo workspace into ``.workshop/sparse/``."""
    sparse_dir = root / ".workshop" / "sparse"
    sparse_dir.mkdir(parents=True, exist_ok=True)
    rel_members: list[str] = []
    for pkg in materialized:
        for member_dir in package_cargo_manifests(root, pkg):
            if (root / member_dir / "Cargo.toml").is_file():
                rel = os.path.relpath(root / member_dir, sparse_dir).replace("\\", "/")
                rel_members.append(rel)
    if not rel_members:
        (sparse_dir / "Cargo.toml").unlink(missing_ok=True)
        (sparse_dir / "Cargo.lock").unlink(missing_ok=True)
        return
    items = "".join(f'    "{member}",\n' for member in rel_members)
    (sparse_dir / "Cargo.toml").write_text(
        f'[workspace]\nresolver = "2"\nmembers = [\n{items}]\n',
        encoding="utf-8",
    )
    root_lock = root / "Cargo.lock"
    if root_lock.is_file():
        (sparse_dir / "Cargo.lock").write_bytes(root_lock.read_bytes())
