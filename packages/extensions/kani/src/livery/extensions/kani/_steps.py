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
    step_option,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from livery.workshop import Changes, RunContext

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


#: Root-relative files whose modification forces full Kani verification across crates.
_WIDEN_EXACT = frozenset({"Cargo.toml", "Cargo.lock", "workshop.toml", "toolroom.lock"})

#: Directory prefixes whose modification forces full Kani verification across crates.
_WIDEN_PREFIXES = (
    ".cargo/",
    "packages/extensions/kani/",
    "packages/extensions/rust/",
)


def _on_windows() -> bool:
    return sys.platform == "win32"


def _on_linux() -> bool:
    return sys.platform == "linux"


def _ci_run() -> RunContext | None:
    from livery.workshop import ci_run

    run = ci_run()
    return run if run is not None and bool(run.run_id or run.event) else None


def _ci_changes(root: Path) -> Changes | None:
    from livery.workshop import ci_changes

    return ci_changes(root)


def _is_queue_branch(branch: str) -> bool:
    from livery.workshop import is_queue_branch

    return is_queue_branch(branch)


def _ci_changed_paths(
    ctx: PhaseContext, run: RunContext | None
) -> tuple[str, ...] | None:
    """Changed paths against base for PR and merge-queue CI runs, or ``None``."""
    if run is None or ctx.trigger in ("audit", "scheduled"):
        return None
    if run.event == "pull_request":
        changes = _ci_changes(ctx.root)
        return changes.paths if changes is not None else None
    if run.event == "push":
        branch = (run.head_ref or run.ref).removeprefix("refs/heads/")
        if not _is_queue_branch(branch):
            return None
        fetched = footman.run(
            ["git", "fetch", "--quiet", "--no-tags", "origin", "main"],
            cwd=ctx.root,
            nofail=True,
            recorded=False,
        )
        if fetched.code != 0:
            return None
        diff = footman.run(
            ["git", "diff", "--name-only", "FETCH_HEAD...HEAD"],
            cwd=ctx.root,
            nofail=True,
            recorded=False,
        )
        if diff.code != 0:
            return None
        return tuple(
            line
            for line in (diff.stdout or "").splitlines()
            if line and not line.startswith(".workshop/")
        )
    return None


def _narrow_crates(
    ctx: PhaseContext,
    scoped: Sequence[Package],
    crates: tuple[str, ...],
    changed_paths: Sequence[str],
) -> tuple[str, ...]:
    """Keep only *crates* reachable from Cargo crate edits in *changed_paths*."""
    if not changed_paths:
        return ()
    norm_paths = tuple(p.replace("\\", "/").lstrip("./") for p in changed_paths)
    if any(p in _WIDEN_EXACT or p.startswith(_WIDEN_PREFIXES) for p in norm_paths):
        return crates
    members = ctx.packages or scoped
    discovered = [
        crate
        for pkg in members
        for crate in rust.discover_cargo_crates(ctx.root, pkg, use_metadata=False)
    ]
    if not discovered:
        return crates
    rust_paths = tuple(
        p
        for p in norm_paths
        if any(
            p == c.manifest_dir or p.startswith(f"{c.manifest_dir}/")
            for c in discovered
        )
    )
    if not rust_paths:
        return ()
    plan = rust.narrow_cargo_targets(
        ctx.root,
        members,
        changed_paths=rust_paths,
        use_metadata=False,
    )
    affected = frozenset(plan.build_crates)
    return tuple(crate for crate in crates if crate in affected)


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
    run = _ci_run()
    if _on_windows() or (run is not None and not _on_linux()):
        mark_unit_skipped()
        return
    scoped = scoped_packages(ctx, "lint.kani")
    if run is not None:
        scoped = tuple(p for p in scoped if step_option("lint.kani", p, "in-ci"))
    if not scoped:
        mark_unit_skipped()
        return
    explicit_pkg = _has_flag(ctx.arguments, "-p", "--package")
    crates = () if explicit_pkg else _crates_with_proofs(scoped)
    if not explicit_pkg:
        if crates:
            changed = _ci_changed_paths(ctx, run)
            if changed is not None:
                crates = _narrow_crates(ctx, scoped, crates, changed)
        if not crates:
            mark_unit_skipped()
            return
    cargo_kani, tool_dir = _resolve_kani_paths(ctx.root)
    cmd = [str(cargo_kani)]
    if not _has_flag(ctx.arguments, "--target-dir"):
        cmd.extend(("--target-dir", str(ctx.root / ".workshop" / ".cache" / "kani")))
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
