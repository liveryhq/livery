"""Kani gate step running ``#[kani::proof]`` harnesses across Rust workspace crates."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

import livery.extensions.rust as rust
import livery.footman as footman
from livery.footman import fail
from livery.workshop_sdk import (
    ExecRequest,
    StepInput,
    UnitResult,
    answer,
)
from livery.workshop_sdk import (
    exec as sdk_exec,
)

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


class _PkgLike(Protocol):
    @property
    def directory(self) -> Path: ...

    @property
    def path(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def extensions(self) -> tuple[str, ...]: ...


@dataclass(frozen=True)
class _RustPkg:
    directory: Path
    path: str
    name: str
    extensions: tuple[str, ...]
    root: Path
    member: str
    depends: tuple[Any, ...] = ()


def _pkg_from_data(root: Path, item: Mapping[str, Any]) -> _RustPkg:
    rel = str(item.get("path") or ".")
    pkg_dir = root if rel == "." else root / rel
    raw_exts = item.get("extensions")
    exts = (
        tuple(str(e) for e in raw_exts)
        if isinstance(raw_exts, (list, tuple))
        else ("rust",)
    )
    meta = item.get("metadata")
    member = (
        str(meta.get("member") or Path(rel).name)
        if isinstance(meta, Mapping)
        else Path(rel).name
    )
    return _RustPkg(
        directory=pkg_dir,
        path="" if rel == "." else rel,
        name=str(item.get("name") or member),
        extensions=exts,
        root=root,
        member=member,
    )


def _on_windows() -> bool:
    return sys.platform == "win32"


def _package_has_kani_proofs(package: _PkgLike) -> bool:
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


def _crates_with_proofs(packages: Sequence[_PkgLike]) -> tuple[str, ...]:
    """Resolve deduplicated Cargo crate names in *packages* containing proofs."""
    found: list[str] = []
    for package in packages:
        if _package_has_kani_proofs(package):
            found.extend(rust.crate_names_of(cast("Any", package)))
    return tuple(dict.fromkeys(found))


def _resolve_kani_paths(root: Path) -> tuple[Path, Path]:
    """Resolve ``cargo-kani`` without dereferencing the symlink name, plus tool dir."""
    del root
    found = answer("workshop.tool-path:kani:cargo-kani")
    if not isinstance(found, str) or not found:
        fail(f"kani is not on PATH; run `{footman.prog()} sync`")
    cargo_kani = Path(found)
    parent = cargo_kani.parent
    tool_dir = parent.parent if parent.name == "bin" else parent
    return cargo_kani, tool_dir


def _kani_env(tool_dir: Path, *, unset_marker: bool = False) -> dict[str, str]:
    """Return a clean subprocess environment using Kani's bundled toolchain."""
    env = os.environ.copy()
    for name in _STRIPPED_ENV:
        if unset_marker:
            env[name] = "\x00"
        else:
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


def kani_check(step: StepInput) -> UnitResult:
    """Run ``cargo-kani`` over scoped Rust crates that declare ``#[kani::proof]``."""
    if _on_windows():
        return UnitResult(unit=step.target, status="skipped")

    root = Path(str(answer("workshop.workspace-dir")))
    raw_scoped = step.config.get("scoped_packages")
    scoped = tuple(
        _pkg_from_data(root, item)
        for item in (raw_scoped if isinstance(raw_scoped, list) else ())
        if isinstance(item, Mapping)
    )
    if not scoped:
        return UnitResult(unit=step.target, status="skipped")

    raw_args = step.config.get("arguments")
    arguments = (
        tuple(str(a) for a in raw_args) if isinstance(raw_args, (list, tuple)) else ()
    )

    explicit_pkg = _has_flag(arguments, "-p", "--package")
    crates = () if explicit_pkg else _crates_with_proofs(scoped)
    if not explicit_pkg and not crates:
        return UnitResult(unit=step.target, status="skipped")

    cargo_kani, tool_dir = _resolve_kani_paths(root)
    cmd = [str(cargo_kani)]
    if not _has_flag(arguments, "--target-dir"):
        cmd.extend(("--target-dir", str(root / ".workshop" / ".cache" / "kani")))
    if not _has_flag(arguments, "--output-format"):
        cmd.append("--output-format=terse")
    if not _has_flag(arguments, "-j", "--jobs"):
        cmd.append("--jobs")
    for crate in crates:
        cmd.extend(("-p", crate))
    cmd.extend(arguments)

    res = sdk_exec(ExecRequest(tuple(cmd), env=_kani_env(tool_dir, unset_marker=True)))
    if res.exit_code != 0:
        detail = f"{res.stdout_text}{res.stderr_text}".strip()
        fail(f"cargo kani exited {res.exit_code}:\n{detail}")
    return UnitResult(unit=step.target, status="ok")
