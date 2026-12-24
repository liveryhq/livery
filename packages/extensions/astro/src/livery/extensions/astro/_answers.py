"""Query answers for the Astro workshop extension."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

    from livery.workshop import ManifestEdge, ManifestIdentity, Package, PieceDigester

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
    from livery.workshop import ManifestEdge, is_sparse_checkout, raw_packages

    data = _read_package_json(package.root, package.directory)
    if not data:
        return ()
    try:
        siblings = raw_packages(package.root)
    except ValueError:
        return ()

    sparse = (package.root / "workshop.toml").is_file() and is_sparse_checkout(
        package.root
    )
    by_name: dict[str, Package] = {}
    by_dir: dict[Path, Package] = {}
    for sib in siblings:
        if sib.path == package.path:
            continue
        sib_dir = sib.directory.resolve()
        by_dir[sib_dir] = sib
        if sib.name:
            by_name[sib.name] = sib
        if (sib.directory / "package.json").is_file() or sparse:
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


def _canonical_json_digest(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode(
            "utf-8"
        )
    ).hexdigest()


def digest_package_json_piece(root: Path, path: str, piece: str, content: bytes) -> str:
    """Digest one named *piece* of ``package.json``."""
    from livery.workshop import json_section_digest

    del root, path
    if piece != "dependency-names":
        return json_section_digest(content, piece)
    try:
        data = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return hashlib.sha256(content).hexdigest()
    if not isinstance(data, Mapping):
        return hashlib.sha256(content).hexdigest()
    sections: dict[str, list[str]] = {}
    for key in (
        "dependencies",
        "devDependencies",
        "peerDependencies",
        "optionalDependencies",
    ):
        tbl = data.get(key)
        if isinstance(tbl, Mapping):
            sections[key] = sorted(str(name) for name in tbl)
    return _canonical_json_digest(sections)


def digest_package_lock_piece(root: Path, path: str, piece: str, content: bytes) -> str:
    """Digest one package's resolved closure inside ``package-lock.json``."""
    from livery.workshop import normalize_relpath

    del root, path
    try:
        data = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return hashlib.sha256(content).hexdigest()
    if not isinstance(data, Mapping):
        return hashlib.sha256(content).hexdigest()

    packages = data.get("packages")
    if isinstance(packages, Mapping):
        norm_piece = normalize_relpath(piece)
        seeds: list[str] = []
        if norm_piece in packages:
            seeds.append(norm_piece)
        elif f"node_modules/{norm_piece}" in packages:
            seeds.append(f"node_modules/{norm_piece}")
        elif f"packages/{norm_piece}" in packages:
            seeds.append(f"packages/{norm_piece}")
        else:
            for key, entry in packages.items():
                if isinstance(entry, Mapping) and entry.get("name") == piece:
                    seeds.append(str(key))
        if not seeds:
            return hashlib.sha256(
                f"ABSENT:package-lock.json:{piece}".encode()
            ).hexdigest()
        visited: set[str] = set()
        stack = list(seeds)
        closure: dict[str, Any] = {}
        while stack:
            key = stack.pop()
            if key in visited or key not in packages:
                continue
            visited.add(key)
            raw_entry = packages[key]
            if not isinstance(raw_entry, Mapping):
                continue
            entry = dict(raw_entry)
            is_local = (
                key == ""
                or bool(entry.get("link"))
                or not key.startswith("node_modules/")
            )
            if is_local and "version" in entry:
                entry["version"] = ""
            closure[key] = entry
            if entry.get("link") and isinstance(entry.get("resolved"), str):
                stack.append(normalize_relpath(entry["resolved"]))
            for dep_key in (
                "dependencies",
                "optionalDependencies",
                "peerDependencies",
                "devDependencies",
            ):
                deps = raw_entry.get(dep_key)
                if isinstance(deps, Mapping):
                    for dep_name in deps:
                        nested = (
                            f"{key}/node_modules/{dep_name}"
                            if key
                            else f"node_modules/{dep_name}"
                        )
                        if nested in packages:
                            stack.append(nested)
                        elif f"node_modules/{dep_name}" in packages:
                            stack.append(f"node_modules/{dep_name}")
        return _canonical_json_digest(
            {"lockfileVersion": data.get("lockfileVersion"), "packages": closure}
        )

    deps_v1 = data.get("dependencies")
    if isinstance(deps_v1, Mapping) and piece in deps_v1:
        visited_v1: set[str] = set()
        stack_v1 = [piece]
        closure_v1: dict[str, Any] = {}
        while stack_v1:
            name = stack_v1.pop()
            if name in visited_v1 or name not in deps_v1:
                continue
            visited_v1.add(name)
            entry = deps_v1[name]
            closure_v1[name] = entry
            if isinstance(entry, Mapping):
                reqs = entry.get("requires")
                if isinstance(reqs, Mapping):
                    for req_name in reqs:
                        stack_v1.append(str(req_name))
        return _canonical_json_digest(
            {"lockfileVersion": data.get("lockfileVersion"), "dependencies": closure_v1}
        )
    return hashlib.sha256(f"ABSENT:package-lock.json:{piece}".encode()).hexdigest()


_ASTRO_CONFIGS: tuple[str, ...] = (
    "astro.config.mjs",
    "astro.config.ts",
    "astro.config.js",
    "astro.config.cjs",
    "astro.config.mts",
    "astro.config.cts",
)


def _is_astro_package(root: Path, directory: Path) -> bool:
    """Whether *directory* holds an Astro ``package.json`` or ``astro.config.*``."""
    from livery.workshop import package_file_bytes

    data = _read_package_json(root, directory)
    if not data:
        return False
    for section in ("dependencies", "devDependencies", "peerDependencies"):
        deps = data.get(section)
        if isinstance(deps, dict) and "astro" in deps:
            return True
    return any(
        package_file_bytes(root, directory, name) is not None for name in _ASTRO_CONFIGS
    )


def package_detect(root: Path) -> Callable[[Path], bool]:
    """Answer ``package.detect`` for Astro package directories."""
    return lambda directory: _is_astro_package(root, directory)


def package_identity(package: Package) -> ManifestIdentity | None:
    """Read ``ManifestIdentity`` from *package*'s ``package.json``."""
    from livery.workshop import ManifestIdentity

    manifest = package.directory / "package.json"
    if manifest.is_file():
        try:
            parsed = json.loads(manifest.read_text("utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        data = parsed if isinstance(parsed, dict) else {}
    else:
        try:
            ws_root = package.root
        except ValueError:
            return None
        data = _read_package_json(ws_root, package.directory)
    raw_name = data.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return None
    raw_desc = data.get("description")
    description = raw_desc.strip() if isinstance(raw_desc, str) else ""
    publish = data.get("private") is not True
    return ManifestIdentity(
        name=raw_name.strip(),
        description=description,
        publish=publish,
    )


def piece_digesters(root: Path) -> Mapping[str, PieceDigester]:
    """Answer ``graph.piece-digesters`` for ``package.json`` and its lockfile."""
    del root
    return {
        "package.json": digest_package_json_piece,
        "package-lock.json": digest_package_lock_piece,
    }
