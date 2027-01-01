"""Cargo path-dependency closure, ``uv.cache-keys``, and ``path``-aside overlays."""

from __future__ import annotations

import os
import re
import tarfile
import tempfile
from collections.abc import Collection, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import livery.extensions.rust as rust
from livery.extensions.maturin import _ci
from livery.footman import fail
from livery.workshop_sdk import (
    TOMLDecodeError,
    answer,
    parse_toml_text,
)

#: Cargo dependency sections inspected for workspace ``path`` edges.
_DEP_SECTIONS: tuple[str, ...] = (
    "dependencies",
    "build-dependencies",
    "dev-dependencies",
)
_BUILD_DEP_SECTIONS: tuple[str, ...] = ("dependencies", "build-dependencies")
_HEADER_RE = re.compile(r"^\[([^\]]+)\]\s*$", flags=re.M)


@dataclass(frozen=True)
class _SiblingDep:
    """One workspace Rust sibling crate reachable from a ``maturin`` package."""

    package: Any
    crate_dir: Path
    crate_name: str
    publishable: bool
    floor: str


@dataclass(frozen=True)
class CargoOverlay:
    """Environment overrides and extra Linux mounts for a ``path``-aside build.

    Attributes:
        env: Environment variables exported to ``maturin`` / ``cargo``.
        mounts: Extra host directories requiring container mounts on Linux.
    """

    env: Mapping[str, str]
    mounts: tuple[Path, ...] = ()


def is_cargo_publishable(package: Any) -> bool:
    """Whether *package*'s Rust crate publishes to Cargo rather than via ``path``."""
    if not getattr(package, "publish", True):
        return False
    pkg_shim = _ci.as_package_shim(package)
    crate_dir = rust.primary_cargo_dir(pkg_shim)
    if crate_dir is None:
        return True
    manifest = crate_dir / "Cargo.toml"
    if not manifest.is_file():
        return True
    try:
        data = parse_toml_text(manifest.read_text("utf-8"))
    except TOMLDecodeError:
        return True
    pkg_tbl = data.get("package")
    if not isinstance(pkg_tbl, dict):
        return True
    raw_publish = pkg_tbl.get("publish")
    if raw_publish is False:
        return False
    return not (isinstance(raw_publish, list) and not raw_publish)


def _extract_dep_tables(
    data: Mapping[str, Any], sections: tuple[str, ...]
) -> list[dict[str, Any]]:
    tables: list[dict[str, Any]] = []
    for sec in sections:
        tbl = data.get(sec)
        if isinstance(tbl, dict):
            tables.append(tbl)
    targets = data.get("target")
    if isinstance(targets, dict):
        for target_cfg in targets.values():
            if isinstance(target_cfg, dict):
                for sec in sections:
                    tbl = target_cfg.get(sec)
                    if isinstance(tbl, dict):
                        tables.append(tbl)
    return tables


def _workspace_deps(root: Path) -> Mapping[str, Any]:
    root_cargo = root / "Cargo.toml"
    if not root_cargo.is_file():
        return {}
    try:
        data = parse_toml_text(root_cargo.read_text("utf-8"))
    except TOMLDecodeError:
        return {}
    ws_deps = (data.get("workspace") or {}).get("dependencies")
    return ws_deps if isinstance(ws_deps, dict) else {}


def _cargo_path_targets(
    root: Path, crate_dir: Path, *, sections: tuple[str, ...] = _DEP_SECTIONS
) -> tuple[Path, ...]:
    """Direct workspace directory targets referenced by ``path`` in *crate_dir*."""
    manifest = crate_dir / "Cargo.toml"
    if not manifest.is_file():
        return ()
    try:
        data = parse_toml_text(manifest.read_text("utf-8"))
    except TOMLDecodeError:
        return ()
    ws_deps = _workspace_deps(root)
    base_resolved = root.resolve()
    found: list[Path] = []
    for tbl in _extract_dep_tables(data, sections):
        for key, spec in tbl.items():
            resolved_spec = spec
            if (
                isinstance(spec, dict)
                and spec.get("workspace") is True
                and key in ws_deps
            ):
                ws_entry = ws_deps[key]
                resolved_spec = ws_entry if isinstance(ws_entry, dict) else {}
            if not isinstance(resolved_spec, dict):
                continue
            raw_path = resolved_spec.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            target = (crate_dir / raw_path).resolve()
            if (
                target.is_dir()
                and (target / "Cargo.toml").is_file()
                and (target == base_resolved or base_resolved in target.parents)
                and target not in found
            ):
                found.append(target)
    return tuple(found)


def cargo_closure_dirs(root: Path, package: Any) -> tuple[Path, ...]:
    """Transitive workspace Cargo crate directories starting at *package*."""
    pkg = _ci.as_package_shim(package, root)
    own_dir = rust.primary_cargo_dir(pkg)
    if own_dir is None:
        return ()
    own_resolved = own_dir.resolve()
    by_path = {member.path: member for member in _ci.discover_packages_shim(root)}
    visited: dict[Path, None] = {own_resolved: None}
    stack: list[tuple[Any | None, Path]] = [(pkg, own_resolved)]
    while stack:
        current_pkg, current_dir = stack.pop()
        for target_dir in _cargo_path_targets(root, current_dir):
            if target_dir not in visited:
                visited[target_dir] = None
                stack.append((None, target_dir))
        if current_pkg is not None:
            for edge in current_pkg.depends:
                dep_pkg = by_path.get(edge.path)
                if dep_pkg is None:
                    continue
                dep_dir = rust.primary_cargo_dir(dep_pkg)
                if dep_dir is not None:
                    dep_resolved = dep_dir.resolve()
                    if dep_resolved not in visited:
                        visited[dep_resolved] = None
                        stack.append((dep_pkg, dep_resolved))
    others = sorted(
        (d for d in visited if d != own_resolved),
        key=lambda p: p.as_posix(),
    )
    return (own_resolved, *others)


def closure_input_files(root: Path, package: Any) -> tuple[Path, ...]:
    """Sorted Rust/Cargo/pyproject input files across *package*'s Cargo closure."""
    pkg = _ci.as_package_shim(package, root)
    seen: dict[str, Path] = {}
    root_resolved = root.resolve()

    def _add(path: Path) -> None:
        if path.is_file():
            try:
                rel = path.resolve().relative_to(root_resolved).as_posix()
            except ValueError:
                rel = path.as_posix()
            seen.setdefault(rel, path)

    _add(pkg.directory / "pyproject.toml")
    _add(root / "Cargo.lock")
    for crate_dir in cargo_closure_dirs(root, pkg):
        _add(crate_dir / "Cargo.toml")
        _add(crate_dir / "build.rs")
        src_dir = crate_dir / "src"
        if src_dir.is_dir():
            for rs in sorted(src_dir.rglob("*.rs"), key=lambda p: p.as_posix()):
                _add(rs)
    return tuple(seen[key] for key in sorted(seen))


def uv_cache_keys_for(root: Path, package: Any) -> list[dict[str, str]]:
    """Compute ``[tool.uv] cache-keys`` entries for *package*'s Cargo path closure."""
    pkg = _ci.as_package_shim(package, root)
    pkg_dir = pkg.directory.resolve()
    patterns: list[str] = ["pyproject.toml"]
    for crate_dir in cargo_closure_dirs(root, pkg):
        rel_dir = os.path.relpath(crate_dir, pkg_dir).replace("\\", "/")
        prefix = "" if rel_dir == "." else f"{rel_dir.rstrip('/')}/"
        patterns.extend(
            (f"{prefix}Cargo.toml", f"{prefix}src/**/*.rs", f"{prefix}build.rs")
        )
    lock_file = (root / "Cargo.lock").resolve()
    if lock_file.is_file():
        patterns.append(os.path.relpath(lock_file, pkg_dir).replace("\\", "/"))
    return [{"file": pattern} for pattern in dict.fromkeys(patterns)]


def _format_cache_keys_toml(entries: list[dict[str, str]]) -> str:
    lines = ["cache-keys = [\n"]
    for entry in entries:
        lines.append(f'    {{ file = "{entry["file"]}" }},\n')
    lines.append("]\n")
    return "".join(lines)


def render_uv_cache_keys(root: Path, package: Any) -> bool:
    """Update ``[tool.uv] cache-keys`` in *package*'s ``pyproject.toml`` if drifted."""
    pkg = _ci.as_package_shim(package, root)
    pyproject = pkg.directory / "pyproject.toml"
    if not pyproject.is_file():
        return False
    original = pyproject.read_text("utf-8")
    try:
        data = parse_toml_text(original)
    except TOMLDecodeError:
        return False
    desired = uv_cache_keys_for(root, pkg)
    existing_uv = (data.get("tool") or {}).get("uv")
    if isinstance(existing_uv, dict) and existing_uv.get("cache-keys") == desired:
        return False

    block = _format_cache_keys_toml(desired).rstrip("\n")
    headers = list(_HEADER_RE.finditer(original))
    uv_hdr = next((m for m in headers if m.group(1).strip() == "tool.uv"), None)
    if uv_hdr is None:
        updated = original.rstrip("\n") + f"\n\n[tool.uv]\n{block}\n"
        pyproject.write_text(updated, encoding="utf-8")
        return True

    hdr_idx = headers.index(uv_hdr)
    body_start = uv_hdr.end()
    body_end = (
        headers[hdr_idx + 1].start() if hdr_idx + 1 < len(headers) else len(original)
    )
    body = original[body_start:body_end]
    key_re = re.compile(
        r"^[ \t]*cache-keys[ \t]*=[ \t]*\[(?:[^\]]|\n)*?\]",
        flags=re.M,
    )
    match = key_re.search(body)
    if match is not None:
        new_body = body[: match.start()] + block + body[match.end() :]
    else:
        stripped = body.rstrip("\n")
        tail = body[len(stripped) :] if stripped else "\n"
        prefix = f"{stripped}\n" if stripped else "\n"
        new_body = f"{prefix}{block}{tail}"
    updated = original[:body_start] + new_body + original[body_end:]
    pyproject.write_text(updated, encoding="utf-8")
    return True


def _sibling_deps(root: Path, package: Any) -> list[_SiblingDep]:
    """Direct and transitive workspace Rust siblings used by *package*."""
    pkg = _ci.as_package_shim(package, root)
    by_dir: dict[Path, Any] = {}
    for member in _ci.discover_packages_shim(root):
        crate_dir = rust.primary_cargo_dir(member)
        if crate_dir is not None:
            by_dir[crate_dir.resolve()] = member
    floor_by_path = {
        edge.path: edge.floor for edge in pkg.depends if edge.kind != "tool"
    }

    own_dir = rust.primary_cargo_dir(pkg)
    if own_dir is None:
        return []
    seen_dirs: set[Path] = {own_dir.resolve()}
    queue: list[Path] = [own_dir.resolve()]
    found: list[_SiblingDep] = []
    while queue:
        cur = queue.pop(0)
        for target_dir in _cargo_path_targets(root, cur, sections=_BUILD_DEP_SECTIONS):
            if target_dir in seen_dirs:
                continue
            seen_dirs.add(target_dir)
            sib = by_dir.get(target_dir)
            if sib is None or sib.path == pkg.path:
                continue
            found.append(
                _SiblingDep(
                    package=sib,
                    crate_dir=target_dir,
                    crate_name=rust.crate_name_of(sib),
                    publishable=is_cargo_publishable(sib),
                    floor=floor_by_path.get(sib.path, ""),
                )
            )
            queue.append(target_dir)
    return found


def cargo_registries(root: Path) -> list[dict[str, str]]:
    """Resolve Cargo registries from ``CARGO_REGISTRY_INDEX`` or config."""
    env_index = os.environ.get("CARGO_REGISTRY_INDEX", "").strip()
    if env_index:
        return [
            {
                "url": env_index,
                "token": os.environ.get("CARGO_REGISTRY_TOKEN", "").strip(),
            }
        ]
    ws_dir = Path(str(answer("workshop.workspace-dir")))
    rel_ws = (
        (root.resolve().relative_to(ws_dir.resolve()).as_posix() or ".")
        if root.resolve().is_relative_to(ws_dir.resolve())
        else "."
    )
    try:
        targets = answer("workshop.registries:cargo", rel_ws)
    except Exception:
        targets = ()
    if isinstance(targets, list):
        resolved = [
            {
                "url": str(t.get("url") or ""),
                "token": str(t.get("token") or ""),
            }
            for t in targets
            if isinstance(t, Mapping) and str(t.get("url") or "")
        ]
        if resolved:
            return resolved

    contract_file = root / "workshop.toml"
    if not contract_file.is_file():
        return []
    try:
        contract = parse_toml_text(contract_file.read_text("utf-8"))
    except TOMLDecodeError:
        return []
    raw = (contract.get("registries") or {}).get("cargo")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("url") or "").strip()
        token_env = str(entry.get("token-env") or "").strip()
        token = os.environ.get(token_env, "").strip() if token_env else ""
        if url:
            out.append({"url": url, "token": token})
    return out


def _strip_path_from_manifest(
    manifest: Path,
    crate_versions: Mapping[str, str],
    *,
    registry_name: str = "",
) -> str | None:
    """Strip ``path = ...`` for *crate_versions* in *manifest*; return original text."""
    original = manifest.read_text("utf-8")
    updated = original
    for crate, version in crate_versions.items():
        pattern = re.compile(
            rf"^([ \t]*{re.escape(crate)}[ \t]*=[ \t]*\{{)([^\n\}}]*)(\}})",
            flags=re.M,
        )

        def _rewrite(
            match: re.Match[str],
            pin: str = version,
            reg: str = registry_name,
        ) -> str:
            inner = match.group(2)
            parts = [
                part.strip()
                for part in inner.split(",")
                if part.strip() and not part.strip().startswith("path")
            ]
            has_ver = any(p.startswith("version") for p in parts)
            if pin and has_ver:
                parts = [
                    f'version = "{pin}"' if p.startswith("version") else p
                    for p in parts
                ]
            elif pin:
                parts.insert(0, f'version = "{pin}"')
            if reg and not any(p.startswith("registry") for p in parts):
                parts.append(f'registry = "{reg}"')
            return f"{match.group(1)} {', '.join(parts)} {match.group(3)}"

        updated = pattern.sub(_rewrite, updated)
    if updated == original:
        return None
    manifest.write_text(updated, encoding="utf-8")
    return original


def _path_dependencies(crate_dir: Path) -> set[Path]:
    """The directories the crate in *crate_dir* depends on by ``path``."""
    try:
        data = parse_toml_text((crate_dir / "Cargo.toml").read_text("utf-8"))
    except (OSError, TOMLDecodeError):
        return set()
    targets = data.get("target")
    tables = [data, *(targets.values() if isinstance(targets, dict) else ())]
    return {
        (crate_dir / str(entry["path"])).resolve()
        for table in tables
        if isinstance(table, dict)
        for kind in _DEP_SECTIONS
        for entry in (table.get(kind) or {}).values()
        if isinstance(entry, dict) and "path" in entry
    }


def _drop_workspace_members(
    root_cargo: Path,
    excluded_dirs: set[Path],
    root: Path,
    *,
    built: Collection[Path] = (),
) -> str | None:
    """Temporarily drop *excluded_dirs* from ``root/Cargo.toml`` ``members``.

    A member that depends on a dropped crate by ``path`` is dropped with it,
    because it would bring the crate back beside the release's own copy and
    Cargo refuses two packages of one name and version. The crates of *built*
    stay: their manifests name the dropped crates by version already.
    """
    if not root_cargo.is_file():
        return None
    original = root_cargo.read_text("utf-8")
    try:
        data = parse_toml_text(original)
    except TOMLDecodeError:
        return None
    members = (data.get("workspace") or {}).get("members")
    if not isinstance(members, list):
        return None
    excluded_rels = {
        d.resolve().relative_to(root.resolve()).as_posix() for d in excluded_dirs
    }
    stays = {directory.resolve() for directory in built}
    reaches = {
        str(member): _path_dependencies(root / str(member))
        for member in members
        if (root / str(member)).resolve() not in stays
    }
    dropped = {(root / rel).resolve() for rel in excluded_rels}
    while found := {
        rel
        for rel, paths in reaches.items()
        if rel not in excluded_rels and paths & dropped
    }:
        excluded_rels |= found
        dropped |= {(root / rel).resolve() for rel in found}
    kept = [str(m) for m in members if str(m) not in excluded_rels]
    if len(kept) == len(members):
        return None
    items = "".join(f'    "{m}",\n' for m in kept)
    replacement = f"members = [\n{items}]" if kept else "members = []"
    updated = re.sub(
        r"^members[ \t]*=[ \t]*\[[^\]]*\]",
        replacement,
        original,
        count=1,
        flags=re.M,
    )
    if updated == original:
        return None
    root_cargo.write_text(updated, encoding="utf-8")
    return original


def _unpack_crate(crate_archive: Path, dest_dir: Path) -> Path:
    """Extract a ``.crate`` tarball safely into *dest_dir*; return unpacked dir."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(crate_archive, "r:gz") as tar:
        tar.extractall(dest_dir, filter="data")
    dirs = sorted(
        (d for d in dest_dir.iterdir() if d.is_dir() and (d / "Cargo.toml").is_file()),
        key=lambda p: p.as_posix(),
    )
    if not dirs:
        fail(f"crate archive {crate_archive} contains no Cargo.toml")
    return dirs[0]


def _write_cargo_home_overlay(
    cargo_home: Path,
    *,
    patched_crates: Mapping[str, Path],
    registries: list[dict[str, str]],
    registry_name: str,
) -> None:
    """Write a temporary ``CARGO_HOME/config.toml`` for wave ``.crate`` & registry."""
    lines: list[str] = []
    if patched_crates:
        patch_section = (
            f'[patch."{registry_name}"]' if registry_name else "[patch.crates-io]"
        )
        lines.append(f"{patch_section}\n")
        for crate, unpacked in sorted(patched_crates.items()):
            lines.append(f'{crate} = {{ path = "{unpacked.as_posix()}" }}\n')
        lines.append("\n")
    for idx, reg in enumerate(registries):
        url = reg["url"]
        if url.startswith("local-registry://") or Path(url).is_dir():
            local_dir = Path(url.removeprefix("local-registry://")).resolve()
            if idx == 0:
                lines.append('[source.crates-io]\nreplace-with = "livery-local"\n')
                lines.append(
                    "[source.livery-local]\n"
                    f'local-registry = "{local_dir.as_posix()}"\n'
                )
        else:
            name = registry_name or "livery"
            index_url = (
                url
                if url.startswith(("sparse+", "http://", "https://"))
                else f"sparse+{url}"
            )
            if not index_url.startswith("sparse+") and index_url.startswith(
                ("http://", "https://")
            ):
                index_url = f"sparse+{index_url}"
            if index_url.startswith("sparse+") and not index_url.endswith("/"):
                index_url = f"{index_url}/"
            if idx == 0:
                lines.append(f'[registries.{name}]\nindex = "{index_url}"\n')
    cargo_home.mkdir(parents=True, exist_ok=True)
    if lines:
        (cargo_home / "config.toml").write_text("".join(lines), encoding="utf-8")


def _link_cargo_caches(overlay_cargo_home: Path) -> tuple[Path, ...]:
    """Symlink host Cargo ``registry`` and ``git`` caches into *overlay_cargo_home*."""
    base = Path(os.environ.get("CARGO_HOME") or (Path.home() / ".cargo"))
    linked_sources: list[Path] = []
    for sub in ("registry", "git"):
        src = base / sub
        dst = overlay_cargo_home / sub
        if src.is_dir() and not dst.exists():
            dst.symlink_to(src, target_is_directory=True)
            linked_sources.append(src.resolve())
    return tuple(linked_sources)


def _workspace_lints_toml(root_cargo: Path) -> str:
    """Render ``[workspace.lints.*]`` from *root_cargo* as ``[lints.*]``."""
    if not root_cargo.is_file():
        return ""
    text = root_cargo.read_text("utf-8")
    headers = list(_HEADER_RE.finditer(text))
    blocks: list[str] = []
    for idx, hdr in enumerate(headers):
        name = hdr.group(1).strip()
        if not name.startswith("workspace.lints."):
            continue
        end = headers[idx + 1].start() if idx + 1 < len(headers) else len(text)
        body_lines = [
            line
            for line in text[hdr.end() : end].splitlines()
            if not line.lstrip().startswith("# -- workshop:")
        ]
        body = "\n".join(body_lines).strip()
        blocks.append(f"[{name.removeprefix('workspace.')}]\n{body}\n")
    return "\n".join(blocks)


def _inline_workspace_lints(manifest: Path, root_cargo: Path) -> str | None:
    """Replace ``[lints] workspace = true`` in *manifest* with ``[lints.*]``."""
    original = manifest.read_text("utf-8")
    try:
        data = parse_toml_text(original)
    except TOMLDecodeError:
        return None
    lints = data.get("lints")
    if not (isinstance(lints, dict) and lints.get("workspace") is True):
        return None
    rendered = _workspace_lints_toml(root_cargo)
    headers = list(_HEADER_RE.finditer(original))
    for idx, hdr in enumerate(headers):
        if hdr.group(1).strip() == "lints":
            end = headers[idx + 1].start() if idx + 1 < len(headers) else len(original)
            suffix = "\n" if rendered and end < len(original) else ""
            updated = original[: hdr.start()] + rendered + suffix + original[end:]
            manifest.write_text(updated, encoding="utf-8")
            return original
    return None


@contextmanager
def cargo_paths_aside(
    package: Any,
    root: Path,
    *,
    pinned_floors: Mapping[str, str] | None = None,
    wave_crates: Mapping[str, Path] | None = None,
    standalone: bool = False,
) -> Generator[CargoOverlay]:
    """Set ``publish = true`` workspace Cargo ``path`` deps aside for release."""
    pkg = _ci.as_package_shim(package, root)
    saved_files: dict[Path, str] = {}
    lock_file = root / "Cargo.lock"
    saved_lock: bytes | None = None
    has_lock = False
    try:
        own_manifest = pkg.directory / "Cargo.toml"
        if standalone and own_manifest.is_file():
            prev_lints = _inline_workspace_lints(own_manifest, root / "Cargo.toml")
            if prev_lints is not None:
                saved_files.setdefault(own_manifest, prev_lints)

        siblings = _sibling_deps(root, pkg)
        pub_deps = [dep for dep in siblings if dep.publishable]
        if not pub_deps:
            yield CargoOverlay(env={})
            return

        floors = dict(pinned_floors or {})
        explicit_waves = dict(wave_crates or {})
        crate_versions: dict[str, str] = {}
        patched_sources: dict[str, Path] = {}
        for dep in pub_deps:
            if dep.crate_name in floors:
                crate_versions[dep.crate_name] = f"={floors[dep.crate_name]}"
                continue
            crate_versions[dep.crate_name] = dep.floor
            if dep.crate_name in explicit_waves:
                patched_sources[dep.crate_name] = explicit_waves[dep.crate_name]
                continue
            dist_dir = dep.package.directory / "dist"
            if dist_dir.is_dir():
                built_crates = sorted(
                    dist_dir.glob(f"{dep.crate_name}-*.crate"),
                    key=lambda p: p.as_posix(),
                )
                if built_crates:
                    patched_sources[dep.crate_name] = built_crates[-1]

        need_registry = any(dep.crate_name not in patched_sources for dep in pub_deps)
        registries = cargo_registries(root) if need_registry else []
        use_named_reg = ""
        if registries:
            first_url = registries[0]["url"]
            if (
                not first_url.startswith("local-registry://")
                and not Path(first_url).is_dir()
                and "crates.io" not in first_url
            ):
                use_named_reg = "livery"

        has_lock = True
        saved_lock = lock_file.read_bytes() if lock_file.is_file() else None
        manifest_dirs = [
            pkg.directory,
            *(d.crate_dir for d in siblings if not d.publishable),
        ]
        for crate_dir in manifest_dirs:
            manifest = crate_dir / "Cargo.toml"
            prev = _strip_path_from_manifest(
                manifest, crate_versions, registry_name=use_named_reg
            )
            if prev is not None:
                saved_files.setdefault(manifest, prev)
        root_cargo = root / "Cargo.toml"
        if root_cargo.is_file():
            orig_root = root_cargo.read_text("utf-8")
            _strip_path_from_manifest(
                root_cargo, crate_versions, registry_name=use_named_reg
            )
            _drop_workspace_members(
                root_cargo,
                {d.crate_dir for d in pub_deps},
                root,
                built=manifest_dirs,
            )
            if root_cargo.read_text("utf-8") != orig_root:
                saved_files.setdefault(root_cargo, orig_root)

        with tempfile.TemporaryDirectory(prefix="livery-maturin-aside-") as tmp_dir:
            scratch = Path(tmp_dir)
            unpacked_crates: dict[str, Path] = {}
            for crate, archive in patched_sources.items():
                unpacked_crates[crate] = _unpack_crate(archive, scratch / crate)
            overlay_cargo_home = scratch / "cargo-home"
            _write_cargo_home_overlay(
                overlay_cargo_home,
                patched_crates=unpacked_crates,
                registries=registries,
                registry_name=use_named_reg,
            )
            cache_mounts = _link_cargo_caches(overlay_cargo_home)
            env_out: dict[str, str] = {"CARGO_HOME": str(overlay_cargo_home)}
            if use_named_reg and registries and registries[0]["token"]:
                env_out["CARGO_REGISTRIES_LIVERY_TOKEN"] = registries[0]["token"]
            mounts: list[Path] = [scratch, *cache_mounts]
            for reg in registries:
                u = reg["url"]
                local_cand = Path(u.removeprefix("local-registry://"))
                if local_cand.is_dir():
                    mounts.append(local_cand.resolve())
            yield CargoOverlay(env=env_out, mounts=tuple(mounts))
    finally:
        for path, text in saved_files.items():
            path.write_text(text, encoding="utf-8")
        if has_lock:
            if saved_lock is not None:
                lock_file.write_bytes(saved_lock)
            elif lock_file.is_file():
                lock_file.unlink()
