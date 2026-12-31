"""Sub-file piece digesters for Python manifests, ``uv.lock``, and source files."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from livery.extensions.python._interface import digest_python_source_piece
from livery.workshop import (
    PieceDigester,
    TOMLDecodeError,
    normalize_relpath,
    parse_toml_text,
    toml_section_digest,
)


def _norm_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_name_and_marker(raw: str) -> tuple[str, str]:
    """Return ``(normalized_dist_name, env_marker)`` stripping version specifiers."""
    head, sep, marker = raw.partition(";")
    clean = head.strip()
    extras = ""
    if "[" in clean:
        base, _, rest = clean.partition("[")
        extra_part = rest.partition("]")[0]
        extras = ",".join(
            sorted(
                _norm_dist_name(e.strip()) for e in extra_part.split(",") if e.strip()
            )
        )
        clean = base.strip()
    for stop in (" ", "\t", "<", ">", "=", "!", "~", "@", ","):
        clean = clean.split(stop, 1)[0]
    norm_marker = marker.strip() if sep else ""
    key = f"{_norm_dist_name(clean)}[{extras}]" if extras else _norm_dist_name(clean)
    return key, norm_marker


def _canonical_digest(payload: Any) -> str:
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def digest_pyproject_piece(root: Path, path: str, piece: str, content: bytes) -> str:
    """Digest one named *piece* of ``pyproject.toml``.

    - ``"interface"``: project name and ``[tool.uv.build-backend]`` (ignoring
      ``version`` stamps and dependency floors).
    - ``"dependency-names"``: sorted normalized requirement names + markers
      across ``build-system.requires``, ``project.dependencies``,
      ``project.optional-dependencies``, and ``dependency-groups`` (ignoring
      version floors).
    - Any other dotted section: delegates to `toml_section_digest`.
    """
    del root, path
    if piece not in ("interface", "dependency-names"):
        return toml_section_digest(content, piece)
    try:
        data = parse_toml_text(content.decode("utf-8"))
    except (UnicodeDecodeError, TOMLDecodeError):
        return hashlib.sha256(content).hexdigest()
    project = data.get("project")
    proj_map = project if isinstance(project, Mapping) else {}
    if piece == "interface":
        tool = data.get("tool")
        uv = tool.get("uv") if isinstance(tool, Mapping) else None
        backend = uv.get("build-backend") if isinstance(uv, Mapping) else None
        return _canonical_digest(
            {"name": proj_map.get("name"), "build-backend": backend}
        )
    build_sys = data.get("build-system")
    build_reqs = (
        sorted(
            _requirement_name_and_marker(r)
            for r in build_sys.get("requires", ())
            if isinstance(r, str)
        )
        if isinstance(build_sys, Mapping)
        and isinstance(build_sys.get("requires"), list)
        else []
    )
    deps = (
        sorted(
            _requirement_name_and_marker(r)
            for r in proj_map.get("dependencies", ())
            if isinstance(r, str)
        )
        if isinstance(proj_map.get("dependencies"), list)
        else []
    )
    raw_extras = proj_map.get("optional-dependencies")
    extras: dict[str, list[tuple[str, str]]] = {}
    if isinstance(raw_extras, Mapping):
        for group, items in sorted(raw_extras.items()):
            if isinstance(items, list):
                extras[str(group)] = sorted(
                    _requirement_name_and_marker(r) for r in items if isinstance(r, str)
                )
    raw_dep_groups = data.get("dependency-groups")
    dep_groups: dict[str, list[tuple[str, str]]] = {}
    if isinstance(raw_dep_groups, Mapping):
        for group, items in sorted(raw_dep_groups.items()):
            if isinstance(items, list):
                dep_groups[str(group)] = sorted(
                    _requirement_name_and_marker(r) for r in items if isinstance(r, str)
                )
    return _canonical_digest(
        {
            "build-system": build_reqs,
            "dependencies": deps,
            "extras": extras,
            "dependency-groups": dep_groups,
        }
    )


def digest_uv_lock_piece(root: Path, path: str, piece: str, content: bytes) -> str:
    """Digest one member's or distribution's resolved closure inside ``uv.lock``.

    Replaces ``version`` with ``""`` on local ``editable`` / ``virtual``
    workspace entries so release version stamps do not churn unrelated test
    footprints, while preserving exact versions and sources for third-party
    packages and global lock settings.
    """
    del root, path
    from livery.workshop import parse_lock_closures

    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return hashlib.sha256(content).hexdigest()
    closures = parse_lock_closures(text)
    if closures is None:
        return hashlib.sha256(content).hexdigest()
    norm_piece = normalize_relpath(piece)
    nodes = closures.members.get(norm_piece)
    if nodes is None:
        nodes = closures.dist_closure(piece)
    if nodes is None:
        return hashlib.sha256(f"ABSENT:uv.lock:{piece}".encode()).hexdigest()
    normalized: list[tuple[str, str, str]] = []
    for name, version, source_json in nodes:
        try:
            source_obj = json.loads(source_json)
        except json.JSONDecodeError:
            source_obj = {}
        is_local = isinstance(source_obj, Mapping) and (
            "editable" in source_obj or "virtual" in source_obj
        )
        normalized.append((name, "" if is_local else version, source_json))
    normalized.sort()
    return _canonical_digest({"settings": closures.settings, "nodes": normalized})


def piece_digesters(root: Path) -> Mapping[str, PieceDigester]:
    """Answer ``graph.piece-digesters`` for Python manifests, locks, and sources."""
    del root
    return {
        "pyproject.toml": digest_pyproject_piece,
        "uv.lock": digest_uv_lock_piece,
        ".py": digest_python_source_piece,
        ".pyi": digest_python_source_piece,
    }
