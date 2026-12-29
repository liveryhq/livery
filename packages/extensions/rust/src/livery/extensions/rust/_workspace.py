"""Rendered root ``Cargo.toml``, ``.cargo/config.toml``, and sparse projection."""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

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

#: Linux GNU target triples configured to use bundled ``rust-lld``.
_LINUX_GNU_TARGETS: tuple[str, str] = (
    "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu",
)


def _region_toml(path: Path, region_name: str) -> dict[str, Any]:
    """Parse TOML inside *region_name* of *path*, returning ``{}`` when absent/bad."""
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8")
    pattern = re.compile(
        rf"^\s*#\s*-- workshop: region {re.escape(region_name)}, .*--\s*\n"
        rf"(.*?)"
        rf"^\s*#\s*-- workshop: end {re.escape(region_name)} --\s*$",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(text)
    if match is None or not match.group(1).strip():
        return {}
    try:
        parsed = tomllib.loads(match.group(1))
    except tomllib.TOMLDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _has_path(mapping: Mapping[str, Any], *keys: str) -> bool:
    """Return ``True`` when nested dictionary *keys* exist in *mapping*."""
    current: Any = mapping
    for key in keys:
        if not isinstance(current, Mapping) or key not in current:
            return False
        current = current[key]
    return True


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


def _any_member_inherits_workspace_lints(root: Path, members: Sequence[str]) -> bool:
    """Return ``True`` when any member sets ``lints.workspace = true``."""
    from livery.extensions.rust._manifest import _read_cargo_toml

    for member in members:
        lints = _read_cargo_toml(root, root / member).get("lints")
        if isinstance(lints, Mapping) and lints.get("workspace") is True:
            return True
    return False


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
    user = _region_toml(root / "Cargo.toml", "tables")
    emit_lints = _any_member_inherits_workspace_lints(root, members)
    blocks: list[str] = []
    if emit_lints and not _has_path(user, "workspace", "lints", "rust"):
        blocks.append(
            "[workspace.lints.rust]\n"
            'unexpected_cfgs = { level = "warn", check-cfg = ["cfg(kani)"] }\n'
            'unreachable_pub = "warn"\n'
            'unsafe_code = "deny"\n'
            'unsafe_op_in_unsafe_fn = "deny"\n'
            'unused_qualifications = "warn"\n'
        )
    if emit_lints and not _has_path(user, "workspace", "lints", "clippy"):
        blocks.append(
            "[workspace.lints.clippy]\n"
            'dbg_macro = "warn"\n'
            'todo = "warn"\n'
            'undocumented_unsafe_blocks = "deny"\n'
        )
    if not _has_path(user, "profile", "dev"):
        blocks.append('[profile.dev]\ndebug = "line-tables-only"\n')
    if not _has_path(user, "profile", "dev", "package"):
        blocks.append('[profile.dev.package."*"]\ndebug = false\n')
    if not _has_path(user, "profile", "release"):
        blocks.append(
            '[profile.release]\ncodegen-units = 1\nlto = "thin"\nstrip = "symbols"\n'
        )
    defaults_text = "\n".join(blocks)
    defaults_section = f"\n{defaults_text}\n" if defaults_text else "\n"
    return (
        f'{header}[workspace]\nresolver = "2"\n'
        f'{members_block}exclude = [".workshop"]\n{defaults_section}{TABLES_REGION}'
    )


def _committed_cargo_registries(root: Path) -> tuple[tuple[str, str], ...]:
    """Return private ``(name, sparse_url)`` pairs from committed ``workshop.toml``.

    Follows the Cargo registry metadata rule: when ``[[registries.cargo]]``
    includes ``crates.io`` alongside secondary targets (dual publishing),
    no named ``[registries.*]`` entries are rendered so Cargo preserves
    default-registry sibling metadata (``"registry": null``). Only when
    committed entries target private registries exclusively are named
    ``[registries.*]`` sparse indexes rendered.
    """
    import tomllib
    from urllib.parse import urlsplit

    contract_path = root / "workshop.toml"
    if not contract_path.is_file():
        return ()
    try:
        data = tomllib.loads(contract_path.read_text("utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return ()
    registries = data.get("registries")
    if not isinstance(registries, dict):
        return ()
    forge_tbl = data.get("forge") if isinstance(data.get("forge"), dict) else {}
    forge_kind = str((forge_tbl or {}).get("kind", "")).strip()
    forge_owner = str((forge_tbl or {}).get("owner", "")).strip()
    forge_url = str((forge_tbl or {}).get("url", "")).strip().rstrip("/")
    gitea_cargo_url = (
        f"{forge_url}/api/packages/{forge_owner}/cargo/"
        if forge_kind == "gitea" and forge_owner and forge_url
        else ""
    )

    policy_source = str(registries.get("source", "") or "").strip()
    if policy_source == "forge":
        return (("forge", gitea_cargo_url),) if gitea_cargo_url else ()

    raw_entries = registries.get("cargo")
    if not isinstance(raw_entries, list) or not raw_entries:
        return ()

    private: list[tuple[str, str]] = []
    saw_crates_io = False
    http_idx = 0
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        store = str(entry.get("store", "") or "").strip()
        if store == "releases":
            continue
        if store == "forge":
            if gitea_cargo_url:
                private.append(("forge", gitea_cargo_url))
            continue
        raw_url = str(entry.get("url") or entry.get("publish") or "").strip()
        if not raw_url:
            continue
        host = (urlsplit(raw_url).hostname or "").lower()
        if host in ("crates.io", "index.crates.io"):
            saw_crates_io = True
            continue
        http_idx += 1
        name = "workshop" if http_idx == 1 else f"workshop-{http_idx}"
        private.append((name, f"{raw_url.rstrip('/')}/"))

    if saw_crates_io:
        return ()
    return tuple(private)


def render_cargo_config(root: Path) -> str:
    """Render ``.cargo/config.toml`` preserving its repository-owned region."""
    from livery.workshop import generated_header

    header = generated_header("#")
    user = _region_toml(root / ".cargo" / "config.toml", "config")
    blocks: list[str] = []
    for triple in _LINUX_GNU_TARGETS:
        if not _has_path(user, "target", triple):
            blocks.append(
                f'[target.{triple}]\nrustflags = ["-C", "linker-features=+lld"]\n\n'
            )
    entries = _committed_cargo_registries(root)
    blocks.extend(
        f'[registries.{name}]\nindex = "sparse+{url}"\n\n' for name, url in entries
    )
    return f"{header}{''.join(blocks)}{CONFIG_REGION}"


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
