"""Rust gate steps: ``build.cargo`` and ``lint.rustdoc``."""

from __future__ import annotations

from typing import TYPE_CHECKING

import livery.footman as footman
from livery.extensions.rust._manifest import crate_names_of
from livery.extensions.rust._toolchain import resolve_rust_tool, rust_env
from livery.footman import fail
from livery.workshop import (
    Package,
    PhaseContext,
    contributions_for,
    mark_unit_skipped,
    scoped_packages,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path


def _coverage_active(root: Path) -> bool:
    """Whether ``nextest`` contributes coverage instrumentation in *root*."""
    if not (root / "workshop.toml").is_file():
        return False
    return "nextest" in contributions_for("coverage", root)


def _crates_for(packages: Sequence[Package]) -> tuple[str, ...]:
    """Resolve deduplicated Cargo crate names owned by *packages*."""
    found: list[str] = []
    for package in packages:
        found.extend(crate_names_of(package))
    return tuple(dict.fromkeys(found))


def build_cargo(ctx: PhaseContext) -> None:
    """Run ``cargo build --locked --all-targets`` over scoped Rust packages."""
    targets: Sequence[Package] = (
        (ctx.package,)
        if ctx.package is not None
        else scoped_packages(ctx, "build.cargo")
    )
    crates = _crates_for(targets)
    if not crates:
        mark_unit_skipped()
        return
    cargo = resolve_rust_tool(ctx.root, "cargo")
    pkg_flags = [arg for crate in crates for arg in ("-p", crate)]
    cmd = [
        str(cargo),
        "build",
        "--locked",
        "--all-targets",
        *pkg_flags,
        *ctx.arguments,
    ]
    env = rust_env(ctx.root)
    if _coverage_active(ctx.root):
        existing_flags = env.get("RUSTFLAGS", "").strip()
        if "-C instrument-coverage" not in existing_flags:
            env["RUSTFLAGS"] = f"{existing_flags} -C instrument-coverage".strip()
    res = footman.run(
        cmd,
        cwd=ctx.root,
        env=env,
        nofail=True,
        recorded=False,
    )
    if res.code != 0:
        detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
        fail(f"cargo build exited {res.code}:\n{detail}")


def lint_rustdoc(ctx: PhaseContext) -> None:
    """Run ``cargo doc --no-deps --locked`` with ``RUSTDOCFLAGS=-D warnings``."""
    targets = scoped_packages(ctx, "lint.rustdoc")
    crates = _crates_for(targets)
    if not crates:
        mark_unit_skipped()
        return
    cargo = resolve_rust_tool(ctx.root, "cargo")
    env = rust_env(ctx.root)
    existing = env.get("RUSTDOCFLAGS", "").strip()
    if "-D warnings" not in existing:
        env["RUSTDOCFLAGS"] = f"{existing} -D warnings".strip()
    pkg_flags = [arg for crate in crates for arg in ("-p", crate)]
    cmd = [
        str(cargo),
        "doc",
        "--no-deps",
        "--locked",
        *pkg_flags,
        *ctx.arguments,
    ]
    res = footman.run(
        cmd,
        cwd=ctx.root,
        env=env,
        nofail=True,
        recorded=False,
    )
    if res.code != 0:
        detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
        fail(f"cargo doc exited {res.code}:\n{detail}")
