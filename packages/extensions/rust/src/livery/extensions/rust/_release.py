"""Isolated Cargo packaging (``build.rust``) and prove (``test.rust``)."""

from __future__ import annotations

import json
import shutil
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import livery.footman as footman
from livery import git
from livery.extensions.rust import _answers, _manifest
from livery.extensions.rust._cargo_registry import (
    CargoSparseRegistry,
    download_from_sparse_registry,
    is_crates_io_url,
    lowest_matching_version,
    restore_from_releases,
)
from livery.extensions.rust._toolchain import _resolve_rust_tool, rust_env
from livery.extensions.rust._workspace import _committed_cargo_registries
from livery.footman import fail
from livery.forge import ForgeError
from livery.workshop_sdk import open_toml, parse_toml_text

if TYPE_CHECKING:
    from livery.workshop_sdk import Package

RESOLUTIONS: tuple[str, ...] = ("floor", "latest", "head")
_DEP_SECTIONS: tuple[tuple[str, str], ...] = (
    ("dependencies", "normal"),
    ("build-dependencies", "build"),
    ("dev-dependencies", "dev"),
)


def _run_cargo(
    root: Path, cwd: Path, args: Sequence[str], *, env: Mapping[str, str] | None = None
) -> footman.Result:
    cargo = _resolve_rust_tool(root, "cargo")
    merged_env = dict(rust_env(root))
    if env:
        merged_env.update(env)
    return footman.run(
        [str(cargo), *args],
        cwd=cwd,
        env=merged_env,
        nofail=True,
        recorded=False,
    )


def _target_directory(root: Path, env: Mapping[str, str]) -> Path:
    cargo = _resolve_rust_tool(root, "cargo")
    res = footman.run(
        [str(cargo), "metadata", "--no-deps", "--locked", "--format-version=1"],
        cwd=root,
        env=dict(env),
        nofail=True,
        recorded=False,
    )
    if res.code == 0 and res.stdout.strip():
        try:
            data = json.loads(res.stdout)
            raw_dir = data.get("target_directory")
            if isinstance(raw_dir, str) and raw_dir:
                return Path(raw_dir)
        except ValueError:
            pass
    explicit = env.get("CARGO_TARGET_DIR", "").strip()
    return Path(explicit) if explicit else (root / "target")


def _only_stamp_files_dirty(root: Path, package: Package) -> bool:
    """True when *package*'s edits are limited to stamp/release files."""
    if not (root / ".git").exists():
        return False
    res = git.call(root, "status", "--porcelain", "-z", "--", package.path)
    if res.code != 0 or not res.stdout:
        return False
    allowed_names = {
        "Cargo.toml",
        "CHANGELOG.md",
        "workshop.toml",
        "Cargo.lock",
        "conanfile.py",
    }
    entries = [rec for rec in res.stdout.split("\0") if len(rec) >= 4]
    if not entries:
        return False
    for rec in entries:
        rel = rec[3:]
        if Path(rel).name not in allowed_names:
            return False
    return True


def _extract_crate_archive(crate_path: Path, dest: Path) -> tuple[dict[str, Any], str]:
    """Read packaged ``Cargo.toml`` and optional readme from *crate_path*."""
    with tarfile.open(crate_path, "r:gz") as tf:
        toml_member = next(
            (
                m
                for m in tf.getmembers()
                if m.isfile() and m.name.endswith("/Cargo.toml")
            ),
            None,
        )
        if toml_member is None:
            fail(f"{crate_path}: archive contains no Cargo.toml")
        fobj = tf.extractfile(toml_member)
        assert fobj is not None
        cargo_data = parse_toml_text(fobj.read().decode("utf-8"))
        readme_text = ""
        pkg_tbl = cargo_data.get("package") or {}
        raw_readme = pkg_tbl.get("readme") if isinstance(pkg_tbl, dict) else None
        if isinstance(raw_readme, str) and raw_readme.strip():
            prefix = toml_member.name.rsplit("/", 1)[0]
            wanted = f"{prefix}/{raw_readme.lstrip('./')}"
            rm_member = next(
                (m for m in tf.getmembers() if m.isfile() and m.name == wanted),
                None,
            )
            if rm_member is not None:
                robj = tf.extractfile(rm_member)
                assert robj is not None
                readme_text = robj.read().decode("utf-8", errors="replace")
        if dest != Path():
            tf.extractall(dest, filter="data")
    return cargo_data, readme_text


def _build_publish_metadata(
    cargo_data: Mapping[str, Any],
    *,
    readme_text: str,
    private_registries: Mapping[str, str],
) -> dict[str, Any]:
    """Construct Cargo ``/api/v1/crates/new`` JSON metadata from ``Cargo.toml``."""
    pkg = cargo_data.get("package") or {}
    if not isinstance(pkg, Mapping):
        fail("packaged Cargo.toml missing [package] table")
    name = str(pkg.get("name") or "")
    vers = str(pkg.get("version") or "")
    if not name or not vers:
        fail("packaged Cargo.toml missing [package] name or version")

    deps: list[dict[str, Any]] = []

    def _collect_table(tbl: object, kind: str, target_expr: str | None) -> None:
        if not isinstance(tbl, Mapping):
            return
        for raw_key, spec in tbl.items():
            key = str(raw_key)
            if isinstance(spec, str):
                deps.append(
                    {
                        "name": key,
                        "version_req": spec,
                        "features": [],
                        "optional": False,
                        "default_features": True,
                        "target": target_expr,
                        "kind": kind,
                        "registry": None,
                        "explicit_name_in_toml": None,
                    }
                )
                continue
            if not isinstance(spec, Mapping):
                continue
            orig_name = str(spec.get("package") or key)
            explicit_name = key if spec.get("package") else None
            reg_name = spec.get("registry")
            reg_url: str | None = None
            if isinstance(reg_name, str) and reg_name in private_registries:
                reg_url = f"sparse+{private_registries[reg_name]}"
            deps.append(
                {
                    "name": orig_name,
                    "version_req": str(spec.get("version") or "*"),
                    "features": list(spec.get("features") or ()),
                    "optional": bool(spec.get("optional", False)),
                    "default_features": bool(spec.get("default-features", True)),
                    "target": target_expr,
                    "kind": kind,
                    "registry": reg_url,
                    "explicit_name_in_toml": explicit_name,
                }
            )

    for sec, kind in _DEP_SECTIONS:
        _collect_table(cargo_data.get(sec), kind, None)
    targets = cargo_data.get("target")
    if isinstance(targets, Mapping):
        for target_expr, target_tbl in targets.items():
            if not isinstance(target_tbl, Mapping):
                continue
            for sec, kind in _DEP_SECTIONS:
                _collect_table(target_tbl.get(sec), kind, str(target_expr))

    raw_readme = pkg.get("readme")
    readme_file = raw_readme if isinstance(raw_readme, str) else None
    raw_license_file = pkg.get("license-file")
    license_file = raw_license_file if isinstance(raw_license_file, str) else None
    raw_features = cargo_data.get("features")
    features = (
        {
            str(k): [str(x) for x in v]
            for k, v in raw_features.items()
            if isinstance(v, list)
        }
        if isinstance(raw_features, Mapping)
        else {}
    )
    raw_badges = cargo_data.get("badges")
    badges = dict(raw_badges) if isinstance(raw_badges, Mapping) else {}

    return {
        "name": name,
        "vers": vers,
        "deps": deps,
        "features": features,
        "authors": list(pkg.get("authors") or ()),
        "description": pkg.get("description"),
        "documentation": pkg.get("documentation"),
        "homepage": pkg.get("homepage"),
        "readme": readme_text or None,
        "readme_file": readme_file,
        "keywords": list(pkg.get("keywords") or ()),
        "categories": list(pkg.get("categories") or ()),
        "license": pkg.get("license"),
        "license_file": license_file,
        "repository": pkg.get("repository"),
        "badges": badges,
        "links": pkg.get("links"),
        "rust_version": pkg.get("rust-version"),
    }


def build_release(package: Package, root: Path, *, epoch: int = 0) -> Path:
    """Package *package*'s ``.crate`` and publish metadata JSON into ``dist/``."""
    dist = package.directory / "dist"
    if not _answers.is_cargo_publishable(package):
        return dist
    shutil.rmtree(dist, ignore_errors=True)
    dist.mkdir(parents=True, exist_ok=True)

    crate_name = _manifest.crate_name_of(package)
    version = _manifest.current_version(package)
    if not version:
        fail(f"{package.path}: Cargo.toml declares no [package] version")

    env = dict(rust_env(root))
    if epoch:
        env["SOURCE_DATE_EPOCH"] = str(epoch)

    cmd = [
        "package",
        "--locked",
        "--no-verify",
        "--exclude-lockfile",
        "-p",
        crate_name,
    ]
    if _only_stamp_files_dirty(root, package):
        cmd.append("--allow-dirty")

    res = _run_cargo(root, root, cmd, env=env)
    if res.code != 0:
        detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
        fail(f"cargo package ({package.name}) exited {res.code}:\n{detail}")

    target_dir = _target_directory(root, env)
    built_crate = target_dir / "package" / f"{crate_name}-{version}.crate"
    if not built_crate.is_file():
        fail(f"{package.name}: cargo package produced no archive at {built_crate}")

    out_crate = dist / built_crate.name
    shutil.copyfile(built_crate, out_crate)

    packaged_toml, readme_text = _extract_crate_archive(out_crate, Path())
    private_regs = dict(_committed_cargo_registries(root))
    meta = _build_publish_metadata(
        packaged_toml,
        readme_text=readme_text,
        private_registries=private_regs,
    )
    meta_path = dist / f"{crate_name}-{version}.cargo-publish.json"
    meta_path.write_text(
        json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return dist


# --- Isolated [release] prove (latest, head, combined floor) ------------------


def _unpack_crate(crate_path: Path, dest: Path) -> Path:
    """Extract *crate_path* into *dest* and return the unpacked crate directory."""
    with tarfile.open(crate_path, "r:gz") as tf:
        tf.extractall(dest, filter="data")
    stem = crate_path.name.removesuffix(".crate")
    candidate = dest / stem
    if candidate.is_dir() and (candidate / "Cargo.toml").is_file():
        return candidate
    dirs = [d for d in dest.iterdir() if d.is_dir() and (d / "Cargo.toml").is_file()]
    if not dirs:
        fail(f"{crate_path}: unpacked archive contains no Cargo.toml")
    return dirs[0]


def _reachable_patched_paths(
    packaged_toml: Mapping[str, Any], candidates: Mapping[str, Path]
) -> dict[str, Path]:
    """Keep only *candidates* transitively reachable from *packaged_toml*."""
    needed: dict[str, Path] = {}
    queue: list[Mapping[str, Any]] = [packaged_toml]
    while queue:
        manifest = queue.pop(0)
        for dep_name, _req, _reg in _direct_external_deps(manifest, set()):
            if dep_name in candidates and dep_name not in needed:
                sib_dir = candidates[dep_name]
                needed[dep_name] = sib_dir
                sib_toml = open_toml(sib_dir / "Cargo.toml").to_dict()
                queue.append(sib_toml)
    return needed


def _direct_external_deps(
    cargo_data: Mapping[str, Any], patched_crates: set[str]
) -> list[tuple[str, str, str]]:
    """Return ``[(crate_name, version_req, registry_name), ...]`` for direct deps."""
    found: dict[tuple[str, str], str] = {}

    def _collect(tbl: object) -> None:
        if not isinstance(tbl, Mapping):
            return
        for raw_key, spec in tbl.items():
            key = str(raw_key)
            if isinstance(spec, str):
                crate = key
                ver_req = spec
                reg_name = ""
            elif isinstance(spec, Mapping):
                if spec.get("path"):
                    continue
                crate = str(spec.get("package") or key)
                ver_req = str(spec.get("version") or "*")
                reg_name = str(spec.get("registry") or "")
            else:
                continue
            if crate in patched_crates:
                continue
            found.setdefault((crate, reg_name), ver_req)

    for sec, _kind in _DEP_SECTIONS:
        _collect(cargo_data.get(sec))
    targets = cargo_data.get("target")
    if isinstance(targets, Mapping):
        for target_tbl in targets.values():
            if isinstance(target_tbl, Mapping):
                for sec, _kind in _DEP_SECTIONS:
                    _collect(target_tbl.get(sec))
    return [(crate, ver_req, reg_name) for (crate, reg_name), ver_req in found.items()]


def _sparse_probes_for_prove(
    root: Path, committed_regs: Mapping[str, str]
) -> tuple[dict[str, CargoSparseRegistry], list[CargoSparseRegistry]]:
    """Build named and default ``CargoSparseRegistry`` probes for ``floor`` leg."""
    from livery.workshop_sdk import resolve_registries

    named: dict[str, CargoSparseRegistry] = {
        name: CargoSparseRegistry(url) for name, url in committed_regs.items()
    }
    defaults: list[CargoSparseRegistry] = []
    try:
        targets = resolve_registries(root, "cargo")
    except (footman.Failed, SystemExit):
        targets = ()
    has_crates_io = False
    for target in targets:
        if not target.releases and target.url:
            defaults.append(CargoSparseRegistry(target.url, token=target.token))
            if is_crates_io_url(target.url):
                has_crates_io = True
    if not has_crates_io:
        defaults.append(CargoSparseRegistry("https://index.crates.io/"))
    return named, defaults


def _locked_crate_versions(lock_path: Path) -> dict[str, list[str]]:
    """Return ``{crate_name: [version, ...]}`` parsed from ``Cargo.lock``."""
    data = open_toml(lock_path).to_dict()
    out: dict[str, list[str]] = {}
    for entry in data.get("package") or ():
        if isinstance(entry, dict):
            name = str(entry.get("name") or "")
            ver = str(entry.get("version") or "")
            if name and ver:
                out.setdefault(name, []).append(ver)
    return out


def _cargo_metadata_versions(root: Path, unpack_dir: Path) -> dict[str, str]:
    res = _run_cargo(
        root, unpack_dir, ("metadata", "--locked", "--format-version=1", "--offline")
    )
    if res.code != 0:
        detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
        fail(f"cargo metadata in {unpack_dir} exited {res.code}:\n{detail}")
    data = json.loads(res.stdout)
    resolved: dict[str, str] = {}
    for pkg in data.get("packages") or ():
        if isinstance(pkg, dict) and pkg.get("name") and pkg.get("version"):
            resolved[str(pkg["name"])] = str(pkg["version"])
    return resolved


def _apply_combined_floor(
    root: Path,
    package: Package,
    unpack_dir: Path,
    cargo_data: Mapping[str, Any],
    patched_crates: set[str],
    committed_regs: Mapping[str, str],
) -> None:
    """Resolve lowest non-yanked matching versions across all direct deps."""
    gen = _run_cargo(root, unpack_dir, ("generate-lockfile",))
    if gen.code != 0:
        detail = f"{gen.stdout or ''}{gen.stderr or ''}".strip()
        fail(f"{package.name}: floor leg generate-lockfile failed:\n{detail}")

    lock_path = unpack_dir / "Cargo.lock"
    direct = _direct_external_deps(cargo_data, patched_crates)
    if not direct:
        return

    named_probes, default_probes = _sparse_probes_for_prove(root, committed_regs)
    pinned: list[tuple[str, str, str]] = []
    for crate_name, ver_req, reg_name in direct:
        probes = (
            [named_probes[reg_name]]
            if reg_name and reg_name in named_probes
            else default_probes
        )
        lowest: str | None = None
        for idx, probe in enumerate(probes):
            try:
                entries = probe.entries(crate_name)
            except ForgeError as exc:
                if exc.status in (401, 403) and idx + 1 < len(probes):
                    continue
                raise
            if entries:
                lowest = lowest_matching_version(entries, ver_req)
                if lowest is not None:
                    break
        if lowest is None:
            fail(
                f"{package.name}: floor leg found no non-yanked version of"
                f" {crate_name} matching {ver_req!r}"
            )
        pinned.append((crate_name, ver_req, lowest))

    locked_map = _locked_crate_versions(lock_path)
    for crate_name, ver_req, lowest in pinned:
        current_vers = locked_map.get(crate_name, [])
        if not current_vers:
            continue
        for cur_ver in current_vers:
            if cur_ver == lowest:
                continue
            pkg_spec = (
                f"{crate_name}@{cur_ver}" if len(current_vers) > 1 else crate_name
            )
            upd = _run_cargo(
                root, unpack_dir, ("update", "-p", pkg_spec, "--precise", lowest)
            )
            if upd.code != 0:
                detail = f"{upd.stdout or ''}{upd.stderr or ''}".strip()
                fail(
                    f"{package.name}: floor leg failed pinning {crate_name} to"
                    f" {lowest} (declared {ver_req!r}):\n{detail}"
                )
        locked_map = _locked_crate_versions(lock_path)

    final_locked = _locked_crate_versions(lock_path)
    for crate_name, ver_req, lowest in pinned:
        versions = final_locked.get(crate_name, [])
        if versions and lowest not in versions:
            fail(
                f"{package.name}: combined floor leg could not keep {crate_name}"
                f" at {lowest} (declared {ver_req!r}; resolved {', '.join(versions)})"
            )


def isolated_test(
    package: Package,
    root: Path,
    *,
    release_dirs: tuple[Path, ...] = (),
    resolution: str = "latest",
) -> dict[str, str]:
    """Validate *package*'s ``.crate`` at ``floor``, ``latest``, or ``head``."""
    if resolution not in RESOLUTIONS:
        fail(
            f"{package.name}: the isolated test resolves at"
            f" {', '.join(RESOLUTIONS)}, not {resolution!r}"
        )
    if not _answers.is_cargo_publishable(package):
        return {}

    crate_name = _manifest.crate_name_of(package)
    version = _manifest.current_version(package)
    dist = package.directory / "dist"
    crate_path = dist / f"{crate_name}-{version}.crate"
    if not crate_path.is_file():
        fail(f"{package.name}: no packaged .crate at {crate_path}; build first")

    with tempfile.TemporaryDirectory(prefix="livery-cargo-prove-") as tmp:
        scratch = Path(tmp)
        unpack_dir = _unpack_crate(crate_path, scratch / "crate")
        packaged_toml = open_toml(unpack_dir / "Cargo.toml").to_dict()

        # Unpack co-released sibling .crate files so unreleased siblings patch cleanly.
        sib_root = scratch / "siblings"
        sib_root.mkdir(parents=True, exist_ok=True)
        patched_paths: dict[str, Path] = {}
        for rdir in release_dirs:
            if not rdir.is_dir():
                continue
            for sibling_crate in sorted(
                rdir.glob("*.crate"), key=lambda p: p.as_posix()
            ):
                sib_dir = _unpack_crate(sibling_crate, sib_root)
                sib_toml = open_toml(sib_dir / "Cargo.toml").to_dict()
                sib_name = str((sib_toml.get("package") or {}).get("name") or "")
                if sib_name and sib_name != crate_name:
                    patched_paths[sib_name] = sib_dir

        # Restore non-co-released workspace siblings when store = "releases".
        from livery.workshop_sdk import (
            discover_packages,
            extension_set,
            resolve_registries,
        )

        try:
            reg_targets = resolve_registries(root, "cargo")
        except (footman.Failed, SystemExit):
            reg_targets = ()
        if reg_targets and (root / "workshop.toml").is_file():
            by_crate = {
                _manifest.crate_name_of(sib): sib
                for sib in discover_packages(root)
                if _manifest.EXTENSION in extension_set(sib)
                and sib.path != package.path
            }
            missing_deps = _direct_external_deps(packaged_toml, set(patched_paths))
            if any(t.releases for t in reg_targets):
                for dep_crate, _dep_req, _reg in missing_deps:
                    if dep_crate in by_crate:
                        sib_pkg = by_crate[dep_crate]
                        sib_ver = _manifest.current_version(sib_pkg)
                        if sib_ver:
                            restored_crate = restore_from_releases(
                                root,
                                sib_pkg.name,
                                sib_ver,
                                dest=scratch / "local-registry",
                                crate_name=dep_crate,
                            )
                            patched_paths[dep_crate] = _unpack_crate(
                                restored_crate, sib_root
                            )
            else:
                sparse_targets = [
                    t
                    for t in reg_targets
                    if not t.releases and t.url and not is_crates_io_url(t.url)
                ]
                if sparse_targets:
                    for dep_crate, _dep_req, _reg in missing_deps:
                        if dep_crate in by_crate:
                            sib_ver = _manifest.current_version(by_crate[dep_crate])
                            if sib_ver:
                                for target in sparse_targets:
                                    fetched = download_from_sparse_registry(
                                        target.url,
                                        dep_crate,
                                        sib_ver,
                                        dest=scratch / "sparse-siblings",
                                        token=target.token,
                                    )
                                    if fetched is not None:
                                        patched_paths[dep_crate] = _unpack_crate(
                                            fetched, sib_root
                                        )
                                        break

        patched_paths = _reachable_patched_paths(packaged_toml, patched_paths)

        committed_regs = dict(_committed_cargo_registries(root))
        if not committed_regs:
            http_idx = 0
            for t in reg_targets:
                if not t.releases and t.url:
                    if is_crates_io_url(t.url):
                        continue
                    http_idx += 1
                    reg_key = "workshop" if http_idx == 1 else f"workshop-{http_idx}"
                    committed_regs[reg_key] = f"{t.url.rstrip('/')}/"

        # Render unpacked crate's .cargo/config.toml with private registries/patches.
        cfg_lines: list[str] = []
        for reg_name, reg_url in committed_regs.items():
            cfg_lines.append(f'[registries.{reg_name}]\nindex = "sparse+{reg_url}"\n')
        if patched_paths:
            patch_target = (
                next(iter(committed_regs))
                if committed_regs
                and any(
                    r in committed_regs
                    for _c, _v, r in _direct_external_deps(packaged_toml, set())
                )
                else "crates-io"
            )
            cfg_lines.append(f"[patch.{patch_target}]\n")
            for sib_name, sib_dir in sorted(patched_paths.items()):
                cfg_lines.append(
                    f"{sib_name} = {{ path = {json.dumps(sib_dir.as_posix())} }}\n"
                )
        if cfg_lines:
            cargo_cfg_dir = unpack_dir / ".cargo"
            cargo_cfg_dir.mkdir(parents=True, exist_ok=True)
            (cargo_cfg_dir / "config.toml").write_text(
                "".join(cfg_lines), encoding="utf-8"
            )

        patched_names = set(patched_paths)
        if resolution == "head":
            root_lock = root / "Cargo.lock"
            if not root_lock.is_file():
                fail(
                    f"{package.name}: the head leg resolves against the"
                    f" workspace Cargo.lock, which does not exist in {root}"
                )
            shutil.copyfile(root_lock, unpack_dir / "Cargo.lock")
            prune = _run_cargo(root, unpack_dir, ("metadata", "--format-version=1"))
            if prune.code != 0:
                detail = f"{prune.stdout or ''}{prune.stderr or ''}".strip()
                fail(
                    f"{package.name}: head leg lockfile resolution failed"
                    f" (exit {prune.code}):\n{detail}"
                )
            test_args: tuple[str, ...] = ("test", "--locked")
        elif resolution == "floor":
            _apply_combined_floor(
                root,
                package,
                unpack_dir,
                packaged_toml,
                patched_names,
                committed_regs,
            )
            test_args = ("test", "--locked")
        else:
            test_args = ("test",)

        res = _run_cargo(root, unpack_dir, test_args)
        if res.code != 0:
            detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
            fail(
                f"{package.name} isolated Cargo tests ({resolution}) failed"
                f" (exit {res.code}):\n{detail}"
            )
        return _cargo_metadata_versions(root, unpack_dir)
