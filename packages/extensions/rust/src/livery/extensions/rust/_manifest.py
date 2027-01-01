"""Cargo manifest queries, caret sibling ``RequirementWriter``, and executables."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import livery.footman as footman
from livery.extensions.rust._toolchain import (
    _resolve_rust_tool,
    rust_env,
    rust_toolchain_env,
)
from livery.footman import fail
from livery.workshop_sdk import (
    ManifestEdge,
    Package,
    RequirementWriter,
    StepInput,
    TOMLDecodeError,
    UnitResult,
    extension_set,
    is_sparse_checkout,
    open_toml,
    parse_toml_text,
    raw_packages,
    sparse_head_blobs,
    step_package,
    step_reads,
    within_semver_caret,
    workspace_dir,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

EXTENSION = "rust"
_HEADER_RE = re.compile(r"^\[([^\]]+)\]\s*$", flags=re.M)


def _read_cargo_toml(root: Path, directory: Path) -> dict[str, Any]:
    """Read *directory*'s ``Cargo.toml`` from disk or ``HEAD`` in a sparse cone."""
    manifest = directory / "Cargo.toml"
    if manifest.is_file():
        try:
            return open_toml(manifest).to_dict()
        except (OSError, TOMLDecodeError, UnicodeDecodeError):
            return {}
    if (root / "workshop.toml").is_file() and is_sparse_checkout(root):
        rel = directory.relative_to(root).as_posix()
        blobs = sparse_head_blobs(root, roots=(rel,), filenames=("Cargo.toml",))
        raw = blobs.get(f"{rel}/Cargo.toml")
        if raw is not None:
            try:
                return parse_toml_text(raw.decode("utf-8", errors="replace"))
            except TOMLDecodeError:
                return {}
    return {}


def primary_cargo_dir(package: Package) -> Path | None:
    """Return *package*'s primary crate directory (root or single ``crates/*``)."""
    if (package.directory / "Cargo.toml").is_file():
        return package.directory
    crates_dir = package.directory / "crates"
    if crates_dir.is_dir():
        candidates = sorted(
            (
                child
                for child in crates_dir.iterdir()
                if child.is_dir() and (child / "Cargo.toml").is_file()
            ),
            key=lambda p: p.as_posix(),
        )
        if candidates:
            return candidates[0]
    if (package.root / "workshop.toml").is_file() and is_sparse_checkout(package.root):
        blobs = sparse_head_blobs(
            package.root, roots=(package.path,), filenames=("Cargo.toml",)
        )
        if f"{package.path}/Cargo.toml" in blobs:
            return package.directory
        prefix = f"{package.path}/crates/"
        sub_crates = sorted(
            path.removesuffix("/Cargo.toml")
            for path in blobs
            if path.startswith(prefix) and path.endswith("/Cargo.toml")
        )
        if sub_crates:
            return package.root / sub_crates[0]
    return None


_DOCTEST_CRATE_TYPES: frozenset[str] = frozenset({"lib", "rlib", "dylib", "proc-macro"})


def _dir_has_lib_target(root: Path, crate_dir: Path) -> bool:
    """Return whether *crate_dir* exposes a doctest-capable Cargo ``lib`` target."""
    data = _read_cargo_toml(root, crate_dir)
    if not data:
        return False
    lib_tbl = data.get("lib")
    if isinstance(lib_tbl, dict):
        if lib_tbl.get("doctest") is False:
            return False
        crate_types = lib_tbl.get("crate-type")
        if isinstance(crate_types, list):
            return any(str(item) in _DOCTEST_CRATE_TYPES for item in crate_types)
        return True
    pkg_tbl = data.get("package")
    autolib = (
        pkg_tbl.get("autolib", True) is not False if isinstance(pkg_tbl, dict) else True
    )
    return autolib and (crate_dir / "src" / "lib.rs").is_file()


def has_lib_target(package: Package) -> bool:
    """Return whether any Cargo crate owned by *package* exposes a library target.

    A crate exposes a library target when its ``Cargo.toml`` defines a
    ``[lib]`` table, or when ``src/lib.rs`` exists and ``[package] autolib``
    is not ``false``. Binary-only crates with only ``src/main.rs`` return
    ``False`` so doctest runners skip ``cargo test --doc``.
    """
    candidates: list[Path] = []
    if (package.directory / "Cargo.toml").is_file():
        candidates.append(package.directory)
    crates_dir = package.directory / "crates"
    if crates_dir.is_dir():
        for child in sorted(crates_dir.iterdir(), key=lambda p: p.as_posix()):
            if child.is_dir() and (child / "Cargo.toml").is_file():
                candidates.append(child)
    if not candidates:
        primary = primary_cargo_dir(package)
        if primary is not None:
            candidates.append(primary)
    return any(_dir_has_lib_target(package.root, crate_dir) for crate_dir in candidates)


def crate_name_of(package: Package) -> str:
    """Return *package*'s Cargo ``[package] name``, falling back to ``package.name``."""
    crate_dir = primary_cargo_dir(package)
    if crate_dir is None:
        return package.name
    pkg_tbl = _read_cargo_toml(package.root, crate_dir).get("package")
    if isinstance(pkg_tbl, dict) and isinstance(raw_name := pkg_tbl.get("name"), str):
        return raw_name
    return package.name


def crate_names_of(package: Package) -> tuple[str, ...]:
    """Return all Cargo ``[package] name`` values owned by *package*."""
    found: list[str] = []
    crates_dir = package.directory / "crates"
    if crates_dir.is_dir():
        if (package.directory / "Cargo.toml").is_file():
            pkg_tbl = _read_cargo_toml(package.root, package.directory).get("package")
            if isinstance(pkg_tbl, dict) and isinstance(
                raw := pkg_tbl.get("name"), str
            ):
                found.append(raw)
            else:
                found.append(package.name)
        for child in sorted(crates_dir.iterdir(), key=lambda p: p.as_posix()):
            if child.is_dir() and (child / "Cargo.toml").is_file():
                pkg_tbl = _read_cargo_toml(package.root, child).get("package")
                if isinstance(pkg_tbl, dict) and isinstance(
                    raw := pkg_tbl.get("name"), str
                ):
                    found.append(raw)
                else:
                    found.append(child.name)
    if not found:
        found.append(crate_name_of(package))
    return tuple(dict.fromkeys(found))


def current_version(package: Package) -> str:
    """The version declared in *package*'s ``Cargo.toml`` (or ``""``).

    Yields to ``python`` (returning ``""``) when *package* holds the
    Python distribution extension (for example ``maturin`` packages whose
    single package version lives in ``pyproject.toml``).
    """
    if "python" in extension_set(package):
        return ""
    crate_dir = primary_cargo_dir(package)
    if crate_dir is None:
        return ""
    data = _read_cargo_toml(package.root, crate_dir)
    pkg_tbl = data.get("package")
    if not isinstance(pkg_tbl, dict):
        return ""
    ver = pkg_tbl.get("version")
    if isinstance(ver, str):
        return ver
    if isinstance(ver, dict) and ver.get("workspace") is True:
        root_data = _read_cargo_toml(package.root, package.root)
        ws_pkg = (root_data.get("workspace") or {}).get("package")
        if isinstance(ws_pkg, dict) and isinstance(
            ws_ver := ws_pkg.get("version"), str
        ):
            return ws_ver
    return ""


def version_files(package: Package) -> tuple[Path, ...]:
    """Return every ``Cargo.toml`` inside *package* carrying its version or floors."""
    found: list[Path] = []
    top = package.directory / "Cargo.toml"
    if top.is_file():
        found.append(top)
    crates_dir = package.directory / "crates"
    if crates_dir.is_dir():
        for child in sorted(crates_dir.iterdir(), key=lambda p: p.as_posix()):
            manifest = child / "Cargo.toml"
            if child.is_dir() and manifest.is_file():
                found.append(manifest)
    return tuple(found)


def executables(package: Package) -> tuple[str, ...]:
    """Return binary target names declared or auto-discovered in *package*."""
    crate_dir = primary_cargo_dir(package)
    if crate_dir is None:
        return ()
    data = _read_cargo_toml(package.root, crate_dir)
    pkg_tbl = data.get("package")
    if not isinstance(pkg_tbl, dict):
        return ()
    pkg_name = str(pkg_tbl.get("name") or package.name)
    autobins = pkg_tbl.get("autobins", True) is not False
    names: list[str] = []
    bins = data.get("bin")
    if isinstance(bins, list):
        for item in bins:
            if isinstance(item, dict) and isinstance(bin_name := item.get("name"), str):
                names.append(bin_name)
    if autobins:
        if (crate_dir / "src" / "main.rs").is_file() and pkg_name not in names:
            names.append(pkg_name)
        bin_dir = crate_dir / "src" / "bin"
        if bin_dir.is_dir():
            for entry in sorted(bin_dir.iterdir(), key=lambda p: p.as_posix()):
                if entry.is_file() and entry.suffix == ".rs":
                    stem = entry.stem
                    if stem not in names:
                        names.append(stem)
                elif (
                    entry.is_dir()
                    and (entry / "main.rs").is_file()
                    and entry.name not in names
                ):
                    names.append(entry.name)
    return tuple(names)


def _sibling_maps(root: Path) -> tuple[dict[Path, Package], dict[str, Package]]:
    """Return ``(by_resolved_dir, by_crate_name)`` across workspace packages."""
    if not (root / "workshop.toml").is_file():
        return {}, {}
    by_dir: dict[Path, Package] = {}
    by_crate: dict[str, Package] = {}
    for sib in raw_packages(root):
        by_dir[sib.directory.resolve()] = sib
        if EXTENSION in extension_set(sib):
            for cdir in _package_crate_dirs(root, sib):
                by_dir[cdir.resolve()] = sib
                pkg_tbl = _read_cargo_toml(root, cdir).get("package")
                if isinstance(pkg_tbl, dict) and isinstance(
                    cname := pkg_tbl.get("name"), str
                ):
                    by_crate[cname] = sib
            by_crate.setdefault(crate_name_of(sib), sib)
    return by_dir, by_crate


def _package_crate_dirs(root: Path, package: Package) -> list[Path]:
    """Return all crate directories owned by *package* (root and ``crates/*``)."""
    dirs: list[Path] = []
    if (package.directory / "Cargo.toml").is_file():
        dirs.append(package.directory)
    crates_dir = package.directory / "crates"
    if crates_dir.is_dir():
        for child in sorted(crates_dir.iterdir(), key=lambda p: p.as_posix()):
            if child.is_dir() and (child / "Cargo.toml").is_file():
                dirs.append(child)
    if not dirs and (root / "workshop.toml").is_file() and is_sparse_checkout(root):
        primary = primary_cargo_dir(package)
        if primary is not None:
            dirs.append(primary)
    return dirs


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


def _collect_requirements(
    package: Package, sections: tuple[str, ...]
) -> dict[str, str]:
    crate_dir = primary_cargo_dir(package)
    if crate_dir is None:
        return {}
    data = _read_cargo_toml(package.root, crate_dir)
    root_ws_deps: Mapping[str, Any] = {}
    if (package.root / "Cargo.toml").is_file():
        root_data = _read_cargo_toml(package.root, package.root)
        raw_ws_deps = (root_data.get("workspace") or {}).get("dependencies")
        if isinstance(raw_ws_deps, dict):
            root_ws_deps = raw_ws_deps
    by_dir, by_crate = _sibling_maps(package.root)
    own_root = package.directory.resolve()
    out: dict[str, str] = {}
    for tbl in _extract_dep_tables(data, sections):
        for raw_key, spec in tbl.items():
            resolved_spec = spec
            if (
                isinstance(spec, dict)
                and spec.get("workspace") is True
                and raw_key in root_ws_deps
            ):
                ws_entry = root_ws_deps[raw_key]
                if isinstance(ws_entry, str):
                    resolved_spec = {"version": ws_entry}
                elif isinstance(ws_entry, dict):
                    resolved_spec = {
                        **ws_entry,
                        **{k: v for k, v in spec.items() if k != "workspace"},
                    }
            if isinstance(resolved_spec, str):
                key = by_crate[raw_key].name if raw_key in by_crate else raw_key
                out[key] = resolved_spec
                continue
            if not isinstance(resolved_spec, dict):
                continue
            crate_name = str(resolved_spec.get("package") or raw_key)
            version_str = str(resolved_spec.get("version") or "")
            raw_path = resolved_spec.get("path")
            if isinstance(raw_path, str) and raw_path.strip():
                target_dir = (crate_dir / raw_path).resolve()
                if target_dir == own_root or own_root in target_dir.parents:
                    continue
                sib = by_dir.get(target_dir)
                if sib is None:
                    out[f"__undeclared_path__:{raw_path}"] = version_str
                else:
                    out[sib.name] = version_str
                continue
            key = by_crate[crate_name].name if crate_name in by_crate else crate_name
            out[key] = version_str
    return out


def _undeclared_dev_path_requirements(package: Package) -> dict[str, str]:
    """Return ``path`` entries in ``[dev-dependencies]`` outside workspace packages."""
    crate_dir = primary_cargo_dir(package)
    if crate_dir is None:
        return {}
    data = _read_cargo_toml(package.root, crate_dir)
    by_dir, _by_crate = _sibling_maps(package.root)
    own_root = package.directory.resolve()
    out: dict[str, str] = {}
    for tbl in _extract_dep_tables(data, ("dev-dependencies",)):
        for spec in tbl.values():
            if not isinstance(spec, dict):
                continue
            raw_path = spec.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            target_dir = (crate_dir / raw_path).resolve()
            if target_dir == own_root or own_root in target_dir.parents:
                continue
            version_str = str(spec.get("version") or "")
            if target_dir not in by_dir:
                out[f"__undeclared_path__:{raw_path}"] = version_str
    return out


def _cargo_floor(version_spec: str) -> str:
    """Extract a clean SemVer floor from a Cargo version constraint string."""
    match = re.search(r"(\d+(?:\.\d+)*)", version_spec)
    return match.group(1) if match else ""


def manifest_edges(package: Package) -> tuple[ManifestEdge, ...]:
    """Extract sibling edges from all ``Cargo.toml`` files owned by *package*."""
    crate_dirs = _package_crate_dirs(package.root, package)
    if not crate_dirs:
        return ()
    root_ws_deps: Mapping[str, Any] = {}
    if (package.root / "Cargo.toml").is_file():
        root_data = _read_cargo_toml(package.root, package.root)
        raw_ws_deps = (root_data.get("workspace") or {}).get("dependencies")
        if isinstance(raw_ws_deps, dict):
            root_ws_deps = raw_ws_deps
    by_dir, by_crate = _sibling_maps(package.root)
    own_root = package.directory.resolve()
    section_kinds = (
        ("dependencies", "runtime"),
        ("build-dependencies", "build"),
        ("dev-dependencies", "test"),
    )
    edges: list[ManifestEdge] = []
    seen: set[tuple[str, str, str]] = set()
    for crate_dir in crate_dirs:
        data = _read_cargo_toml(package.root, crate_dir)
        for sec, kind in section_kinds:
            for tbl in _extract_dep_tables(data, (sec,)):
                for raw_key, spec in tbl.items():
                    resolved_spec = spec
                    if (
                        isinstance(spec, dict)
                        and spec.get("workspace") is True
                        and raw_key in root_ws_deps
                    ):
                        ws_entry = root_ws_deps[raw_key]
                        if isinstance(ws_entry, str):
                            resolved_spec = {"version": ws_entry}
                        elif isinstance(ws_entry, dict):
                            resolved_spec = {
                                **ws_entry,
                                **{k: v for k, v in spec.items() if k != "workspace"},
                            }
                    sib: Package | None = None
                    version_str = ""
                    if isinstance(resolved_spec, str):
                        sib = by_crate.get(raw_key)
                        version_str = resolved_spec
                    elif isinstance(resolved_spec, dict):
                        crate_name = str(resolved_spec.get("package") or raw_key)
                        version_str = str(resolved_spec.get("version") or "")
                        raw_path = resolved_spec.get("path")
                        if isinstance(raw_path, str) and raw_path.strip():
                            target_dir = (crate_dir / raw_path).resolve()
                            if target_dir == own_root or own_root in target_dir.parents:
                                continue
                            sib = by_dir.get(target_dir)
                        else:
                            sib = by_crate.get(crate_name)
                    if sib is None or sib.path == package.path:
                        continue
                    floor = _cargo_floor(version_str)
                    key = (sib.path, kind, floor)
                    if key not in seen:
                        seen.add(key)
                        edges.append(
                            ManifestEdge(target=sib.path, kind=kind, floor=floor)
                        )
    return tuple(edges)


def requirements(package: Package) -> Mapping[str, str]:
    """Return *package*'s runtime and build dependencies from ``Cargo.toml``."""
    collected = _collect_requirements(package, ("dependencies", "build-dependencies"))
    for key, val in _undeclared_dev_path_requirements(package).items():
        collected.setdefault(key, val)
    return collected


def test_requirements(package: Package) -> Mapping[str, str]:
    """Return *package*'s ``[dev-dependencies]`` from ``Cargo.toml``."""
    return _collect_requirements(package, ("dev-dependencies",))


def _write_cargo_dependency(
    package: Package,
    dependency: Package,
    floor: str,
    *,
    section: str,
) -> list[str] | None:
    if EXTENSION not in extension_set(dependency):
        return None
    dep_dir = primary_cargo_dir(dependency)
    if dep_dir is None:
        return None
    own_dir = primary_cargo_dir(package)
    if own_dir is None:
        fail(
            f"{package.path}: has no Cargo.toml to declare dependency {dependency.name}"
        )
    manifest = own_dir / "Cargo.toml"
    dep_crate = crate_name_of(dependency)
    rel_path = os.path.relpath(dep_dir, own_dir).replace("\\", "/")
    fields = [f'path = "{rel_path}"']
    if floor:
        fields.append(f'version = "{floor}"')
    wanted_line = f"{dep_crate} = {{ {', '.join(fields)} }}"

    text = manifest.read_text("utf-8")
    headers = list(_HEADER_RE.finditer(text))
    sec_match = next((m for m in headers if m.group(1).strip() == section), None)
    rel_manifest = manifest.relative_to(package.directory).as_posix()
    if sec_match is None:
        updated = text.rstrip("\n") + f"\n\n[{section}]\n{wanted_line}\n"
        manifest.write_text(updated, encoding="utf-8")
        return [rel_manifest]

    sec_idx = headers.index(sec_match)
    body_start = sec_match.end()
    body_end = headers[sec_idx + 1].start() if sec_idx + 1 < len(headers) else len(text)
    body = text[body_start:body_end]
    key_re = re.compile(
        rf"^[ \t]*{re.escape(dep_crate)}[ \t]*=[^\n]*$",
        flags=re.M,
    )
    existing = key_re.search(body)
    if existing is not None:
        if existing.group(0).strip() == wanted_line:
            return []
        new_body = body[: existing.start()] + wanted_line + body[existing.end() :]
    else:
        stripped = body.rstrip("\n")
        tail = body[len(stripped) :] if stripped else "\n"
        prefix = f"{stripped}\n" if stripped else "\n"
        new_body = f"{prefix}{wanted_line}{tail}"
    updated = text[:body_start] + new_body + text[body_end:]
    manifest.write_text(updated, encoding="utf-8")
    return [rel_manifest]


def declare_requirement(
    package: Package, dependency: Package, floor: str
) -> list[str] | None:
    """Write a sibling Rust crate into ``[dependencies]`` with SemVer caret *floor*."""
    return _write_cargo_dependency(package, dependency, floor, section="dependencies")


def declare_test_requirement(
    package: Package, dependency: Package, floor: str
) -> list[str] | None:
    """Write a sibling crate into ``[dev-dependencies]`` with SemVer caret *floor*."""
    return _write_cargo_dependency(
        package, dependency, floor, section="dev-dependencies"
    )


def raise_floors(package: Package, floors: Mapping[str, str]) -> list[str]:
    """Raise existing Cargo dependency floors on co-released Rust siblings.

    Updates matching entries under ``[dependencies]`` and
    ``[build-dependencies]`` when a floor version is already present (or
    when the dependency is publishable), leaving unversioned local ``path``
    declarations untouched. Returns changed manifest paths relative to
    *package*'s directory.
    """
    if not floors:
        return []
    own_dir = primary_cargo_dir(package)
    if own_dir is None:
        return []
    manifest = own_dir / "Cargo.toml"
    if not manifest.is_file():
        return []
    by_path = {member.path: member for member in raw_packages(package.root)}
    text = original = manifest.read_text("utf-8")
    for dep_path, version in floors.items():
        if dep_path == package.path or not version:
            continue
        dep = by_path.get(dep_path)
        if dep is None or EXTENSION not in extension_set(dep):
            continue
        dep_crate = crate_name_of(dep)
        pattern = (
            rf"(^[ \t]*{re.escape(dep_crate)}[ \t]*=[ \t]*\{{[^\n}}]*?"
            r'\bversion[ \t]*=[ \t]*")[^"]*(")'
        )
        text = re.sub(
            pattern,
            rf"\g<1>{version}\g<2>",
            text,
            flags=re.M,
        )
        text = re.sub(
            rf'(^[ \t]*{re.escape(dep_crate)}[ \t]*=[ \t]*")[^"]*(")',
            rf"\g<1>{version}\g<2>",
            text,
            flags=re.M,
        )
    if text == original:
        return []
    manifest.write_text(text, encoding="utf-8")
    return [manifest.relative_to(package.directory).as_posix()]


def requirement_writers(package: Package) -> tuple[RequirementWriter, ...]:
    """Return the ``Cargo.toml`` runtime sibling requirement writer."""
    del package
    return (declare_requirement,)


def test_requirement_writers(package: Package) -> tuple[RequirementWriter, ...]:
    """Return the ``Cargo.toml`` ``[dev-dependencies]`` sibling requirement writer."""
    del package
    return (declare_test_requirement,)


def run_executable(
    package: Package, root: Path, name: str, arguments: tuple[str, ...]
) -> int:
    """Start Cargo binary *name* of *package* with *arguments* and return exit code."""
    allowed = executables(package)
    if name not in allowed:
        listed = ", ".join(allowed) or "none"
        fail(
            f"{package.path}: unknown Rust binary {name!r}; declared binaries: {listed}"
        )
    cargo = _resolve_rust_tool(root, "cargo")
    crate_name = crate_name_of(package)
    cmd = [
        str(cargo),
        "run",
        "--locked",
        "-p",
        crate_name,
        "--bin",
        name,
        *(("--", *arguments) if arguments else ()),
    ]
    res = footman.run(
        cmd,
        cwd=root,
        env=rust_env(root, packages=(package,)),
        capture=False,
        nofail=True,
    )
    return res.code


def run_step(step: StepInput) -> UnitResult:
    """Workshop ``run.rust`` phase entry point."""
    code = run_executable(
        step_package(step),
        workspace_dir(),
        str(step_reads(step, "executable")),
        tuple(step.config["arguments"]),
    )
    return UnitResult(unit=step.target, status="ok", reads={"exit_code": code})


def _replace_package_version(text: str, version: str, manifest: Path) -> str:
    """Update ``[package] version = "..."`` in *text* without touching dependencies."""
    headers = list(_HEADER_RE.finditer(text))
    pkg_hdr = next((m for m in headers if m.group(1).strip() == "package"), None)
    if pkg_hdr is None:
        fail(f"{manifest}: missing [package] table to stamp version")
    idx = headers.index(pkg_hdr)
    body_start = pkg_hdr.end()
    body_end = headers[idx + 1].start() if idx + 1 < len(headers) else len(text)
    body = text[body_start:body_end]
    new_body, count = re.subn(
        r'^([ \t]*version[ \t]*=[ \t]*")[^"]*(")',
        rf"\g<1>{version}\g<2>",
        body,
        count=1,
        flags=re.M,
    )
    if count != 1:
        fail(f"{manifest}: [package] has no string version line to stamp")
    return text[:body_start] + new_body + text[body_end:]


def _raise_dep_floors_in_text(text: str, crate_floors: Mapping[str, str]) -> str:
    """Raise Cargo caret floors for *crate_floors* in dependency declarations."""
    if not crate_floors:
        return text
    headers = list(_HEADER_RE.finditer(text))
    dep_sections = ("dependencies", "dev-dependencies", "build-dependencies")
    out: list[str] = []
    pos = 0
    for idx, hdr in enumerate(headers):
        sec_name = hdr.group(1).strip()
        body_start = hdr.end()
        body_end = headers[idx + 1].start() if idx + 1 < len(headers) else len(text)
        body = text[body_start:body_end]
        out.append(text[pos:body_start])
        pos = body_end

        is_dep_table = sec_name in dep_sections or (
            sec_name.startswith("target.")
            and sec_name.rsplit(".", 1)[-1] in dep_sections
        )
        is_sub_table = any(
            sec_name.startswith(f"{s}.")
            or (sec_name.startswith("target.") and f".{s}." in sec_name)
            for s in dep_sections
        )
        if is_dep_table:
            for crate, ver in crate_floors.items():
                # 1. Inline table: crate = { ..., version = "0.1.0", ... }
                pat_inline = (
                    rf"^([ \t]*{re.escape(crate)}[ \t]*=[ \t]*"
                    rf'\{{[^\n]*?\bversion[ \t]*=[ \t]*")[^"]*(")'
                )
                body = re.sub(
                    pat_inline,
                    rf"\g<1>{ver}\g<2>",
                    body,
                    flags=re.M,
                )
                # 2. Renamed inline table: alias = { package = "...", version = "..." }
                pat_alias = (
                    rf"^([ \t]*[A-Za-z0-9_-]+[ \t]*=[ \t]*\{{[^\n]*?"
                    rf'\bpackage[ \t]*=[ \t]*"{re.escape(crate)}"[^\n]*?'
                    rf'\bversion[ \t]*=[ \t]*")[^"]*(")'
                )
                body = re.sub(
                    pat_alias,
                    rf"\g<1>{ver}\g<2>",
                    body,
                    flags=re.M,
                )
                # 3. Bare version string: crate = "0.1.0"
                body = re.sub(
                    rf'^([ \t]*{re.escape(crate)}[ \t]*=[ \t]*")[^"]*(")',
                    rf"\g<1>{ver}\g<2>",
                    body,
                    flags=re.M,
                )
        elif is_sub_table:
            sub_key = sec_name.rsplit(".", 1)[-1]
            pkg_match = re.search(
                r'^[ \t]*package[ \t]*=[ \t]*"([^"]+)"', body, flags=re.M
            )
            target_crate = pkg_match.group(1) if pkg_match else sub_key
            if target_crate in crate_floors:
                ver = crate_floors[target_crate]
                body = re.sub(
                    r'^([ \t]*version[ \t]*=[ \t]*")[^"]*(")',
                    rf"\g<1>{ver}\g<2>",
                    body,
                    count=1,
                    flags=re.M,
                )
        out.append(body)
    out.append(text[pos:])
    return "".join(out)


_DEP_TABLE_NAMES = ("dependencies", "dev-dependencies", "build-dependencies")


def _iter_dep_tables(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return top-level and ``[target.<expr>.<dep>]`` tables from parsed Cargo.toml."""
    tables: list[dict[str, Any]] = []
    for section in _DEP_TABLE_NAMES:
        tbl = data.get(section)
        if isinstance(tbl, dict):
            tables.append(tbl)
    targets = data.get("target")
    if isinstance(targets, dict):
        for target_tbl in targets.values():
            if not isinstance(target_tbl, dict):
                continue
            for section in _DEP_TABLE_NAMES:
                tbl = target_tbl.get(section)
                if isinstance(tbl, dict):
                    tables.append(tbl)
    return tables


def _workspace_cargo_manifests(root: Path) -> list[dict[str, Any]]:
    """Parse ``Cargo.toml`` files across workspace Rust members."""
    parsed: list[dict[str, Any]] = []
    for member in raw_packages(root):
        if EXTENSION not in extension_set(member):
            continue
        for manifest in version_files(member):
            try:
                data = open_toml(manifest).to_dict()
            except (OSError, TOMLDecodeError, UnicodeDecodeError):
                continue
            parsed.append(data)
    return parsed


def _workspace_has_pending_member_floor(root: Path) -> bool:
    """Return whether any Rust member's path dep floor exceeds a sibling's version."""
    parsed = _workspace_cargo_manifests(root)
    on_disk: dict[str, str] = {}
    for data in parsed:
        pkg = data.get("package")
        if not isinstance(pkg, dict):
            continue
        name = pkg.get("name")
        ver = pkg.get("version")
        if isinstance(name, str) and name and isinstance(ver, str) and ver:
            on_disk[name] = ver

    for data in parsed:
        for tbl in _iter_dep_tables(data):
            for key, spec in tbl.items():
                if not isinstance(spec, dict) or "path" not in spec:
                    continue
                raw_ver = spec.get("version")
                if not isinstance(raw_ver, str):
                    continue
                dep_name = str(spec.get("package") or key)
                if dep_name not in on_disk:
                    continue
                req_floor = raw_ver.strip().lstrip("^").strip()
                if req_floor and not within_semver_caret(on_disk[dep_name], req_floor):
                    return True
    return False


def _lagging_workspace_crates(root: Path, lock_path: Path) -> tuple[str, ...]:
    """Return workspace Cargo crate names whose ``Cargo.lock`` version lags disk."""
    try:
        data = open_toml(lock_path).to_dict()
    except (OSError, TOMLDecodeError, UnicodeDecodeError):
        return ()
    locked_local: dict[str, set[str]] = {}
    packages = data.get("package")
    if isinstance(packages, list):
        for pkg in packages:
            if not isinstance(pkg, dict) or "source" in pkg:
                continue
            name = pkg.get("name")
            ver = pkg.get("version")
            if isinstance(name, str) and isinstance(ver, str):
                locked_local.setdefault(name, set()).add(ver)
    if not locked_local:
        return ()

    lagging: list[str] = []
    for manifest_data in _workspace_cargo_manifests(root):
        pkg = manifest_data.get("package")
        if not isinstance(pkg, dict):
            continue
        name = pkg.get("name")
        ver = pkg.get("version")
        if (
            isinstance(name, str)
            and isinstance(ver, str)
            and name in locked_local
            and ver not in locked_local[name]
        ):
            lagging.append(name)
    return tuple(dict.fromkeys(lagging))


def _refresh_cargo_lock_after_stamp(package: Package) -> None:
    """Refresh workspace crate versions in ``Cargo.lock`` offline when present."""
    lock_path = package.root / "Cargo.lock"
    if not lock_path.is_file():
        return
    own_crates = crate_names_of(package)
    if not own_crates:
        return
    crates = tuple(
        dict.fromkeys(
            (*own_crates, *_lagging_workspace_crates(package.root, lock_path))
        )
    )
    cargo = _resolve_rust_tool(package.root, "cargo")
    env = rust_toolchain_env(package.root)
    args = [str(cargo), "update", "--offline", *(a for c in crates for a in ("-p", c))]
    res = footman.run(args, cwd=package.root, env=env, nofail=True, recorded=False)
    if res.code != 0:
        gen = footman.run(
            [str(cargo), "generate-lockfile", "--offline"],
            cwd=package.root,
            env=env,
            nofail=True,
            recorded=False,
        )
        if gen.code != 0:
            detail = (
                gen.stderr or gen.stdout or res.stderr or res.stdout or ""
            ).strip()
            if (
                "failed to select a version for the requirement" in detail
                and _workspace_has_pending_member_floor(package.root)
            ):
                return
            fail(f"cargo lock update after stamping {package.path} failed:\n{detail}")


def stamp(
    package: Package,
    version: str,
    floors: Mapping[str, str] | None = None,
) -> list[str]:
    """Stamp *version* into ``Cargo.toml`` files and raise sibling floors."""
    manifests = version_files(package)
    if not manifests:
        fail(f"{package.path}: has no Cargo.toml to stamp version {version!r}")

    active_floors = floors or {}
    crate_floors: dict[str, str] = {}
    if active_floors:
        for member in raw_packages(package.root):
            if (
                member.path in active_floors
                and member.path != package.path
                and EXTENSION in extension_set(member)
            ):
                crate_floors[crate_name_of(member)] = active_floors[member.path]

    changed: list[str] = []
    version_changed = False
    for manifest in manifests:
        original = manifest.read_text("utf-8")
        with_version = _replace_package_version(original, version, manifest)
        if with_version != original:
            version_changed = True
        updated = _raise_dep_floors_in_text(with_version, crate_floors)
        if updated != original:
            manifest.write_text(updated, encoding="utf-8")
            changed.append(manifest.relative_to(package.directory).as_posix())

    if version_changed:
        _refresh_cargo_lock_after_stamp(package)
    return changed
