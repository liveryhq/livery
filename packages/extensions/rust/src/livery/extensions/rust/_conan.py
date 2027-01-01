"""Conan consumer preparation (``PkgConfigDeps``, ``pkgconf``, C++ stdlib) for Rust."""

from __future__ import annotations

import hashlib
import importlib
import os
import sys
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import livery.extensions.cpp as cpp
import livery.footman as footman
from livery.footman import fail
from livery.workshop_sdk import (
    TOMLDecodeError,
    deployed_tool,
    discover_packages,
    extension_set,
    open_toml,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from livery.workshop_sdk import Package


_PREPARE_LOCK = threading.Lock()
_PREPARED_CACHE: dict[tuple[Any, ...], tuple[tuple[str, ...], str]] = {}


def _conan_ext() -> Any:
    """Load ``livery.extensions.conan`` lazily for ``[for.conan]`` cooperation."""
    return importlib.import_module("livery.extensions.conan")


def _on_windows() -> bool:
    return sys.platform == "win32"


def resolve_pkgconf(root: Path) -> str:
    """Resolve ``pkgconf`` strictly from ``toolroom.lock`` receipts.

    Raises:
        Failed: via [livery.workshop_sdk.deployed_tool][] when ``pkgconf`` is
            not deployed in *root*'s ``.toolroom``.
    """
    return str(deployed_tool(root, "pkgconf").resolve())


def _target_triple(root: Path, env: Mapping[str, str]) -> str:
    from livery.extensions.rust._toolchain import (
        parse_rustc_vv,
        read_toolchain_receipt,
        resolve_rust_tool,
    )

    explicit = env.get("CARGO_BUILD_TARGET", "").strip()
    if explicit:
        return explicit
    receipt = read_toolchain_receipt(root)
    if receipt is not None and receipt.host:
        return receipt.host
    rustc = resolve_rust_tool(root, "rustc")
    res = footman.run(
        [str(rustc), "-vV"], env=dict(env), nofail=True, recorded=False, timeout=30
    )
    if res.code != 0:
        detail = (res.stderr or res.stdout or "").strip()
        fail(f"rustc -vV exited with code {res.code}: {detail}")
    return parse_rustc_vv(res.stdout or "")["host"]


def _flags_value(raw: object) -> str:
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, list):
        return " ".join(str(item) for item in raw if str(item).strip())
    return ""


def _effective_rustflags(root: Path, env: Mapping[str, str], target_triple: str) -> str:
    parts: list[str] = []
    config_file = root / ".cargo" / "config.toml"
    if config_file.is_file():
        try:
            cfg: Mapping[str, Any] = open_toml(config_file)
        except (OSError, TOMLDecodeError, UnicodeDecodeError):
            cfg = {}
        build_tbl = cfg.get("build")
        if isinstance(build_tbl, Mapping):
            parts.append(_flags_value(build_tbl.get("rustflags")))
        targets_tbl = cfg.get("target")
        if target_triple and isinstance(targets_tbl, Mapping):
            target_cfg = targets_tbl.get(target_triple)
            if isinstance(target_cfg, Mapping):
                parts.append(_flags_value(target_cfg.get("rustflags")))
    parts.append(env.get("RUSTFLAGS", "").strip())
    if target_triple:
        key = f"CARGO_TARGET_{target_triple.upper().replace('-', '_')}_RUSTFLAGS"
        parts.append(env.get(key, "").strip())
    return " ".join(part for part in parts if part)


def _augment_pc_stdlib(output_dir: Path, stdlib: str) -> None:
    """Append ``-l<stdlib>`` to ``Libs:`` lines in generated ``.pc`` files."""
    if not stdlib:
        return
    flag = f"-l{stdlib}"
    for pc_file in sorted(output_dir.glob("*.pc")):
        text = pc_file.read_text("utf-8")
        changed = False
        new_lines: list[str] = []
        for line in text.splitlines(keepends=True):
            stripped = line.strip()
            if (
                stripped.startswith("Libs:")
                and "-l" in stripped
                and flag not in stripped.split()
            ):
                ending = "\n" if line.endswith("\n") else ""
                new_lines.append(f"{line.rstrip()} {flag}{ending}")
                changed = True
            else:
                new_lines.append(line)
        if changed:
            pc_file.write_text("".join(new_lines), encoding="utf-8")


def _allowed_package_paths(
    root: Path,
    all_pkgs: Sequence[Package],
    packages: Sequence[Package] | None,
) -> frozenset[str] | None:
    """Return transitive dependency closure paths when narrowed, else ``None``."""
    from livery.workshop_sdk import dependencies_closure, leg_scope

    if packages is not None:
        seed = {pkg.path for pkg in packages}
    else:
        scope = leg_scope(root)
        if scope.scope != "affected":
            return None
        seed = set(scope.packages)
    if not seed:
        return frozenset()
    return frozenset(pkg.path for pkg in dependencies_closure(tuple(all_pkgs), seed))


def conan_consumer_packages(
    root: Path,
    *,
    packages: Sequence[Package] | None = None,
) -> tuple[Package, ...]:
    """Return packages under *root* holding ``rust`` + ``conan`` consumer recipes."""
    if not (root / "workshop.toml").is_file():
        return ()
    all_pkgs = discover_packages(root)
    allowed = _allowed_package_paths(root, all_pkgs, packages)
    if allowed is not None and not allowed:
        return ()
    conan = _conan_ext()
    found: list[Package] = []
    for pkg in all_pkgs:
        if allowed is not None and pkg.path not in allowed:
            continue
        held = extension_set(pkg)
        if "rust" not in held or "conan" not in held:
            continue
        conanfile = pkg.directory / "conanfile.py"
        if not conanfile.is_file() or conan.names_a_reference(pkg):
            continue
        if conan.conan_requirements(conanfile):
            found.append(pkg)
    return tuple(found)


def prepare_conan_consumers(
    root: Path,
    env: dict[str, str],
    *,
    packages: Sequence[Package] | None = None,
) -> dict[str, str]:
    """Install Conan ``PkgConfigDeps`` for Rust consumer crates and populate *env*.

    Resolves ``pkgconf`` (setting ``PKG_CONFIG``), validates the Conan
    profile against the Rust target triple and CRT mode, runs
    ``conan install -g PkgConfigDeps`` for each consumer crate, verifies
    all declared requirements emitted ``.pc`` files, augments ``.pc``
    ``Libs:`` with C++ standard library linkage from ``cpp``, and sets
    ``PKG_CONFIG_PATH`` and ``WORKSHOP_CXX_STDLIB``.
    """
    consumers = conan_consumer_packages(root, packages=packages)
    if not consumers:
        return env

    conan = _conan_ext()
    out_env = dict(env)
    out_env["PKG_CONFIG"] = resolve_pkgconf(root)
    target_triple = _target_triple(root, out_env)
    rustflags = _effective_rustflags(root, out_env, target_triple)

    stdlib = cpp.cxx_stdlib(target_triple)
    recipe_digests = tuple(
        (
            pkg.path,
            hashlib.sha256((pkg.directory / "conanfile.py").read_bytes()).hexdigest(),
        )
        for pkg in consumers
    )
    cache_key = (
        str(root.resolve()),
        out_env.get("CONAN_HOME", ""),
        target_triple,
        rustflags,
        id(conan.install_consumer),
        recipe_digests,
    )
    with _PREPARE_LOCK:
        cached = _PREPARED_CACHE.get(cache_key)
        cache_valid = False
        if cached is not None and len(cached[0]) == len(consumers):
            cache_valid = True
            for pkg, out_dir_str in zip(consumers, cached[0], strict=True):
                out_path = Path(out_dir_str)
                if not out_path.is_dir():
                    cache_valid = False
                    break
                try:
                    conan.verify_pkgconfig_outputs(
                        pkg.directory / "conanfile.py", out_path
                    )
                except (footman.Failed, SystemExit):
                    cache_valid = False
                    break
        if cache_valid and cached is not None:
            pc_dirs = list(cached[0])
            stdlib = cached[1]
        else:
            pc_dirs = []
            for pkg in consumers:
                out_dir = root / ".workshop" / ".cache" / "conan" / "pkgconf" / pkg.path
                settings = conan.install_consumer(
                    pkg.directory,
                    root,
                    generators=("PkgConfigDeps",),
                    output_dir=out_dir,
                    env=out_env,
                    target_triple=target_triple,
                    rustflags=rustflags,
                )
                pkg_stdlib = cpp.cxx_stdlib(
                    target_triple, libcxx=settings.get("compiler.libcxx", "")
                )
                _augment_pc_stdlib(out_dir, pkg_stdlib)
                if pkg_stdlib:
                    stdlib = pkg_stdlib
                pc_dirs.append(str(out_dir))
            _PREPARED_CACHE[cache_key] = (tuple(pc_dirs), stdlib)

    existing_pc_path = out_env.get("PKG_CONFIG_PATH", "")
    combined = [
        *pc_dirs,
        *(part for part in existing_pc_path.split(os.pathsep) if part),
    ]
    out_env["PKG_CONFIG_PATH"] = os.pathsep.join(dict.fromkeys(combined))
    out_env["WORKSHOP_CXX_STDLIB"] = stdlib
    return out_env


def conan_declare_requirement(
    package: Package, dependency: Package, floor: str
) -> list[str] | None:
    """Delegate Conan sibling edges when *dependency* is non-Rust."""
    if "rust" in extension_set(dependency):
        return None
    conan_package = importlib.import_module("livery.extensions.conan._package")
    result: list[str] | None = conan_package.declare_requirement(
        package, dependency, floor
    )
    return result


def requirement_writers(_package: Package) -> tuple[Any, ...]:
    """Expose Conan's consumer writer to Rust crates under ``[for.conan]``."""
    return (conan_declare_requirement,)
