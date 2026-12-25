"""``Cargo.lock`` generation, ``--locked`` check, closure attribution, and updates."""

from __future__ import annotations

import fnmatch
import json
import tomllib
import urllib.request
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, cast

import livery.footman as footman
from livery.extensions.rust._manifest import crate_name_of, primary_cargo_dir
from livery.extensions.rust._toolchain import _resolve_rust_tool, rust_toolchain_env
from livery.extensions.rust._workspace import (
    EXTENSION,
    discover_cargo_members,
    project_sparse_cargo,
)
from livery.footman import fail
from livery.toolroom.env import parse_exclude_newer
from livery.workshop import (
    Delta,
    WorkspaceLock,
    dependencies_cooldown,
    dependencies_exclude_newer_allow,
    discover_packages,
    extension_set,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

CargoNode = tuple[str, str, str, str]
VersionInfo = tuple[str, datetime, bool]

CRATES_IO_SOURCE = "registry+https://github.com/rust-lang/crates.io-index"
CRATES_IO_API = "https://crates.io/api/v1/crates"


def _parse_lock(text: str) -> dict[str, Any] | None:
    if not text.strip():
        return None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None


def _run_cargo(root: Path, *args: str) -> footman.Result:
    cargo = _resolve_rust_tool(root, "cargo")
    return footman.run(
        [str(cargo), *args],
        cwd=root,
        env=rust_toolchain_env(root),
        nofail=True,
        recorded=False,
    )


def stale_cargo_lock(root: Path, *, offline: bool = False) -> list[str]:
    """Check whether ``Cargo.lock`` matches *root*'s ``Cargo.toml`` manifests."""
    if not discover_cargo_members(root):
        return []
    lock_path = root / "Cargo.lock"
    if not lock_path.is_file():
        return [
            "Cargo.lock is missing: Cargo workspace members exist without Cargo.lock"
        ]
    result = _run_cargo(root, "metadata", "--locked", "--format-version=1", "--offline")
    if result.code == 0:
        return []
    combined = f"{result.stderr or ''}\n{result.stdout or ''}".strip()
    lower = combined.lower()
    needs_update = (
        "needs to be updated" in lower or "lock file" in lower or "--locked" in lower
    )
    if not needs_update and not offline:
        retry = _run_cargo(root, "metadata", "--locked", "--format-version=1")
        if retry.code == 0:
            return []
        combined = f"{retry.stderr or ''}\n{retry.stdout or ''}".strip()
        lower = combined.lower()
        needs_update = (
            "needs to be updated" in lower
            or "lock file" in lower
            or "--locked" in lower
        )
    if needs_update:
        return ["Cargo.lock is not current: the Cargo.toml declarations moved past it"]
    lines = [line.strip() for line in combined.splitlines() if line.strip()]
    detail = next((line for line in lines if line.startswith("error")), "")
    if not detail and lines:
        detail = lines[-1]
    suffix = f" ({detail})" if detail else ""
    return [f"Cargo.lock could not be checked{suffix}"]


def write_cargo_lock(
    root: Path,
    *,
    upgrade: bool = False,
    check: bool = False,
    offline: bool = False,
) -> None:
    """Generate, check, or upgrade ``Cargo.lock`` at *root*."""
    has_members = bool(discover_cargo_members(root))
    lock_path = root / "Cargo.lock"
    if not has_members and not lock_path.is_file():
        return
    if check:
        problems = stale_cargo_lock(root, offline=offline)
        if problems:
            fail("; ".join(problems))
        return
    if upgrade:
        update_cargo_lock(root, ())
        return
    if lock_path.is_file() and not stale_cargo_lock(root, offline=offline):
        return
    args = ["generate-lockfile", *(("--offline",) if offline else ())]
    result = _run_cargo(root, *args)
    if result.code != 0:
        detail = (result.stderr or result.stdout or "").strip()
        fail(f"cargo generate-lockfile exited {result.code}:\n{detail}")
    if not offline:
        _enforce_cooldown(root)


def _parse_rfc3339(raw: str) -> datetime:
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    parsed = datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _fetch_crates_io_versions(crate: str) -> tuple[VersionInfo, ...]:
    req = urllib.request.Request(
        f"{CRATES_IO_API}/{crate}",
        headers={
            "Accept": "application/json",
            "User-Agent": "livery-workshop (https://livery.sh)",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    versions = payload.get("versions")
    if not isinstance(versions, list):
        return ()
    out: list[VersionInfo] = []
    for entry in versions:
        if not isinstance(entry, dict):
            continue
        num = str(entry.get("num") or "").strip()
        created = str(entry.get("created_at") or "").strip()
        yanked = bool(entry.get("yanked", False))
        if num and created:
            out.append((num, _parse_rfc3339(created), yanked))
    return tuple(out)


def _norm_crate(name: str) -> str:
    return name.strip().lower().replace("_", "-")


def _is_allowed(crate: str, patterns: Sequence[str]) -> bool:
    norm = _norm_crate(crate)
    for pattern in patterns:
        norm_pat = _norm_crate(pattern)
        if fnmatch.fnmatchcase(norm, norm_pat):
            return True
    return False


def _order_over_cutoff(
    entries: Sequence[dict[str, Any]],
    targets: Mapping[tuple[str, str], str],
) -> list[tuple[str, str, str]]:
    """Order over-cutoff ``(name, version, target)`` dependents before deps."""
    by_name: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        by_name.setdefault(str(entry.get("name", "")), []).append(entry)
    keys = set(targets)
    indegree: dict[tuple[str, str], int] = dict.fromkeys(keys, 0)
    deps_of: dict[tuple[str, str], set[tuple[str, str]]] = {k: set() for k in keys}
    for entry in entries:
        parent = (str(entry.get("name") or ""), str(entry.get("version") or ""))
        if parent not in keys:
            continue
        for raw_dep in cast("list[str]", entry.get("dependencies") or []):
            for dep_entry in _resolve_dep_spec(raw_dep, by_name):
                child = (
                    str(dep_entry.get("name") or ""),
                    str(dep_entry.get("version") or ""),
                )
                if child in keys and child != parent and child not in deps_of[parent]:
                    deps_of[parent].add(child)
                    indegree[child] += 1
    ready = sorted(k for k, deg in indegree.items() if deg == 0)
    ordered: list[tuple[str, str, str]] = []
    emitted: set[tuple[str, str]] = set()
    while ready:
        cur = ready.pop(0)
        ordered.append((cur[0], cur[1], targets[cur]))
        emitted.add(cur)
        for child in sorted(deps_of[cur]):
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
        ready.sort()
    for key in sorted(keys - emitted):
        ordered.append((key[0], key[1], targets[key]))
    return ordered


def _enforce_cooldown(
    root: Path,
    *,
    only_crates: frozenset[str] | None = None,
    now: datetime | None = None,
    fetch_versions: Callable[[str], Sequence[VersionInfo]] | None = None,
) -> list[str]:
    """Downgrade crates.io entries in ``Cargo.lock`` newer than ``exclude-newer``."""
    cooldown = dependencies_cooldown(root)
    if not cooldown:
        return []
    lock_path = root / "Cargo.lock"
    if not lock_path.is_file():
        return []
    cutoff = parse_exclude_newer(cooldown, now=now)
    allowed = dependencies_exclude_newer_allow(root)
    fetcher = _fetch_crates_io_versions if fetch_versions is None else fetch_versions
    versions_cache: dict[str, list[VersionInfo]] = {}
    pinned_notes: list[str] = []

    while True:
        parsed = _parse_lock(lock_path.read_text("utf-8"))
        if parsed is None:
            return pinned_notes
        entries = cast("list[dict[str, Any]]", parsed.get("package") or [])
        targets: dict[tuple[str, str], str] = {}
        for entry in entries:
            source = str(entry.get("source") or "")
            if source != CRATES_IO_SOURCE:
                continue
            name = str(entry.get("name") or "")
            version = str(entry.get("version") or "")
            if not name or not version:
                continue
            if only_crates is not None and _norm_crate(name) not in only_crates:
                continue
            if _is_allowed(name, allowed):
                continue
            if name not in versions_cache:
                versions_cache[name] = list(fetcher(name))
            versions = versions_cache[name]
            by_num = {num: (ts, yanked) for num, ts, yanked in versions}
            current_info = by_num.get(version)
            if current_info is None or current_info[0] <= cutoff:
                continue
            eligible = [
                num
                for num, ts, yanked in sorted(
                    versions, key=lambda item: item[1], reverse=True
                )
                if not yanked and ts <= cutoff
            ]
            if not eligible:
                fail(
                    f"Cargo.lock resolved {name} {version}, published after"
                    f" [dependencies] exclude-newer ({cooldown}), and no non-yanked"
                    " release predates the cutoff; add it to"
                    " [dependencies] exclude-newer-allow if intentional"
                )
            targets[(name, version)] = eligible[0]
        if not targets:
            return pinned_notes
        progressed = False
        deferred: list[tuple[str, str, str, footman.Result]] = []
        for name, version, target_ver in _order_over_cutoff(entries, targets):
            res = _run_cargo(
                root, "update", "-p", f"{name}@{version}", "--precise", target_ver
            )
            if res.code == 0:
                pinned_notes.append(
                    f"cargo: pinned {name} {version} -> {target_ver} (exclude-newer)"
                )
                progressed = True
                break
            deferred.append((name, version, target_ver, res))
        if not progressed:
            name, version, target_ver, res = deferred[0]
            detail = (res.stderr or res.stdout or "").strip()
            fail(
                f"cargo update -p {name}@{version} --precise {target_ver}"
                f" exited {res.code}:\n{detail}"
            )


def update_cargo_lock(
    root: Path,
    names: tuple[str, ...],
    *,
    now: datetime | None = None,
    fetch_versions: Callable[[str], Sequence[VersionInfo]] | None = None,
) -> list[str]:
    """Run ``cargo update`` for ``fm workflow.update`` honouring ``exclude-newer``."""
    lock_path = root / "Cargo.lock"
    if not discover_cargo_members(root) or not lock_path.is_file():
        return []
    before_parsed = _parse_lock(lock_path.read_text("utf-8"))
    before_entries = {
        (str(e.get("name", "")), str(e.get("version", "")))
        for e in cast(
            "list[dict[str, Any]]", (before_parsed or {}).get("package") or []
        )
    }
    locked_names = {_norm_crate(pkg_name) for pkg_name, _ver in before_entries}
    notes: list[str] = []
    if not names:
        res = _run_cargo(root, "update")
        if res.code != 0:
            detail = (res.stderr or res.stdout or "").strip()
            fail(f"cargo update exited {res.code}:\n{detail}")
        notes.append("cargo: upgraded Cargo.lock dependencies")
    else:
        matched = [n for n in names if _norm_crate(n) in locked_names]
        if not matched:
            return []
        for target in matched:
            res = _run_cargo(root, "update", "-p", target)
            if res.code != 0:
                detail = (res.stderr or res.stdout or "").strip()
                fail(f"cargo update -p {target} exited {res.code}:\n{detail}")
            notes.append(f"cargo: upgraded {target}")

    after_parsed = _parse_lock(lock_path.read_text("utf-8"))
    after_entries = {
        (str(e.get("name", "")), str(e.get("version", "")))
        for e in cast("list[dict[str, Any]]", (after_parsed or {}).get("package") or [])
    }
    moved_crates = {
        _norm_crate(name) for name, _ver in (after_entries - before_entries)
    }
    if moved_crates:
        notes += _enforce_cooldown(
            root,
            only_crates=frozenset(moved_crates),
            now=now,
            fetch_versions=fetch_versions,
        )
    return notes


def _cargo_node(entry: Mapping[str, Any]) -> CargoNode:
    return (
        str(entry.get("name", "")),
        str(entry.get("version", "")),
        str(entry.get("source", "")),
        str(entry.get("checksum", "")),
    )


def _resolve_dep_spec(
    spec: str,
    by_name: Mapping[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Resolve a ``Cargo.lock`` dependency spec (``"foo"``, ``"foo 1.0"``, etc.)."""
    raw = spec.strip()
    source_filter = ""
    if raw.endswith(")") and " (" in raw:
        raw, _, tail = raw.rpartition(" (")
        source_filter = tail[:-1]
    parts = raw.split()
    name = parts[0]
    ver_filter = parts[1] if len(parts) >= 2 else ""
    candidates = by_name.get(name, [])
    return [
        entry
        for entry in candidates
        if (not ver_filter or str(entry.get("version", "")) == ver_filter)
        and (not source_filter or str(entry.get("source", "")) == source_filter)
    ]


def _traverse_cargo_closure(
    starts: Iterable[dict[str, Any]],
    by_name: Mapping[str, list[dict[str, Any]]],
) -> frozenset[CargoNode]:
    seen: dict[CargoNode, dict[str, Any]] = {
        _cargo_node(entry): entry for entry in starts
    }
    stack: list[dict[str, Any]] = list(seen.values())
    while stack:
        current = stack.pop()
        for raw_dep in cast("list[str]", current.get("dependencies") or []):
            for dep_entry in _resolve_dep_spec(raw_dep, by_name):
                key = _cargo_node(dep_entry)
                if key not in seen:
                    seen[key] = dep_entry
                    stack.append(dep_entry)
    return frozenset(seen)


def _workspace_crate_owners(root: Path, delta: Delta) -> dict[str, str]:
    """Map workspace Cargo crate names (current + removed) to package paths."""
    owners: dict[str, str] = {}
    if (root / "workshop.toml").is_file():
        for pkg in discover_packages(root):
            if EXTENSION not in extension_set(pkg):
                continue
            owners[pkg.name] = pkg.path
            owners[PurePosixPath(pkg.path).name] = pkg.path
            if primary_cargo_dir(pkg) is not None:
                owners[crate_name_of(pkg)] = pkg.path
            crates_dir = pkg.directory / "crates"
            if crates_dir.is_dir():
                for child in sorted(crates_dir.iterdir(), key=lambda p: p.as_posix()):
                    manifest = child / "Cargo.toml"
                    if child.is_dir() and manifest.is_file():
                        try:
                            data = tomllib.loads(manifest.read_text("utf-8"))
                        except tomllib.TOMLDecodeError:
                            data = {}
                        cname = (data.get("package") or {}).get("name")
                        if isinstance(cname, str) and cname:
                            owners[cname] = pkg.path
    for removed_path, removed_name in delta.removed:
        if removed_name:
            owners.setdefault(removed_name, removed_path)
        owners.setdefault(PurePosixPath(removed_path).name, removed_path)
    return owners


def _lock_member_closures(
    lock: Mapping[str, Any],
    owners: Mapping[str, str],
) -> tuple[dict[str, frozenset[CargoNode]], frozenset[CargoNode]] | None:
    entries = cast("list[dict[str, Any]]", lock.get("package") or [])
    by_name: dict[str, list[dict[str, Any]]] = {}
    all_nodes: set[CargoNode] = set()
    for entry in entries:
        by_name.setdefault(str(entry.get("name", "")), []).append(entry)
        all_nodes.add(_cargo_node(entry))

    member_starts: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        if entry.get("source"):
            continue
        name = str(entry.get("name", ""))
        pkg_path = owners.get(name)
        if pkg_path is None:
            return None
        member_starts.setdefault(pkg_path, []).append(entry)

    closures = {
        pkg_path: _traverse_cargo_closure(starts, by_name)
        for pkg_path, starts in member_starts.items()
    }
    return closures, frozenset(all_nodes)


def cargo_lock_affected(
    root: Path, before: str, now: str, delta: Delta
) -> set[str] | None:
    """Attribute a ``Cargo.lock`` diff to workspace member paths whose closure moved."""
    old_lock = _parse_lock(before)
    new_lock = _parse_lock(now)
    if old_lock is None or new_lock is None:
        return None
    settings = {key for key in (*old_lock, *new_lock) if key != "package"}
    if any(old_lock.get(key) != new_lock.get(key) for key in settings):
        return None
    owners = _workspace_crate_owners(root, delta)
    old_parsed = _lock_member_closures(old_lock, owners)
    new_parsed = _lock_member_closures(new_lock, owners)
    if old_parsed is None or new_parsed is None:
        return None
    old_members, old_all = old_parsed
    new_members, new_all = new_parsed
    affected = {
        path
        for path, closure in new_members.items()
        if closure != old_members.get(path, frozenset())
    }
    covered: set[CargoNode] = set()
    removed_paths = {path for path, _ in delta.removed}
    added_paths = {pkg.path for pkg in delta.added}
    for path in affected | removed_paths | added_paths:
        covered |= new_members.get(path, frozenset())
        covered |= old_members.get(path, frozenset())
    if (old_all ^ new_all) - covered:
        return None
    return affected


def _dispatch_write(
    root: Path,
    *,
    upgrade: bool = False,
    check: bool = False,
    offline: bool = False,
) -> None:
    write_cargo_lock(root, upgrade=upgrade, check=check, offline=offline)


def _dispatch_stale(root: Path) -> list[str]:
    return stale_cargo_lock(root)


def _dispatch_affected(
    root: Path, before: str, now: str, delta: Delta
) -> set[str] | None:
    return cargo_lock_affected(root, before, now, delta)


def _dispatch_update(root: Path, names: tuple[str, ...]) -> list[str]:
    return update_cargo_lock(root, names)


def cargo_workspace_locks(root: Path) -> tuple[WorkspaceLock, ...]:
    """Answer ``workspace.locks`` with the workspace ``Cargo.lock`` handler."""
    del root
    return (
        WorkspaceLock(
            lock_file="Cargo.lock",
            manifest_name="Cargo.toml",
            write=_dispatch_write,
            stale=_dispatch_stale,
            affected=_dispatch_affected,
            update=_dispatch_update,
            cone_dirs=(".cargo",),
            project_sparse=project_sparse_cargo,
        ),
    )


def digest_cargo_toml_piece(root: Path, path: str, piece: str, content: bytes) -> str:
    """Digest one named *piece* of ``Cargo.toml``."""
    import hashlib

    from livery.workshop import toml_section_digest

    del root, path
    if piece not in ("interface", "build-inputs", "dependency-names"):
        return toml_section_digest(content, piece)
    try:
        data = tomllib.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return hashlib.sha256(content).hexdigest()
    if piece == "interface":
        pkg = data.get("package")
        pkg_name = pkg.get("name") if isinstance(pkg, dict) else None
        payload = {"name": pkg_name, "lib": data.get("lib")}
        return hashlib.sha256(
            json.dumps(
                payload, sort_keys=True, separators=(",", ":"), default=str
            ).encode("utf-8")
        ).hexdigest()
    if piece == "build-inputs":
        pkg = data.get("package")
        pkg_meta = (
            {k: v for k, v in pkg.items() if k != "version"}
            if isinstance(pkg, dict)
            else {}
        )
        dep_names: dict[str, object] = {}
        for key in ("dependencies", "dev-dependencies", "build-dependencies"):
            tbl = data.get(key)
            if isinstance(tbl, dict):
                dep_names[key] = {
                    str(k): (
                        {fk: fv for fk, fv in v.items() if fk != "version"}
                        if isinstance(v, dict)
                        else ""
                    )
                    for k, v in sorted(tbl.items())
                }
        payload_bi = {
            "package": pkg_meta,
            "lib": data.get("lib"),
            "bin": data.get("bin"),
            "features": data.get("features"),
            "deps": dep_names,
        }
        return hashlib.sha256(
            json.dumps(
                payload_bi, sort_keys=True, separators=(",", ":"), default=str
            ).encode("utf-8")
        ).hexdigest()
    sections: dict[str, object] = {}
    for key in ("dependencies", "dev-dependencies", "build-dependencies"):
        tbl = data.get(key)
        if isinstance(tbl, dict):
            sections[key] = sorted(str(k) for k in tbl)
    targets = data.get("target")
    if isinstance(targets, dict):
        target_deps: dict[str, dict[str, list[str]]] = {}
        for triple, t_tbl in sorted(targets.items()):
            if not isinstance(t_tbl, dict):
                continue
            entry: dict[str, list[str]] = {}
            for key in ("dependencies", "dev-dependencies", "build-dependencies"):
                tbl = t_tbl.get(key)
                if isinstance(tbl, dict):
                    entry[key] = sorted(str(k) for k in tbl)
            if entry:
                target_deps[str(triple)] = entry
        if target_deps:
            sections["target"] = target_deps
    return hashlib.sha256(
        json.dumps(sections, sort_keys=True, separators=(",", ":"), default=str).encode(
            "utf-8"
        )
    ).hexdigest()


def digest_cargo_lock_piece(root: Path, path: str, piece: str, content: bytes) -> str:
    """Digest one crate's resolved dependency closure inside ``Cargo.lock``."""
    import hashlib

    from livery.workshop import normalize_relpath

    del path
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return hashlib.sha256(content).hexdigest()
    parsed = _parse_lock(text)
    if parsed is None:
        return hashlib.sha256(content).hexdigest()
    entries = cast("list[dict[str, Any]]", parsed.get("package") or [])
    by_name: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        by_name.setdefault(str(entry.get("name", "")), []).append(entry)
    norm_piece = normalize_relpath(piece)
    starts = list(by_name.get(piece, ()))
    if not starts:
        target_norm = _norm_crate(piece)
        starts = [
            entry
            for entry in entries
            if _norm_crate(str(entry.get("name", ""))) == target_norm
        ]
    if not starts and "/" in norm_piece:
        owners = _workspace_crate_owners(root, Delta((), ()))
        starts = [
            entry
            for entry in entries
            if not entry.get("source")
            and owners.get(str(entry.get("name", ""))) == norm_piece
        ]
    if not starts:
        return hashlib.sha256(f"ABSENT:Cargo.lock:{piece}".encode()).hexdigest()
    closure = _traverse_cargo_closure(starts, by_name)
    normalized = sorted(
        (name, version if source else "", source, checksum)
        for name, version, source, checksum in closure
    )
    settings = {key: parsed[key] for key in sorted(parsed) if key != "package"}
    payload = {"settings": settings, "nodes": normalized}
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode(
            "utf-8"
        )
    ).hexdigest()
