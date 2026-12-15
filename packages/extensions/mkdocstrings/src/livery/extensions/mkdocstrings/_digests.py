"""Content-addressed source digests for mounted pages carrying API directives.

Answered to the docs extension's ``docs.page-digests`` query so
incremental site builds invalidate only the pages whose package's
Python sources (or transitive workspace dependencies' sources) moved,
rather than invalidating the whole site on any single source edit.
"""

from __future__ import annotations

import hashlib
import re
import tomllib
from collections.abc import Callable, Sequence
from pathlib import Path

from livery.extensions.mkdocstrings._pages import declared_paths
from livery.workshop import Package

_DIRECTIVE = re.compile(r"(?m)^\s*:::\s+(\S+)")
_NORMALISE_DIST = re.compile(r"[-_.]+")
_DEP_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*")


def _normalise_dist(name: str) -> str:
    """PEP 503 normalised distribution name."""
    return _NORMALISE_DIST.sub("-", name).lower()


def _source_closure(packages: Sequence[Package]) -> dict[str, tuple[Path, ...]]:
    """Map each member to its ``src/`` and transitive workspace deps' ``src/``."""
    by_dist: dict[str, Package] = {}
    deps_by_member: dict[str, list[str]] = {}
    for package in packages:
        pyproject = package.directory / "pyproject.toml"
        if not pyproject.is_file():
            continue
        project = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("project")
        if not isinstance(project, dict):
            continue
        name = project.get("name")
        if isinstance(name, str):
            by_dist[_normalise_dist(name)] = package
        raw_deps = project.get("dependencies")
        if isinstance(raw_deps, list):
            deps_by_member[package.path] = [
                _normalise_dist(match.group(0))
                for item in raw_deps
                if isinstance(item, str)
                and (match := _DEP_NAME.match(item.strip())) is not None
            ]
    by_path = {package.path: package for package in packages}
    closure: dict[str, tuple[Path, ...]] = {}
    for package in packages:
        seen: set[str] = set()
        stack = [package.path]
        dirs: list[Path] = []
        while stack:
            member_path = stack.pop()
            if member_path in seen:
                continue
            seen.add(member_path)
            src = by_path[member_path].directory / "src"
            if src.is_dir():
                dirs.append(src)
            for dep in deps_by_member.get(member_path, ()):
                target = by_dist.get(dep)
                if target is not None and target.path not in seen:
                    stack.append(target.path)
        closure[package.path] = tuple(sorted(set(dirs)))
    return closure


def _tree_digest(directories: Sequence[Path]) -> str:
    """Deterministic SHA-256 of every ``.py`` and ``.pyi`` file under *directories*."""
    digest = hashlib.sha256()
    for base in sorted(directories):
        for path in sorted(
            (p for p in base.rglob("*") if p.is_file()),
            key=lambda p: p.as_posix(),
        ):
            if "__pycache__" in path.parts or path.suffix not in (".py", ".pyi"):
                continue
            digest.update(path.relative_to(base).as_posix().encode() + b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\n")
    return digest.hexdigest()


def _extra_paths(package: Package) -> tuple[Path, ...]:
    """Existing directories declared under ``[phases.docs.mkdocstrings] paths``."""
    paths = [package.directory / rel for rel in declared_paths(package)]
    return tuple(path for path in paths if path.is_dir())


def _resolve_stub_files(
    targets: Sequence[str], extra_paths: Sequence[Path]
) -> list[Path] | None:
    """Resolve every *targets* entry to a file under *extra_paths*, or None."""
    if not extra_paths:
        return None
    resolved: list[Path] = []
    for target in targets:
        parts = target.split(".")
        found: Path | None = None
        for end in range(len(parts), 0, -1):
            rel = Path(*parts[:end]).as_posix()
            for base in extra_paths:
                for suffix in (".pyi", ".py"):
                    candidate = base / f"{rel}{suffix}"
                    if candidate.is_file():
                        found = candidate
                        break
                if found is not None:
                    break
            if found is not None:
                break
        if found is None:
            return None
        resolved.append(found)
    return sorted(set(resolved))


def build_digester(
    root: Path, packages: Sequence[Package]
) -> Callable[[Package, str], str]:
    """Build a per-page source digester for *packages* under *root*."""
    closure = _source_closure(packages)
    cache: dict[str, tuple[str, str, tuple[Path, ...]]] = {}

    def _package_state(package: Package) -> tuple[str, str, tuple[Path, ...]]:
        cached = cache.get(package.path)
        if cached is not None:
            return cached
        base_dirs = closure.get(package.path, ())
        extras = _extra_paths(package)
        base_digest = _tree_digest(base_dirs)
        full_digest = _tree_digest((*base_dirs, *extras)) if extras else base_digest
        state = (base_digest, full_digest, extras)
        cache[package.path] = state
        return state

    def _page_digest(package: Package, text: str) -> str:
        targets = _DIRECTIVE.findall(text)
        if not targets:
            return ""
        base_digest, full_digest, extras = _package_state(package)
        stubs = _resolve_stub_files(targets, extras)
        if stubs is None:
            return full_digest
        digest = hashlib.sha256()
        digest.update(base_digest.encode() + b"\n")
        for path in stubs:
            digest.update(path.relative_to(root).as_posix().encode() + b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\n")
        return digest.hexdigest()

    return _page_digest


def digester(
    root: Path,
) -> Callable[[Path, Sequence[Package]], Callable[[Package, str], str]]:
    """Answer ``docs.page-digests`` with the per-page source digester factory."""
    del root
    return build_digester
