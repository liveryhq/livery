"""Rust gate and release lifecycle steps."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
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
    _declared_targets,
    _target_tool_name,
    apply_coverage_env,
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
    load_contract,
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


@dataclass(frozen=True)
class _CrossTargetSpec:
    """One cross-compilation target check configuration."""

    target: str
    no_default_features: bool = False
    features: tuple[str, ...] = ()


def _package_cross_targets(
    root: Path, package: Package
) -> tuple[_CrossTargetSpec, ...]:
    """Return declared cross-compilation targets for *package* in *root*."""
    contract_path = package.directory / "workshop.toml"
    contract = load_contract(contract_path) if contract_path.is_file() else {}
    rust_tbl = contract.get("rust")
    if isinstance(rust_tbl, Mapping) and "targets" in rust_tbl:
        raw_targets = cast("list[object]", rust_tbl["targets"])
        specs: list[_CrossTargetSpec] = []
        for item in raw_targets:
            if isinstance(item, str):
                triple = item.strip()
                if triple:
                    specs.append(_CrossTargetSpec(target=triple))
            elif isinstance(item, Mapping):
                triple = str(item.get("target", "")).strip()
                if not triple:
                    fail(
                        f"{package.path}/workshop.toml: [[rust.targets]] entry"
                        " requires a non-empty 'target' triple"
                    )
                no_default = bool(item.get("no-default-features", False))
                raw_features = cast("list[object]", item.get("features", []))
                features = tuple(
                    str(feat).strip() for feat in raw_features if str(feat).strip()
                )
                specs.append(
                    _CrossTargetSpec(
                        target=triple,
                        no_default_features=no_default,
                        features=features,
                    )
                )
        return tuple(dict.fromkeys(specs))
    return tuple(_CrossTargetSpec(target=triple) for triple in _declared_targets(root))


def _check_cross_targets(
    root: Path,
    cargo: Path,
    unstable: tuple[str, ...],
    packages: Sequence[Package],
    extra_args: Sequence[str] = (),
) -> None:
    """Run ``cargo check --locked --target <triple>`` for declared cross-targets."""
    if any(arg == "--target" or arg.startswith("--target=") for arg in extra_args):
        return
    by_spec: dict[_CrossTargetSpec, list[str]] = {}
    for pkg in packages:
        pkg_crates = crate_names_of(pkg)
        for spec in _package_cross_targets(root, pkg):
            by_spec.setdefault(spec, []).extend(pkg_crates)
    if not by_spec:
        return

    rustlib_dir = cargo.parent.parent / "lib" / "rustlib"
    cross_env = dict(rust_env(root, packages=packages))
    cross_env.pop("CARGO_BUILD_TARGET", None)
    for spec, raw_crates in by_spec.items():
        spec_crates = tuple(dict.fromkeys(raw_crates))
        if rustlib_dir.is_dir() and not (rustlib_dir / spec.target).is_dir():
            tool_name = _target_tool_name(spec.target)
            fail(
                f"Rust target {spec.target!r} standard library is not installed"
                f" in the workspace sysroot; add {tool_name!r} to [toolroom]"
                f" requires in workshop.toml, lock with"
                f" `{footman.prog()} toolroom.lock`, and run"
                f" `{footman.prog()} sync`"
            )
        cmd = [
            str(cargo),
            *unstable,
            "check",
            "--locked",
            "--target",
            spec.target,
        ]
        if spec.no_default_features:
            cmd.append("--no-default-features")
        if spec.features:
            cmd.extend(("--features", ",".join(spec.features)))
        cmd.extend(arg for crate in spec_crates for arg in ("-p", crate))
        res = footman.run(
            cmd,
            cwd=root,
            env=cross_env,
            nofail=True,
            recorded=False,
        )
        if res.code != 0:
            detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
            fail(f"cargo check --target {spec.target} exited {res.code}:\n{detail}")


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
        apply_coverage_env(ctx.root, env, ctx.arguments)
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
    _check_cross_targets(ctx.root, cargo, unstable, targets, ctx.arguments)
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
