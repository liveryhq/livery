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
from livery.workshop_sdk import (
    TRIGGER_VARIABLE,
    Package,
    RegistryTarget,
    StepInput,
    UnitResult,
    contributions_for,
    judged,
    provided,
    read_package_contract,
    scoped_packages,
    step_package,
    step_reads,
    workspace_dir,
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
    rust_tbl = read_package_contract(package).get("rust")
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
) -> str:
    """Run ``cargo check --locked --target <triple>`` for declared cross-targets.

    Returns what the first failing target printed, or an empty string when
    every target compiles.
    """
    if any(arg == "--target" or arg.startswith("--target=") for arg in extra_args):
        return ""
    by_spec: dict[_CrossTargetSpec, list[str]] = {}
    for pkg in packages:
        pkg_crates = crate_names_of(pkg)
        for spec in _package_cross_targets(root, pkg):
            by_spec.setdefault(spec, []).extend(pkg_crates)
    if not by_spec:
        return ""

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
            return f"cargo check --target {spec.target} exited {res.code}:\n{detail}"
    return ""


def _skipped(step: StepInput) -> UnitResult:
    """The result of a step that found no crate to work on."""
    return UnitResult(unit=step.target, status="skipped")


def build_cargo(step: StepInput) -> UnitResult:
    """Run ``cargo build --locked --all-targets`` over scoped Rust packages."""
    root = workspace_dir()
    arguments = tuple(step.config["arguments"])
    targets = scoped_packages()
    crates = _crates_for(targets)
    if not crates:
        return _skipped(step)
    _cache.restore_cargo_inputs(root, targets)
    cargo = resolve_rust_tool(root, "cargo")
    unstable = cargo_unstable_cli_args(root)
    cmd = [
        str(cargo),
        *unstable,
        "build",
        "--locked",
        "--all-targets",
        *(arg for crate in crates for arg in ("-p", crate)),
        *arguments,
    ]
    env = rust_env(root, packages=targets)
    if _coverage_active(root):
        apply_coverage_env(root, env, arguments)
        env.setdefault("LLVM_PROFILE_FILE", os.devnull)
    res = footman.run(cmd, cwd=root, env=env, nofail=True, recorded=False)
    if res.code != 0:
        detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
        return judged(step, f"cargo build exited {res.code}:\n{detail}")
    refusal = _check_cross_targets(root, cargo, unstable, targets, arguments)
    if refusal:
        return judged(step, refusal)
    _cache.snapshot_cargo_inputs(root, targets)
    _targets.collect_target_dep_footprints(root)
    if os.environ.get(TRIGGER_VARIABLE, "") in ("audit", "scheduled"):
        _splitter.verify_split_object_equivalence(root)
    return judged(step)


def lint_rustdoc(step: StepInput) -> UnitResult:
    """Run ``cargo doc --no-deps --locked`` with ``RUSTDOCFLAGS=-D warnings``."""
    root = workspace_dir()
    targets = scoped_packages()
    crates = _crates_for(targets)
    if not crates:
        return _skipped(step)
    env = rust_env(root, packages=targets)
    existing = env.get("RUSTDOCFLAGS", "").strip()
    if "-D warnings" not in existing:
        env["RUSTDOCFLAGS"] = f"{existing} -D warnings".strip()
    cmd = [
        str(resolve_rust_tool(root, "cargo")),
        *cargo_unstable_cli_args(root),
        "doc",
        "--no-deps",
        "--locked",
        *(arg for crate in crates for arg in ("-p", crate)),
        *step.config["arguments"],
    ]
    res = footman.run(cmd, cwd=root, env=env, nofail=True, recorded=False)
    if res.code != 0:
        detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
        return judged(step, f"cargo doc exited {res.code}:\n{detail}")
    return judged(step)


def stamp_rust(step: StepInput) -> UnitResult:
    """Write *version* into ``Cargo.toml`` files and raise sibling floors."""
    changed = _manifest.stamp(
        step_package(step), str(step_reads(step, "version")), step_reads(step, "floors")
    )
    return provided(step, {"rust-changed": changed})


def build_rust(step: StepInput) -> UnitResult:
    """Package the isolated ``.crate`` and ``.cargo-publish.json`` into ``dist/``."""
    package = step_package(step)
    if not _answers.is_cargo_publishable(package):
        return judged(step)
    built = _release.build_release(
        package, workspace_dir(), epoch=int(step_reads(step, "epoch"))
    )
    return provided(step, {"cargo-distributions": str(built)})


def isolated_test_rust(step: StepInput) -> UnitResult:
    """Validate the packaged ``.crate`` at ``floor``, ``latest``, or ``head``."""
    root = workspace_dir()
    resolved = _release.isolated_test(
        step_package(step),
        root,
        release_dirs=tuple(root / path for path in step_reads(step, "release-dirs")),
        resolution=str(step_reads(step, "resolution")),
    )
    return provided(step, {"resolved": dict(resolved)})


def publish_rust(step: StepInput) -> UnitResult:
    """Upload prebuilt Cargo distributions to *registry-target*."""
    package = step_package(step)
    if not _answers.is_cargo_publishable(package):
        return judged(step)
    published = _publish.publish_artifact(
        package,
        workspace_dir(),
        version=str(step_reads(step, "version")),
        target=RegistryTarget.from_table(step_reads(step, "registry-target")),
    )
    return provided(step, {"rust-published": published})
