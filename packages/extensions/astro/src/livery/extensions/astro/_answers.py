"""Query answers for the Astro workshop extension."""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from livery.workshop_sdk import (
    PackageInfo,
    answer,
    normalize_relpath,
    read_text,
)

#: Astro configuration filenames recognized by ``package_detect``.
_ASTRO_CONFIGS: tuple[str, ...] = (
    "astro.config.mjs",
    "astro.config.js",
    "astro.config.ts",
    "astro.config.mts",
)

#: Executables an Astro package exposes to ``fm run``.
EXECUTABLES: tuple[str, ...] = ("dev", "preview")


def executables(_pkg_info: object = None) -> tuple[str, ...]:
    """Return the Astro executables ``fm run`` starts for an Astro package."""
    return EXECUTABLES


def _read_package_json_rel(pkg_rel: str) -> dict[str, Any]:
    """Read ``<pkg_rel>/package.json`` through the bound SDK VFS."""
    rel = "package.json" if pkg_rel in ("", ".") else f"{pkg_rel}/package.json"
    text = read_text(rel)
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


def manifest_edges(pkg_info: PackageInfo) -> list[dict[str, str]]:
    """Extract workspace sibling edges from *pkg_info*'s ``package.json``."""
    data = _read_package_json_rel(pkg_info.path)
    if not data:
        return []
    raw_siblings = answer("workshop.raw-packages")
    siblings = raw_siblings if isinstance(raw_siblings, list) else []

    by_name: dict[str, str] = {}
    by_rel: dict[str, str] = {}
    for sib in siblings:
        if not isinstance(sib, Mapping):
            continue
        sib_path = normalize_relpath(str(sib.get("path") or "."))
        if sib_path == pkg_info.path:
            continue
        by_rel[sib_path] = sib_path
        sib_name = str(sib.get("name") or "").strip()
        if sib_name:
            by_name[sib_name] = sib_path
        sib_data = _read_package_json_rel(sib_path)
        pkg_name = sib_data.get("name")
        if isinstance(pkg_name, str) and pkg_name.strip():
            by_name[pkg_name.strip()] = sib_path

    section_kinds = (
        ("dependencies", "runtime"),
        ("peerDependencies", "runtime"),
        ("devDependencies", "test"),
    )
    edges: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for section, kind in section_kinds:
        deps = data.get(section)
        if not isinstance(deps, dict):
            continue
        for dep_name, raw_spec in deps.items():
            if not isinstance(raw_spec, str):
                continue
            matched_path: str | None = None
            spec = raw_spec.strip()
            if spec.startswith("file:"):
                rel_target = spec.removeprefix("file:").strip().replace("\\", "/")
                joined = posixpath.normpath(
                    posixpath.join(pkg_info.path, rel_target)
                    if pkg_info.path != "."
                    else rel_target
                )
                matched_path = by_rel.get(joined)
            if matched_path is None:
                matched_path = by_name.get(str(dep_name).strip())
            if matched_path is None:
                continue
            floor = _js_floor(spec)
            key = (matched_path, kind, floor)
            if key not in seen:
                seen.add(key)
                edges.append({"target": matched_path, "kind": kind, "floor": floor})
    return edges


def _canonical_json_digest(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode(
            "utf-8"
        )
    ).hexdigest()


def digest_package_json_piece(root: Path, path: str, piece: str, content: bytes) -> str:
    """Digest one named *piece* of ``package.json``."""
    del root, path
    try:
        data = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return hashlib.sha256(content).hexdigest()
    if not isinstance(data, Mapping):
        return hashlib.sha256(content).hexdigest()
    if piece != "dependency-names":
        if piece not in data:
            return hashlib.sha256(f"ABSENT:{piece}".encode()).hexdigest()
        return _canonical_json_digest({"piece": piece, "value": data[piece]})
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


def package_detect(root: Path) -> Callable[[Path], bool]:
    """Answer ``package.detect`` for Astro sites on disk."""
    del root

    def _pred(directory: Path) -> bool:
        pkg_json = directory / "package.json"
        if not pkg_json.is_file():
            return False
        try:
            data = json.loads(pkg_json.read_text("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return False
        if not isinstance(data, Mapping):
            return False
        has_dep = any(
            isinstance(data.get(k), Mapping) and "astro" in data[k]
            for k in ("dependencies", "devDependencies", "peerDependencies")
        )
        return has_dep or any((directory / cfg).is_file() for cfg in _ASTRO_CONFIGS)

    return _pred


def package_identity(pkg_info: PackageInfo) -> dict[str, Any] | None:
    """Read package identity data from *pkg_info*'s ``package.json``."""
    data = _read_package_json_rel(pkg_info.path)
    raw_name = data.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return None
    raw_desc = data.get("description")
    description = raw_desc.strip() if isinstance(raw_desc, str) else ""
    publish = data.get("private") is not True
    return {
        "name": raw_name.strip(),
        "description": description,
        "publish": publish,
    }


def piece_digesters(
    root: Path,
) -> Mapping[str, Callable[[Path, str, str, bytes], str]]:
    """Answer ``graph.piece-digesters`` for ``package.json`` and its lockfile."""
    del root
    return {
        "package.json": digest_package_json_piece,
        "package-lock.json": digest_package_lock_piece,
    }
