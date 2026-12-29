"""clippy gate step and root ``clippy.toml`` fragment renderer."""

from __future__ import annotations

from typing import TYPE_CHECKING

import livery.extensions.rust as rust
import livery.footman as footman
from livery.footman import fail
from livery.workshop import (
    Package,
    PhaseContext,
    mark_unit_skipped,
    scoped_packages,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

#: Preserved repository-owned rules region in root ``clippy.toml``.
RULES_REGION = (
    "# -- workshop: region rules, yours to edit; the render keeps it --\n"
    "# -- workshop: end rules --\n"
)


def render_clippy_toml(root: Path) -> str:
    """Render root ``clippy.toml`` preserving its repository-owned rules region."""
    from livery.workshop import generated_header

    del root
    header = generated_header("#")
    return f"{header}\n{RULES_REGION}"


def _crates_for(packages: Sequence[Package]) -> tuple[str, ...]:
    """Resolve deduplicated Cargo crate names owned by *packages*."""
    found: list[str] = []
    for package in packages:
        found.extend(rust.crate_names_of(package))
    return tuple(dict.fromkeys(found))


def _run_clippy(ctx: PhaseContext, *, fix: bool) -> None:
    scoped = scoped_packages(ctx, "lint.clippy")
    if not scoped:
        mark_unit_skipped()
        return
    crates = _crates_for(scoped)
    cargo = rust.resolve_rust_tool(ctx.root, "cargo")
    unstable = rust.cargo_unstable_cli_args(ctx.root)
    pkg_flags = [arg for crate in crates for arg in ("-p", crate)]
    fix_flags = ("--fix", "--allow-dirty", "--allow-staged") if fix else ()
    cmd = [
        str(cargo),
        *unstable,
        "clippy",
        *fix_flags,
        "--locked",
        "--all-targets",
        *pkg_flags,
        "--",
        "-D",
        "warnings",
        *ctx.arguments,
    ]
    res = footman.run(
        cmd,
        cwd=ctx.root,
        env=rust.rust_env(ctx.root, packages=scoped),
        nofail=True,
        recorded=False,
    )
    if res.code != 0:
        detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
        fail(f"cargo clippy exited {res.code}:\n{detail}")


def clippy_check(ctx: PhaseContext) -> None:
    """Run ``cargo clippy --locked --all-targets -- -D warnings`` over scoped crates."""
    _run_clippy(ctx, fix=False)


def clippy_fix(ctx: PhaseContext) -> None:
    """Run ``cargo clippy --fix`` over scoped crates."""
    _run_clippy(ctx, fix=True)
