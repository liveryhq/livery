"""Stable-Cargo content-addressed mtime and directory-entry-list cache helpers."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from livery.extensions.rust._manifest import _package_crate_dirs, crate_name_of
from livery.extensions.rust._targets import discover_cargo_crates
from livery.workshop_sdk import Package, discover_packages, extension_set

if TYPE_CHECKING:
    from collections.abc import Sequence

#: Default cache state path inside Cargo's target directory.
DEFAULT_STATE_REL = Path("target") / ".livery-mtime-cache.json"

#: Directory names skipped when snapshotting Cargo crate inputs.
_IGNORED_DIRS: frozenset[str] = frozenset(
    {".git", ".pytest_cache", ".venv", ".workshop", "__pycache__", "target"}
)


@dataclass(frozen=True)
class RestoreResult:
    """Summary returned by `restore_cargo_inputs`."""

    restored_files: int
    bumped_files: int
    invalidated_crates: tuple[str, ...]


def _entry_kind(entry: os.DirEntry[str]) -> str:
    if entry.is_symlink():
        return "l"
    if entry.is_dir(follow_symlinks=False):
        return "d"
    return "f"


def _scan_crate_tree(
    root: Path, crate_dir: Path
) -> tuple[dict[str, dict[str, Any]], dict[str, list[list[str]]], int]:
    files: dict[str, dict[str, Any]] = {}
    dirs: dict[str, list[list[str]]] = {}
    max_mtime = 0
    root_res = root.resolve()

    def _walk(current: Path) -> None:
        nonlocal max_mtime
        rel_dir = current.resolve().relative_to(root_res).as_posix()
        entries: list[list[str]] = []
        with os.scandir(current) as it:
            sorted_entries = sorted(it, key=lambda e: e.name)
        for entry in sorted_entries:
            if entry.name in _IGNORED_DIRS and entry.is_dir(follow_symlinks=False):
                continue
            kind = _entry_kind(entry)
            entries.append([entry.name, kind])
            full = Path(entry.path)
            if kind == "d":
                _walk(full)
            elif kind == "f":
                st = entry.stat(follow_symlinks=False)
                rel_file = full.resolve().relative_to(root_res).as_posix()
                files[rel_file] = {
                    "sha256": hashlib.sha256(full.read_bytes()).hexdigest(),
                    "mtime_ns": st.st_mtime_ns,
                    "size": st.st_size,
                    "mode": st.st_mode & 0o777,
                }
                if st.st_mtime_ns > max_mtime:
                    max_mtime = st.st_mtime_ns
        dirs[rel_dir] = entries

    if crate_dir.is_dir():
        _walk(crate_dir)
    return files, dirs, max_mtime


def _workspace_crate_dirs(
    root: Path, packages: Sequence[Package] | None
) -> dict[str, Path]:
    found: dict[str, Path] = {}
    members: Sequence[Package]
    if packages is not None:
        members = packages
    elif (root / "workshop.toml").is_file():
        members = [p for p in discover_packages(root) if "rust" in extension_set(p)]
    else:
        members = ()
    for pkg in members:
        for cdir in _package_crate_dirs(root, pkg):
            sub_pkg = Package(
                directory=cdir,
                path=cdir.resolve().relative_to(root.resolve()).as_posix(),
                name=pkg.name,
                depends=(),
                extensions=("rust",),
            )
            found[crate_name_of(sub_pkg)] = cdir
    if not found and (root / "Cargo.toml").is_file():
        for crate in discover_cargo_crates(root, use_metadata=False):
            found[crate.name] = root / crate.manifest_dir
    return dict(sorted(found.items()))


def _state_path(root: Path, target_dir: Path | None) -> Path:
    if target_dir is not None:
        return target_dir / ".livery-mtime-cache.json"
    return root / DEFAULT_STATE_REL


def _root_files(root: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for rel in ("Cargo.toml", "Cargo.lock", ".cargo/config.toml"):
        full = root / rel
        if full.is_file():
            st = full.stat()
            out[rel] = {
                "sha256": hashlib.sha256(full.read_bytes()).hexdigest(),
                "mtime_ns": st.st_mtime_ns,
                "size": st.st_size,
                "mode": st.st_mode & 0o777,
            }
    return out


def snapshot_cargo_inputs(
    root: Path,
    packages: Sequence[Package] | None = None,
    *,
    target_dir: Path | None = None,
) -> Path:
    """Record content hashes, mtimes, and directory entry lists for Cargo inputs."""
    tdir = target_dir or (root / "target")
    tdir.mkdir(parents=True, exist_ok=True)
    crate_dirs = _workspace_crate_dirs(root, packages)
    all_files = _root_files(root)
    max_mtime = max((int(v["mtime_ns"]) for v in all_files.values()), default=0)
    crates_payload: dict[str, Any] = {}
    for cname, cdir in crate_dirs.items():
        c_files, c_dirs, c_max = _scan_crate_tree(root, cdir)
        all_files.update(c_files)
        if c_max > max_mtime:
            max_mtime = c_max
        crates_payload[cname] = {
            "dir": cdir.resolve().relative_to(root.resolve()).as_posix(),
            "has_build_script": (cdir / "build.rs").is_file(),
            "files": sorted(c_files),
            "dirs": c_dirs,
        }
    max_mtime = max(max_mtime, time.time_ns())
    state_file = _state_path(root, target_dir)
    payload = {
        "schema": 1,
        "max_mtime_ns": max_mtime,
        "files": all_files,
        "crates": crates_payload,
    }
    state_file.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    return state_file


def _remove_crate_artifacts(target_dir: Path, crate_name: str) -> None:
    if not target_dir.is_dir():
        return
    prefixes = (f"{crate_name}-", f"{crate_name.replace('-', '_')}-")
    for bucket in (".fingerprint", "build"):
        for directory in sorted(target_dir.rglob(bucket), key=lambda p: p.as_posix()):
            if not directory.is_dir():
                continue
            for child in sorted(directory.iterdir(), key=lambda p: p.as_posix()):
                if child.name.startswith(prefixes):
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink(missing_ok=True)


def restore_cargo_inputs(
    root: Path,
    packages: Sequence[Package] | None = None,
    *,
    target_dir: Path | None = None,
) -> RestoreResult:
    """Restore mtimes by content hash and invalidate changed dirs / ``build.rs``."""
    state_file = _state_path(root, target_dir)
    if not state_file.is_file():
        return RestoreResult(0, 0, ())
    try:
        saved = json.loads(state_file.read_text("utf-8"))
    except (OSError, ValueError):
        return RestoreResult(0, 0, ())
    if not isinstance(saved, dict):
        return RestoreResult(0, 0, ())

    tdir = target_dir or (root / "target")
    saved_files = saved["files"] if isinstance(saved.get("files"), dict) else {}
    saved_crates = saved["crates"] if isinstance(saved.get("crates"), dict) else {}
    snapshot_max = int(saved.get("max_mtime_ns") or 0)
    bump_ns = snapshot_max + 1_000_000_000

    crate_dirs = _workspace_crate_dirs(root, packages)
    current_files = _root_files(root)
    current_dirs_by_crate: dict[str, dict[str, list[list[str]]]] = {}
    current_files_by_crate: dict[str, dict[str, dict[str, Any]]] = {}
    for cname, cdir in crate_dirs.items():
        c_files, c_dirs, _ = _scan_crate_tree(root, cdir)
        current_files.update(c_files)
        current_dirs_by_crate[cname] = c_dirs
        current_files_by_crate[cname] = c_files

    restored = 0
    bumped = 0
    changed_paths: set[str] = set()
    for rel, info in current_files.items():
        full = root / rel
        old = saved_files.get(rel)
        if isinstance(old, dict) and old.get("sha256") == info["sha256"]:
            saved_ns = int(old.get("mtime_ns") or info["mtime_ns"])
            os.utime(full, ns=(saved_ns, saved_ns))
            restored += 1
        else:
            changed_paths.add(rel)
            if int(info["mtime_ns"]) <= snapshot_max:
                os.utime(full, ns=(bump_ns, bump_ns))
                bumped += 1

    invalidated: set[str] = set()
    for cname, cdir in crate_dirs.items():
        old_crate = saved_crates.get(cname)
        if not isinstance(old_crate, dict):
            continue
        old_dirs = old_crate.get("dirs") or {}
        if old_dirs != current_dirs_by_crate.get(cname, {}):
            invalidated.add(cname)
            continue
        has_build = (
            bool(old_crate.get("has_build_script")) or (cdir / "build.rs").is_file()
        )
        if has_build and any(
            rel in changed_paths for rel in current_files_by_crate.get(cname, ())
        ):
            invalidated.add(cname)

    for cname in sorted(invalidated):
        _remove_crate_artifacts(tdir, cname)

    return RestoreResult(
        restored_files=restored,
        bumped_files=bumped,
        invalidated_crates=tuple(sorted(invalidated)),
    )


#: Volatile auth and lock files stripped before archiving ``CARGO_HOME``.
_VOLATILE_FILES: tuple[str, ...] = (
    "credentials",
    "credentials.toml",
    ".package-cache",
    ".package-cache-mutate",
)

#: Unpacked source checkouts and installed binaries excluded from archives.
_VOLATILE_DIRS: tuple[str, ...] = ("registry/src", "git/checkouts", "bin")

#: Reclaimable unpacked trees safe to prune on persistent runners and desks.
_PRUNE_DIRS: tuple[str, ...] = ("registry/src", "git/checkouts")


def prepare_cargo_cache(cache_dir: Path) -> str:
    """Strip credentials, lock files, and unpacked trees from *cache_dir*.

    Preserves compact archive inputs declared in ``[ci.cache] save-paths``
    (``registry/index``, ``registry/cache``, and ``git/db``).
    """
    if not cache_dir.is_dir():
        return ""
    removed_files = 0
    for name in _VOLATILE_FILES:
        target = cache_dir / name
        if target.is_file() or target.is_symlink():
            target.unlink()
            removed_files += 1
    removed_dirs = 0
    for rel in _VOLATILE_DIRS:
        target = cache_dir / rel
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
            removed_dirs += 1
    return f"cargo cache: stripped {removed_files} file(s) and {removed_dirs} dir(s)"


def prune_cargo_cache(cache_dir: Path) -> None:
    """Remove unpacked ``registry/src`` and ``git/checkouts`` under *cache_dir*."""
    if not cache_dir.is_dir():
        return
    for rel in _PRUNE_DIRS:
        target = cache_dir / rel
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
