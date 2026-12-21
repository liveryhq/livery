"""Conan consumer preparation (``PkgConfigDeps``, ``pkgconf``, C++ stdlib) for Rust."""

from __future__ import annotations

import importlib
import os
import shutil
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import livery.extensions.cpp as cpp
import livery.footman as footman
from livery.footman import fail
from livery.workshop import (
    discover_packages,
    extension_set,
    scripts_dir,
    tool_receipts,
    undeployed,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from livery.workshop import Package


def _conan_ext() -> Any:
    """Load ``livery.extensions.conan`` lazily for ``[for.conan]`` cooperation."""
    return importlib.import_module("livery.extensions.conan")


def _on_windows() -> bool:
    return sys.platform == "win32"


def resolve_pkgconf(root: Path) -> str:
    """Resolve ``pkgconf`` from ``toolroom.lock`` receipts or ``PATH``.

    Raises:
        Failed: via [livery.workshop.undeployed][] when ``pkgconf`` is
            missing from both receipts and ``PATH``.
    """
    exe_names = ("pkgconf.exe", "pkgconf") if _on_windows() else ("pkgconf",)
    try:
        receipt = tool_receipts(root).get("pkgconf")
    except ValueError:
        receipt = None
    if receipt is not None:
        search_dirs: list[Path] = [Path(entry) for entry in receipt.paths]
        if receipt.tool_dir:
            tool_dir = Path(receipt.tool_dir)
            search_dirs.extend((scripts_dir(tool_dir), tool_dir, tool_dir / "bin"))
        if receipt.mode == "link":
            search_dirs.append(root / ".toolenv" / "bin")
        for directory in search_dirs:
            for name in exe_names:
                candidate = directory / name
                if candidate.is_file():
                    return str(candidate.resolve())
    found = shutil.which("pkgconf")
    if found is not None:
        return str(Path(found).resolve())
    undeployed("pkgconf")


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
            cfg = tomllib.loads(config_file.read_text("utf-8"))
        except tomllib.TOMLDecodeError:
            cfg = {}
        build_tbl = cfg.get("build")
        if isinstance(build_tbl, dict):
            parts.append(_flags_value(build_tbl.get("rustflags")))
        targets_tbl = cfg.get("target")
        if target_triple and isinstance(targets_tbl, dict):
            target_cfg = targets_tbl.get(target_triple)
            if isinstance(target_cfg, dict):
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


def conan_consumer_packages(root: Path) -> tuple[Package, ...]:
    """Return packages under *root* holding ``rust`` + ``conan`` consumer recipes."""
    if not (root / "workshop.toml").is_file():
        return ()
    conan = _conan_ext()
    found: list[Package] = []
    for pkg in discover_packages(root):
        held = extension_set(pkg)
        if "rust" not in held or "conan" not in held:
            continue
        conanfile = pkg.directory / "conanfile.py"
        if not conanfile.is_file() or conan.names_a_reference(pkg):
            continue
        if conan.conan_requirements(conanfile):
            found.append(pkg)
    return tuple(found)


def prepare_conan_consumers(root: Path, env: dict[str, str]) -> dict[str, str]:
    """Install Conan ``PkgConfigDeps`` for Rust consumer crates and populate *env*.

    Resolves ``pkgconf`` (setting ``PKG_CONFIG``), validates the Conan
    profile against the Rust target triple and CRT mode, runs
    ``conan install -g PkgConfigDeps`` for each consumer crate, verifies
    all declared requirements emitted ``.pc`` files, augments ``.pc``
    ``Libs:`` with C++ standard library linkage from ``cpp``, and sets
    ``PKG_CONFIG_PATH`` and ``WORKSHOP_CXX_STDLIB``.
    """
    consumers = conan_consumer_packages(root)
    if not consumers:
        return env

    conan = _conan_ext()
    out_env = dict(env)
    out_env["PKG_CONFIG"] = resolve_pkgconf(root)
    target_triple = _target_triple(root, out_env)
    rustflags = _effective_rustflags(root, out_env, target_triple)

    pc_dirs: list[str] = []
    stdlib = cpp.cxx_stdlib(target_triple)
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

    existing_pc_path = out_env.get("PKG_CONFIG_PATH", "")
    combined = [
        *pc_dirs,
        *(part for part in existing_pc_path.split(os.pathsep) if part),
    ]
    out_env["PKG_CONFIG_PATH"] = os.pathsep.join(dict.fromkeys(combined))
    out_env["WORKSHOP_CXX_STDLIB"] = stdlib
    return out_env
