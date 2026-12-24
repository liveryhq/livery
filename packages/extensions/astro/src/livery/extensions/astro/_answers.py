"""Query answers for the Astro workshop extension."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from livery.workshop import ManifestEdge, Package

#: Executables an Astro package exposes to ``fm run``.
EXECUTABLES: tuple[str, ...] = ("dev", "preview")


def executables(package: Package) -> tuple[str, ...]:
    """Return the Astro executables ``fm run`` starts for *package*."""
    _ = package
    return EXECUTABLES


def _read_package_json(root: Path, directory: Path) -> dict[str, Any]:
    """Read *directory*'s ``package.json`` from disk or sparse ``HEAD``."""
    from livery.workshop import is_sparse_checkout, sparse_file_bytes

    manifest = directory / "package.json"
    text: str | None = None
    if manifest.is_file():
        try:
            text = manifest.read_text("utf-8")
        except OSError:
            return {}
    elif (root / "workshop.toml").is_file() and is_sparse_checkout(root):
        rel = directory.relative_to(root).as_posix()
        raw = sparse_file_bytes(root, f"{rel}/package.json")
        if raw is not None:
            text = raw.decode("utf-8", errors="replace")
    if not text:
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _js_floor(spec: str) -> str:
    """Extract a clean SemVer floor from an npm version specifier."""
    cleaned = spec.strip()
    if cleaned.startswith(("workspace:", "file:", "link:")):
        return ""
    match = re.search(r"(\d+(?:\.\d+)*)", cleaned)
    return match.group(1) if match else ""


def manifest_edges(package: Package) -> tuple[ManifestEdge, ...]:
    """Extract workspace sibling edges from *package*'s ``package.json``."""
    from livery.workshop import ManifestEdge, raw_packages

    data = _read_package_json(package.root, package.directory)
    if not data:
        return ()
    try:
        siblings = raw_packages(package.root)
    except ValueError:
        return ()

    by_name: dict[str, Package] = {}
    by_dir: dict[Path, Package] = {}
    for sib in siblings:
        if sib.path == package.path:
            continue
        sib_dir = sib.directory.resolve()
        by_dir[sib_dir] = sib
        if sib.name:
            by_name[sib.name] = sib
        sib_data = _read_package_json(package.root, sib.directory)
        pkg_name = sib_data.get("name")
        if isinstance(pkg_name, str) and pkg_name.strip():
            by_name[pkg_name.strip()] = sib

    section_kinds = (
        ("dependencies", "runtime"),
        ("peerDependencies", "runtime"),
        ("devDependencies", "test"),
    )
    edges: list[ManifestEdge] = []
    seen: set[tuple[str, str, str]] = set()
    for section, kind in section_kinds:
        deps = data.get(section)
        if not isinstance(deps, dict):
            continue
        for dep_name, raw_spec in deps.items():
            if not isinstance(raw_spec, str):
                continue
            matched_sib: Package | None = None
            spec = raw_spec.strip()
            if spec.startswith("file:"):
                rel_target = spec.removeprefix("file:").strip()
                matched_sib = by_dir.get((package.directory / rel_target).resolve())
            if matched_sib is None:
                matched_sib = by_name.get(str(dep_name).strip())
            if matched_sib is None:
                continue
            floor = _js_floor(spec)
            key = (matched_sib.path, kind, floor)
            if key not in seen:
                seen.add(key)
                edges.append(
                    ManifestEdge(target=matched_sib.path, kind=kind, floor=floor)
                )
    return tuple(edges)
