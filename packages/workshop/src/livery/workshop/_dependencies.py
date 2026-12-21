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

#: Core livery ecosystem distributions that may be transitive dependencies of
#: ``livery-workshop`` even when not listed directly in ``[workspace] extensions``.
CORE_ECOSYSTEM_DISTS: tuple[str, ...] = (
    "livery-ci",
    "livery-footman",
    "livery-forge",
    "livery-git",
    "livery-lodge",
    "livery-strongroom",
    "livery-toolroom",
    "livery-toolroom-env",
    "livery-toolroom-registry",
    "livery-workshop",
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
    from livery.toolroom.env import TableError, parse_exclude_newer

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


def uv_exclude_newer_packages(
    root: Path,
    *,
    extension_requirements: Sequence[str] = (),
    extra_requirements: Sequence[str] = (),
) -> tuple[str, ...]:
    """Expand ``[dependencies] exclude-newer-allow`` into sorted ``uv`` package names.

    Deterministic from ``workshop.toml``, extension requirements, and member
    manifests (never reading ``uv.lock``) so ``fm drift.check`` stays stable.
    """
    patterns = dependencies_exclude_newer_allow(root)
    if not patterns:
        return ()
    candidates: set[str] = set(CORE_ECOSYSTEM_DISTS)
    for spec in (*extension_requirements, *extra_requirements):
        if name := _requirement_dist(spec):
            candidates.add(name)
    candidates.update(_member_declared_dists(root))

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
