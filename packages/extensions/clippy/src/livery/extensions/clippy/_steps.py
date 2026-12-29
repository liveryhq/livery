"""clippy gate step and root ``clippy.toml`` fragment renderer."""

from __future__ import annotations

import re
import tomllib
from typing import TYPE_CHECKING, Any

import livery.extensions.rust as rust
import livery.footman as footman
from livery.footman import fail
from livery.workshop import (
    Package,
    PhaseContext,
    load_contract,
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


def _configured_msrv(root: Path) -> str:
    """Return ``[toolchain.rust] rust-version`` from *root*'s contract, or ``''``."""
    contract_file = root / "workshop.toml"
    if not contract_file.is_file():
        return ""
    contract = load_contract(contract_file)
    toolchain = contract.get("toolchain")
    if not isinstance(toolchain, dict):
        return ""
    rust_tbl = toolchain.get("rust")
    if not isinstance(rust_tbl, dict):
        return ""
    raw = rust_tbl.get("rust-version", "")
    return raw.strip() if isinstance(raw, str) else ""


def _region_toml(path: Path, region_name: str) -> dict[str, Any]:
    """Parse TOML inside *region_name* of *path*, returning ``{}`` when absent/bad."""
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8")
    pattern = re.compile(
        rf"^\s*#\s*-- workshop: region {re.escape(region_name)}, .*--\s*\n"
        rf"(.*?)"
        rf"^\s*#\s*-- workshop: end {re.escape(region_name)} --\s*$",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(text)
    if match is None or not match.group(1).strip():
        return {}
    try:
        parsed = tomllib.loads(match.group(1))
    except tomllib.TOMLDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def render_clippy_toml(root: Path) -> str:
    """Render root ``clippy.toml`` preserving its repository-owned rules region."""
    from livery.workshop import generated_header

    header = generated_header("#")
    msrv = _configured_msrv(root)
    user = _region_toml(root / "clippy.toml", "rules")
    if msrv and "msrv" not in user:
        return f'{header}msrv = "{msrv}"\n\n{RULES_REGION}'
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
