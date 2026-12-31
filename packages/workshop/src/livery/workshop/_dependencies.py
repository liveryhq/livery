"""Workspace-wide dependency supply-chain policy (``[dependencies]``).

Reads ``[dependencies] exclude-newer`` and ``[dependencies] exclude-newer-allow``
from ``workshop.toml`` (including values inherited from ``workshop-config``) and
cascades them deterministically to ``toolroom``, ``uv`` (via the root project
manifest), and ecosystem extensions such as ``astro``/``npm``.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from livery.footman import fail
from livery.workshop._contract import load_contract
from livery.workshop._toml import TOMLDecodeError, read_toml_section

#: Core livery ecosystem distributions that may be transitive dependencies of
#: ``livery-workshop`` even when not listed directly in ``[workspace] extensions``.
CORE_ECOSYSTEM_DISTS: tuple[str, ...] = (
    "livery-cbor",
    "livery-ci",
    "livery-footman",
    "livery-forge",
    "livery-git",
    "livery-lodge",
    "livery-os",
    "livery-strongroom",
    "livery-toolroom",
    "livery-toolroom-registry",
    "livery-tools",
    "livery-workshop",
    "livery-workshop-sdk",
)

_GLOB_CHARS = frozenset("*?[")


def _normalize_dist(name: str) -> str:
    """Normalize a Python distribution name per PEP 503."""
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def _requirement_dist(spec: str) -> str:
    """Extract the normalized distribution name from a PEP 508 requirement."""
    bare = re.split(r"[\[<>=!~; @]", spec.strip(), maxsplit=1)[0]
    return _normalize_dist(bare) if bare else ""


def _dependencies_table(root: Path) -> dict[str, Any]:
    path = root / "workshop.toml"
    if not path.is_file():
        return {}
    raw = load_contract(path).get("dependencies")
    return dict(raw) if isinstance(raw, dict) else {}


def dependencies_cooldown(root: Path) -> str:
    """Return validated ``[dependencies] exclude-newer``, or ``""`` when unset.

    Raises:
        Failed: when the configured value is not a valid duration
            (``<N>h``/``<N>d``/``<N>w``), ISO date, or RFC 3339 timestamp.
    """
    from livery.toolroom import TableError, parse_exclude_newer

    raw = str(_dependencies_table(root).get("exclude-newer", "") or "").strip()
    if not raw:
        return ""
    try:
        parse_exclude_newer(raw, where="workshop.toml: [dependencies] exclude-newer")
    except TableError as error:
        fail(str(error))
    return raw


def dependencies_exclude_newer_allow(root: Path) -> tuple[str, ...]:
    """Return deduplicated ``[dependencies] exclude-newer-allow`` patterns."""
    raw = _dependencies_table(root).get("exclude-newer-allow")
    if not isinstance(raw, list):
        return ()
    seen: list[str] = []
    for item in raw:
        entry = str(item).strip()
        if entry and entry not in seen:
            seen.append(entry)
    return tuple(seen)


def _member_declared_dists(root: Path) -> set[str]:
    """Distribution names declared by workspace members via ``REQUIREMENTS``."""
    from livery.workshop._packages import (
        discover_packages,
        is_sparse_checkout,
        package_roots,
    )
    from livery.workshop._queries import REQUIREMENTS, QueryError, answer

    found: set[str] = set()
    if not (
        any((root / pkg_root).is_dir() for pkg_root in package_roots(root))
        or is_sparse_checkout(root)
    ):
        return found
    try:
        packages = discover_packages(root)
    except (OSError, ValueError):
        return found
    for package in packages:
        try:
            requirements = answer(package, REQUIREMENTS)
        except QueryError:
            continue
        for dist_name in requirements:
            if norm := _normalize_dist(dist_name):
                found.add(norm)
    return found


def _locked_package_dists(root: Path) -> set[str]:
    """Normalized distribution names currently recorded in ``uv.lock``."""
    lock_path = root / "uv.lock"
    if not lock_path.is_file():
        return set()
    try:
        raw_packages = read_toml_section(lock_path, "package")
    except (OSError, TOMLDecodeError, UnicodeDecodeError):
        return set()
    found: set[str] = set()
    if isinstance(raw_packages, list):
        for entry in raw_packages:
            if (
                isinstance(entry, dict)
                and (name := entry.get("name"))
                and (norm := _normalize_dist(str(name)))
            ):
                found.add(norm)
    return found


def uv_exclude_newer_packages(
    root: Path,
    *,
    extension_requirements: Sequence[str] = (),
    extra_requirements: Sequence[str] = (),
) -> tuple[str, ...]:
    """Expand ``[dependencies] exclude-newer-allow`` into sorted ``uv`` package names.

    Expands globs against core ecosystem dists, extension/extra requirements,
    member manifests, and (when present) ``uv.lock`` package entries so newly
    resolved transitive distributions matching a glob (such as ``livery-*``)
    are persisted into ``[tool.uv.exclude-newer-package]``.
    """
    patterns = dependencies_exclude_newer_allow(root)
    if not patterns:
        return ()
    candidates: set[str] = set(CORE_ECOSYSTEM_DISTS)
    for spec in (*extension_requirements, *extra_requirements):
        if name := _requirement_dist(spec):
            candidates.add(name)
    candidates.update(_member_declared_dists(root))
    candidates.update(_locked_package_dists(root))

    matched: set[str] = set()
    for pattern in patterns:
        norm = _normalize_dist(pattern)
        if any(ch in norm for ch in _GLOB_CHARS):
            for candidate in candidates:
                if fnmatch.fnmatchcase(candidate, norm):
                    matched.add(candidate)
        elif norm:
            matched.add(norm)
    return tuple(sorted(matched))


_UV_PLAN_PKG_RE = re.compile(
    r"(?m)^\s*(?:Added|Update|Updating|Removed)\s+([A-Za-z0-9][A-Za-z0-9._-]*)"
)
_UV_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def probe_upgrade_exclude_newer_args(
    root: Path,
    *,
    packages: Sequence[str] = (),
) -> tuple[str, ...]:
    """Return ``--exclude-newer-package <pkg>=false`` flags for an upgrade.

    When ``[dependencies] exclude-newer`` is set and ``exclude-newer-allow``
    contains globs (such as ``livery-*``), probes ``uv lock --dry-run`` with
    the cooldown lifted so brand-new matching distributions are discovered
    before the real lock/sync runs.
    """
    if not dependencies_cooldown(root):
        return ()
    patterns = dependencies_exclude_newer_allow(root)
    if not patterns:
        return ()
    norm_patterns = tuple(_normalize_dist(p) for p in patterns if _normalize_dist(p))
    glob_patterns = tuple(
        p for p in norm_patterns if any(ch in p for ch in _GLOB_CHARS)
    )
    from livery.workshop._shipped_files import PROJECT_FILE

    matched = set(uv_exclude_newer_packages(root))
    if glob_patterns and (root / PROJECT_FILE).is_file():
        import livery.tools as tools

        scope_args = (
            tuple(arg for name in packages for arg in ("--upgrade-package", name))
            if packages
            else ("--upgrade",)
        )
        result = tools.uv.opts(cwd=root, nofail=True, recorded=False)(
            "lock",
            "--dry-run",
            *scope_args,
            "--exclude-newer",
            "2099-01-01T00:00:00Z",
        )
        output = f"{result.stdout}\n{result.stderr}"
        candidates: set[str] = {
            _normalize_dist(m.group(1)) for m in _UV_PLAN_PKG_RE.finditer(output)
        }
        for line in output.splitlines():
            lower = line.lower()
            if "exclude-newer" in lower or "no solution" in lower:
                for token in _UV_TOKEN_RE.findall(line):
                    candidates.add(_normalize_dist(token))
        for candidate in candidates:
            if candidate and any(
                fnmatch.fnmatchcase(candidate, pat) for pat in glob_patterns
            ):
                matched.add(candidate)
    return tuple(
        arg
        for pkg in sorted(matched)
        for arg in ("--exclude-newer-package", f"{pkg}=false")
    )


def dependency_injections(
    root: Path,
    *,
    extension_requirements: Sequence[str] = (),
    extra_requirements: Sequence[str] = (),
) -> dict[str, Any]:
    """Render inputs for the root project manifest's ``[tool.uv]`` cooldown keys."""
    cooldown = dependencies_cooldown(root)
    if not cooldown:
        return {
            "python_exclude_newer": "",
            "python_exclude_newer_allow": (),
        }
    allowed = uv_exclude_newer_packages(
        root,
        extension_requirements=extension_requirements,
        extra_requirements=extra_requirements,
    )
    return {
        "python_exclude_newer": cooldown,
        "python_exclude_newer_allow": allowed,
    }
