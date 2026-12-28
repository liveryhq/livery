"""Rust gate and release lifecycle steps."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, cast

import livery.footman as footman
from livery.extensions.rust import (
    _answers,
    _cache,
    _manifest,
    _publish,
    _release,
    _splitter,
    _targets,
)
from livery.extensions.rust._manifest import crate_names_of
from livery.extensions.rust._toolchain import (
    cargo_unstable_cli_args,
    resolve_rust_tool,
    rust_env,
)
from livery.footman import fail
from livery.workshop import (
    TRIGGER_VARIABLE,
    Package,
    PhaseContext,
    contributions_for,
    mark_unit_skipped,
    scoped_packages,
)

if TYPE_CHECKING:
    from collections.abc import Sequence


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
    _cache.restore_cargo_inputs(ctx.root, targets)
    cargo = resolve_rust_tool(ctx.root, "cargo")
    pkg_flags = [arg for crate in crates for arg in ("-p", crate)]
    unstable = cargo_unstable_cli_args(ctx.root)
    cmd = [
        str(cargo),
        *unstable,
        "build",
        "--locked",
        "--all-targets",
        *pkg_flags,
        *ctx.arguments,
    ]
    env = rust_env(ctx.root, packages=targets)
    if _coverage_active(ctx.root):
        existing_flags = env.get("RUSTFLAGS", "").strip()
        if "-C instrument-coverage" not in existing_flags:
            env["RUSTFLAGS"] = f"{existing_flags} -C instrument-coverage".strip()
        env.setdefault("LLVM_PROFILE_FILE", os.devnull)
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
    _cache.snapshot_cargo_inputs(ctx.root, targets)
    _targets.collect_target_dep_footprints(ctx.root)
    if os.environ.get(TRIGGER_VARIABLE, "") in ("audit", "scheduled"):
        _splitter.verify_split_object_equivalence(ctx.root)


def lint_rustdoc(ctx: PhaseContext) -> None:
    """Run ``cargo doc --no-deps --locked`` with ``RUSTDOCFLAGS=-D warnings``."""
    targets = scoped_packages(ctx, "lint.rustdoc")
    crates = _crates_for(targets)
    if not crates:
        mark_unit_skipped()
        return
    cargo = resolve_rust_tool(ctx.root, "cargo")
    env = rust_env(ctx.root, packages=targets)
    existing = env.get("RUSTDOCFLAGS", "").strip()
    if "-D warnings" not in existing:
        env["RUSTDOCFLAGS"] = f"{existing} -D warnings".strip()
    pkg_flags = [arg for crate in crates for arg in ("-p", crate)]
    unstable = cargo_unstable_cli_args(ctx.root)
    cmd = [
        str(cargo),
        *unstable,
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


def stamp_rust(ctx: PhaseContext) -> None:
    """Write *version* into ``Cargo.toml`` files and raise sibling floors."""
    version = cast("str", ctx.read("version"))
    floors = cast("Mapping[str, str]", ctx.read("floors"))
    ctx.provide("rust-changed", _manifest.stamp(ctx.member, version, floors))


def build_rust(ctx: PhaseContext) -> None:
    """Package the isolated ``.crate`` and ``.cargo-publish.json`` into ``dist/``."""
    if not _answers.is_cargo_publishable(ctx.member):
        return
    epoch = cast("int", ctx.read("epoch"))
    ctx.provide(
        "cargo-distributions", _release.build_release(ctx.member, ctx.root, epoch=epoch)
    )


def isolated_test_rust(ctx: PhaseContext) -> None:
    """Validate the packaged ``.crate`` at ``floor``, ``latest``, or ``head``."""
    resolution = cast("str", ctx.read("resolution"))
    dirs = tuple(Path(path) for path in cast("list[Path]", ctx.read("release-dirs")))
    resolved = _release.isolated_test(
        ctx.member, ctx.root, release_dirs=dirs, resolution=resolution
    )
    ctx.provide("resolved", dict(resolved))


def publish_rust(ctx: PhaseContext) -> None:
    """Upload prebuilt Cargo distributions to *registry-target*."""
    if not _answers.is_cargo_publishable(ctx.member):
        return
    from livery.workshop import RegistryTarget

    version = cast("str", ctx.read("version"))
    target = RegistryTarget.from_table(
        cast("Mapping[str, object]", ctx.read("registry-target"))
    )
    published = _publish.publish_artifact(
        ctx.member, ctx.root, version=version, target=target
    )
    ctx.provide("rust-published", published)
