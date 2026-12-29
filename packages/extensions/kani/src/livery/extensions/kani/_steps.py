"""Kani gate step running ``#[kani::proof]`` harnesses across Rust workspace crates."""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING

import livery.extensions.rust as rust
import livery.footman as footman
from livery.footman import fail
from livery.workshop import (
    Package,
    PhaseContext,
    deployed_tool,
    mark_unit_skipped,
    scoped_packages,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

#: Ambient Rust/Cargo variables removed so Kani uses its paired toolchain cleanly.
_STRIPPED_ENV = (
    "RUSTC",
    "CARGO",
    "RUSTDOC",
    "RUSTUP_HOME",
    "RUSTUP_TOOLCHAIN",
    "RUSTFLAGS",
    "CARGO_ENCODED_RUSTFLAGS",
    "RUSTC_BOOTSTRAP",
)


def _on_windows() -> bool:
    return sys.platform == "win32"


def _package_has_kani_proofs(package: Package) -> bool:
    """Return True when any ``src/**/*.rs`` file in *package* has ``kani::proof``."""
    src_dir = package.directory / "src"
    if not src_dir.is_dir():
        return False
    for rs_file in sorted(src_dir.rglob("*.rs"), key=lambda p: p.as_posix()):
        try:
            if "kani::proof" in rs_file.read_text(encoding="utf-8"):
                return True
        except OSError:
            continue
    return False


def _crates_with_proofs(packages: Sequence[Package]) -> tuple[str, ...]:
    """Resolve deduplicated Cargo crate names in *packages* containing proofs."""
    found: list[str] = []
    for package in packages:
        if _package_has_kani_proofs(package):
            found.extend(rust.crate_names_of(package))
    return tuple(dict.fromkeys(found))


def _resolve_kani_paths(root: Path) -> tuple[Path, Path]:
    """Resolve ``cargo-kani`` without dereferencing the symlink name, plus tool dir.

    ``kani-driver`` activates Cargo workspace mode strictly when ``argv[0]``
    ends in ``cargo-kani`` and expects it under ``<tool_dir>/bin``.
    """
    cargo_kani = deployed_tool(root, "kani", "cargo-kani", undeployed_name="kani")
    parent = cargo_kani.parent
    tool_dir = parent.parent if parent.name == "bin" else parent
    return cargo_kani, tool_dir


def _kani_env(tool_dir: Path) -> dict[str, str]:
    """Return a clean subprocess environment using Kani's bundled toolchain."""
    env = os.environ.copy()
    for name in _STRIPPED_ENV:
        env.pop(name, None)
    env["LLVM_PROFILE_FILE"] = os.devnull
    env.setdefault("CARGO_NET_OFFLINE", "true")
    prefix = [
        str(tool_dir / "toolchain" / "bin"),
        str(tool_dir / "bin"),
        str(tool_dir),
    ]
    current_path = env.get("PATH", "")
    if current_path:
        prefix.append(current_path)
    env["PATH"] = os.pathsep.join(prefix)
    return env


def _has_flag(arguments: Sequence[str], *flags: str) -> bool:
    for arg in arguments:
        for flag in flags:
            if arg == flag or arg.startswith(f"{flag}="):
                return True
    return False


def kani_check(ctx: PhaseContext) -> None:
    """Run ``cargo-kani`` over scoped Rust crates that declare ``#[kani::proof]``."""
    if _on_windows():
        mark_unit_skipped()
        return
    scoped = scoped_packages(ctx, "lint.kani")
    if not scoped:
        mark_unit_skipped()
        return
    explicit_pkg = _has_flag(ctx.arguments, "-p", "--package")
    crates = () if explicit_pkg else _crates_with_proofs(scoped)
    if not explicit_pkg and not crates:
        mark_unit_skipped()
        return
    cargo_kani, tool_dir = _resolve_kani_paths(ctx.root)
    cmd = [str(cargo_kani)]
    if not _has_flag(ctx.arguments, "--target-dir"):
        cmd.extend(("--target-dir", str(ctx.root / "target" / "kani")))
    if not _has_flag(ctx.arguments, "--output-format"):
        cmd.append("--output-format=terse")
    if not _has_flag(ctx.arguments, "-j", "--jobs"):
        cmd.append("--jobs")
    for crate in crates:
        cmd.extend(("-p", crate))
    cmd.extend(ctx.arguments)
    res = footman.run(
        cmd,
        cwd=ctx.root,
        env=_kani_env(tool_dir),
        nofail=True,
        recorded=False,
    )
    if res.code != 0:
        detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
        fail(f"cargo kani exited {res.code}:\n{detail}")
