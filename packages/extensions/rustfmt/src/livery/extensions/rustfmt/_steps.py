"""rustfmt gate step and root ``rustfmt.toml`` fragment renderer."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import livery.extensions.rust as rust
import livery.footman as footman
from livery.footman import fail
from livery.workshop import (
    Package,
    PhaseContext,
    extension_set,
    mark_unit_skipped,
    scoped_packages,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

#: Preserved repository-owned rules region in root ``rustfmt.toml``.
RULES_REGION = (
    "# -- workshop: region rules, yours to edit; the render keeps it --\n"
    "# -- workshop: end rules --\n"
)


def render_rustfmt_toml(root: Path) -> str:
    """Render root ``rustfmt.toml`` preserving its repository-owned rules region."""
    from livery.workshop import generated_header

    del root
    header = generated_header("#")
    return f'{header}edition = "2024"\n\n{RULES_REGION}'


def _crates_for(packages: Sequence[Package]) -> tuple[str, ...]:
    """Resolve deduplicated Cargo crate names owned by *packages*."""
    found: list[str] = []
    for package in packages:
        found.extend(rust.crate_names_of(package))
    return tuple(dict.fromkeys(found))


def _all_workspace_crates_in_scope(
    ctx: PhaseContext, scoped: tuple[Package, ...]
) -> bool:
    if ctx.files or not (ctx.root / "Cargo.toml").is_file():
        return False
    all_rust = {pkg.path for pkg in ctx.packages if "rust" in extension_set(pkg)}
    return bool(all_rust) and {pkg.path for pkg in scoped} == all_rust


def _run_fmt(ctx: PhaseContext, *, check: bool) -> None:
    scoped = scoped_packages(ctx, "format.rustfmt")
    if not scoped:
        mark_unit_skipped()
        return
    cargo = rust.resolve_rust_tool(ctx.root, "cargo")
    rustfmt_bin = rust.resolve_rust_tool(ctx.root, "rustfmt")
    env = rust.rust_toolchain_env(ctx.root)
    fmt_dir = str(rustfmt_bin.parent)
    current_path = env.get("PATH", "")
    path_parts = [part for part in current_path.split(os.pathsep) if part]
    if fmt_dir not in path_parts:
        env["PATH"] = os.pathsep.join([fmt_dir, *path_parts])

    if _all_workspace_crates_in_scope(ctx, scoped):
        scope_flags = ["--all"]
    else:
        crates = _crates_for(scoped)
        scope_flags = [arg for crate in crates for arg in ("-p", crate)]

    cmd = [
        str(cargo),
        "fmt",
        *scope_flags,
        *(("--check",) if check else ()),
        *(("--", *ctx.arguments) if ctx.arguments else ()),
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
        fail(f"cargo fmt exited {res.code}:\n{detail}")


def format_check(ctx: PhaseContext) -> None:
    """Run ``cargo fmt --check`` across scoped Rust crates."""
    _run_fmt(ctx, check=True)


def format_fix(ctx: PhaseContext) -> None:
    """Run ``cargo fmt`` across scoped Rust crates to fix formatting."""
    _run_fmt(ctx, check=False)
