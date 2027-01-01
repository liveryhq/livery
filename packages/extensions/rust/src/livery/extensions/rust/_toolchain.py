"""Pinned Rust toolchain discovery, rustup file refusal, and receipt generation."""

from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import livery.extensions.cpp as cpp
import livery.footman as footman
from livery.footman import fail
from livery.workshop import (
    PhaseContext,
    ci_run,
    deployed_tool,
    discover_packages,
    load_contract,
    try_deployed_tool,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from livery.workshop import Package

#: Rustup override filenames refused anywhere at the workspace root or in members.
FORBIDDEN_TOOLCHAIN_FILES: tuple[str, ...] = ("rust-toolchain.toml", "rust-toolchain")

#: Relative path of the Rust toolchain receipt written during `fm sync`.
RECEIPT_REL = Path(".workshop") / "receipts" / "toolchain" / "rust.json"

#: Prefix of separate target standard library records in `toolroom`.
RUST_STD_PREFIX = "rust_std_"


def _target_tool_name(target: str) -> str:
    """Return the `toolroom` record name for cross-target *target*."""
    return f"{RUST_STD_PREFIX}{target.strip().replace('-', '_')}"


@dataclass(frozen=True)
class ToolchainReceipt:
    """Structured metadata describing the workspace's pinned Rust toolchain.

    Attributes:
        version: Stable `rustc` SemVer string (e.g. ``"1.100.1"``).
        host: Host target triple reported by ``rustc -vV``.
        commit_hash: Upstream git commit hash of ``rustc``, or empty when omitted.
        llvm_version: Bundled LLVM release string reported by ``rustc -vV``.
        cargo_version: Stable ``cargo`` SemVer string reported by ``cargo -V``.
        rustc: Resolved filesystem path to the pinned ``rustc`` binary.
        cargo: Resolved filesystem path to the pinned ``cargo`` binary.
        linker: Host C compiler/linker command verified via ``cpp``.
        targets: Extra compilation targets declared under ``[toolchain.rust]``.
    """

    version: str
    host: str
    commit_hash: str
    llvm_version: str
    cargo_version: str
    rustc: str
    cargo: str
    linker: str
    targets: tuple[str, ...] = ()

    def to_json(self) -> dict[str, Any]:
        """Serialise the receipt to a JSON-compatible dictionary."""
        return {
            "cargo": self.cargo,
            "cargo-version": self.cargo_version,
            "commit-hash": self.commit_hash,
            "host": self.host,
            "linker": self.linker,
            "llvm-version": self.llvm_version,
            "rustc": self.rustc,
            "targets": list(self.targets),
            "version": self.version,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> ToolchainReceipt:
        """Deserialise a `ToolchainReceipt` from a JSON object."""
        raw_targets = data.get("targets", [])
        targets = (
            tuple(str(item) for item in raw_targets)
            if isinstance(raw_targets, list)
            else ()
        )
        return cls(
            version=str(data["version"]),
            host=str(data["host"]),
            commit_hash=str(data.get("commit-hash", "")),
            llvm_version=str(data.get("llvm-version", "")),
            cargo_version=str(data.get("cargo-version", "")),
            rustc=str(data["rustc"]),
            cargo=str(data["cargo"]),
            linker=str(data["linker"]),
            targets=targets,
        )


def module_roots(package: Package) -> tuple[str, ...]:
    """A pure Rust crate exposes no Python import root."""
    del package
    return ()


def public_modules(package: Package) -> tuple[str, ...]:
    """A pure Rust crate exposes no importable Python module."""
    del package
    return ()


def check_no_rustup_files(root: Path) -> None:
    """Refuse ``rust-toolchain.toml`` or ``rust-toolchain`` at *root* or in members.

    Raises:
        Failed: Naming the forbidden file and teaching ``toolroom.lock`` +
            ``[toolchain.rust]`` in ``workshop.toml``.
    """
    directories = [root, *(pkg.directory for pkg in discover_packages(root))]
    for directory in directories:
        for filename in FORBIDDEN_TOOLCHAIN_FILES:
            candidate = directory / filename
            if candidate.exists() or candidate.is_symlink():
                rel = candidate.relative_to(root).as_posix()
                fail(
                    f"{rel}: {filename} is not permitted in a workshop workspace;"
                    " pin the stable Rust toolchain through toolroom.lock and"
                    " [toolchain.rust] in workshop.toml instead"
                )


def _cpp_toolchain_env() -> dict[str, str]:
    """Enter the host C/C++ environment via ``livery.extensions.cpp``."""
    fn: Callable[[], dict[str, str]] | None = getattr(cpp, "toolchain_env", None)
    if callable(fn):
        return dict(fn())
    return dict(os.environ)


def declared_unstable_cargo_flags(root: Path | None) -> tuple[str, ...]:
    """Read optional ``[toolchain.rust] unstable-cargo-flags`` from *root*."""
    if root is None:
        return ()
    contract_file = root / "workshop.toml"
    if not contract_file.is_file():
        return ()
    contract = load_contract(contract_file)
    toolchain_tbl = contract.get("toolchain")
    if not isinstance(toolchain_tbl, dict):
        return ()
    rust_tbl = toolchain_tbl.get("rust")
    if not isinstance(rust_tbl, dict):
        return ()
    raw = rust_tbl.get("unstable-cargo-flags", [])
    if not isinstance(raw, list):
        return ()
    return tuple(str(item).strip() for item in raw if str(item).strip())


def cargo_unstable_cli_args(root: Path | None) -> tuple[str, ...]:
    """Expand declared unstable Cargo flags into ``('-Z', '<flag>', ...)`` args."""
    return tuple(
        arg
        for flag in declared_unstable_cargo_flags(root)
        for arg in ("-Z", flag.removeprefix("-Z").strip())
        if arg
    )


def _read_config_rustflags(root: Path | None) -> list[str]:
    """Read ``[build] rustflags`` from ``.cargo/config.toml`` if present."""
    from livery.workshop import TOMLDecodeError, read_toml_section

    if root is None:
        return []
    cfg_path = root / ".cargo" / "config.toml"
    if not cfg_path.is_file():
        return []
    try:
        raw = read_toml_section(cfg_path, "build.rustflags")
    except (OSError, TOMLDecodeError, UnicodeDecodeError):
        return []
    if isinstance(raw, str):
        return raw.split()
    if isinstance(raw, list):
        return [str(item) for item in raw if str(item).strip()]
    return []


def apply_allow_features_guard(
    root: Path | None, env: dict[str, str]
) -> dict[str, str]:
    """Auto-pair ``RUSTC_BOOTSTRAP=1`` with ``-Zallow-features=`` when opted in."""
    flags = declared_unstable_cargo_flags(root)
    if not flags and not env.get("RUSTC_BOOTSTRAP", "").strip():
        return env
    if flags:
        env["RUSTC_BOOTSTRAP"] = "1"
    if "CARGO_ENCODED_RUSTFLAGS" in env:
        existing = env["CARGO_ENCODED_RUSTFLAGS"]
        if "-Zallow-features" not in existing:
            env["CARGO_ENCODED_RUSTFLAGS"] = (
                f"{existing}\x1f-Zallow-features=" if existing else "-Zallow-features="
            )
    elif "RUSTFLAGS" in env:
        existing = env["RUSTFLAGS"].strip()
        if "-Zallow-features" not in existing:
            env["RUSTFLAGS"] = f"{existing} -Zallow-features=".strip()
    else:
        cfg_flags = _read_config_rustflags(root)
        if any("-Zallow-features" in item for item in cfg_flags):
            return env
        env["RUSTFLAGS"] = " ".join([*cfg_flags, "-Zallow-features="])
    return env


def _has_target_arg(arguments: Sequence[str]) -> bool:
    return any(arg == "--target" or arg.startswith("--target=") for arg in arguments)


def apply_coverage_env(
    root: Path,
    env: dict[str, str],
    arguments: Sequence[str] = (),
) -> dict[str, str]:
    """Configure *env* for LLVM coverage without instrumenting host proc-macros.

    Appends ``-C instrument-coverage`` to ``RUSTFLAGS`` and sets
    ``CARGO_BUILD_TARGET`` to the toolchain receipt's ``host`` triple (when
    present and no explicit ``--target`` argument was passed) so host
    ``build.rs`` scripts and ``proc-macro`` crates remain uninstrumented and
    shared with ``clippy``.
    """
    tc = read_toolchain_receipt(root)
    host = tc.host if tc is not None else ""
    existing = env.get("RUSTFLAGS", "").strip()
    if "-C instrument-coverage" not in existing:
        env["RUSTFLAGS"] = f"{existing} -C instrument-coverage".strip()
    if host and not _has_target_arg(arguments):
        env.setdefault("CARGO_BUILD_TARGET", host)
    return env


def rust_toolchain_env(root: Path | None = None) -> dict[str, str]:
    """Return the toolchain environment for ``rustc`` and ``cargo`` in *root*.

    Combines the ``cpp`` toolchain environment (entering MSVC on Windows)
    with the pinned ``rust`` tool directory prepended to ``PATH`` when
    present in ``.toolroom/state.cbor``, without running Conan
    consumer preparation. Disables incremental compilation in CI runs where
    ephemeral ``target/`` directories discard dep-graphs.
    """
    env = _cpp_toolchain_env()
    if ci_run() is not None:
        env.setdefault("CARGO_INCREMENTAL", "0")
    if root is not None:
        receipt_bin = _receipt_bin_dir(root)
        if receipt_bin is not None:
            current_path = env.get("PATH", "")
            parts = [str(receipt_bin)]
            if current_path:
                parts.append(current_path)
            env["PATH"] = os.pathsep.join(parts)
    return apply_allow_features_guard(root, env)


def rust_env(
    root: Path | None = None,
    *,
    packages: Sequence[Package] | None = None,
) -> dict[str, str]:
    """Return the build environment for invoking ``rustc`` and ``cargo`` in *root*.

    Combines [livery.extensions.rust.rust_toolchain_env][] with workspace
    ``PYO3_PYTHON`` (pointing at ``.venv``'s interpreter when present) and
    Conan ``PkgConfigDeps`` preparation (``PKG_CONFIG``, ``PKG_CONFIG_PATH``,
    and ``WORKSHOP_CXX_STDLIB``) whenever *root* (narrowed to *packages*'
    transitive dependency closure when given, or to ``fm-gate.json`` on
    narrowed CI legs) holds any ``rust`` + ``conan`` consumer crate.
    """
    env = rust_toolchain_env(root)
    env.setdefault("LLVM_PROFILE_FILE", os.devnull)
    if root is not None:
        from livery.extensions.rust._conan import prepare_conan_consumers
        from livery.workshop import venv_python

        venv_dir = root / ".venv"
        if venv_dir.is_dir():
            py_exe = venv_python(venv_dir)
            if py_exe.exists():
                env.setdefault("PYO3_PYTHON", str(py_exe))
        env = prepare_conan_consumers(root, env, packages=packages)
    return env


def _receipt_bin_dir(root: Path) -> Path | None:
    cargo = try_deployed_tool(root, "rust", "cargo")
    return cargo.parent.resolve() if cargo is not None else None


def resolve_rust_tool(root: Path, binary: str) -> Path:
    """Resolve *binary* (``cargo``, ``rustc``, ``rustfmt``) strictly from receipts.

    Raises:
        Failed: via [livery.workshop.undeployed][] when the pinned ``rust``
            receipt does not provide *binary*.
    """
    return deployed_tool(root, "rust", binary, undeployed_name="rust").resolve()


_resolve_rust_tool = resolve_rust_tool


def _on_windows() -> bool:
    return sys.platform == "win32"


def _verify_host_linker(env: dict[str, str]) -> str:
    """Verify the host C linker resolves in *env*, returning its command name."""
    search_path = env.get("PATH")
    chosen = env.get("CC", "").strip()
    candidates = (chosen,) if chosen else (("cl", "cc") if _on_windows() else ("cc",))
    for candidate in candidates:
        resolved = (
            candidate
            if Path(candidate).is_file()
            else shutil.which(candidate, path=search_path)
        )
        if resolved is not None:
            return candidate
    expected = chosen or ("cl" if _on_windows() else "cc")
    fail(
        f"Rust requires a host C linker ({expected}), which was not found on PATH;"
        " install the platform C/C++ toolchain or run `fm doctor` for guidance"
    )


def parse_rustc_vv(output: str) -> dict[str, str]:
    """Parse ``rustc -vV`` output into normalized lowercase metadata keys.

    Raises:
        Failed: When ``release`` or ``host`` is missing from *output*.
    """
    fields: dict[str, str] = {}
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    for line in lines[1:]:
        key, sep, value = line.partition(":")
        if sep:
            fields[key.strip().lower()] = value.strip()
    if "release" not in fields or "host" not in fields:
        fail(
            "rustc -vV did not report both 'release:' and 'host:' metadata"
            f" (got: {output.strip()!r})"
        )
    return fields


def _parse_cargo_version(output: str) -> str:
    tokens = output.strip().split()
    if len(tokens) >= 2 and tokens[0] == "cargo":
        return tokens[1]
    fail(f"cargo -V returned unexpected version output: {output.strip()!r}")


def _declared_targets(root: Path) -> tuple[str, ...]:
    contract_file = root / "workshop.toml"
    if not contract_file.is_file():
        return ()
    contract = load_contract(contract_file)
    toolchain_tbl = contract.get("toolchain")
    if not isinstance(toolchain_tbl, dict):
        return ()
    rust_tbl = toolchain_tbl.get("rust")
    if not isinstance(rust_tbl, dict):
        return ()
    raw = rust_tbl.get("targets", [])
    if not isinstance(raw, list):
        return ()
    return tuple(str(item) for item in raw if str(item).strip())


def ensure_toolchain_receipt(root: Path) -> ToolchainReceipt:
    """Validate the workspace Rust toolchain and write its receipt under *root*."""
    check_no_rustup_files(root)
    env = rust_toolchain_env(root)
    linker = _verify_host_linker(env)
    rustc_path = _resolve_rust_tool(root, "rustc")
    cargo_path = _resolve_rust_tool(root, "cargo")

    rustc_res = footman.run(
        [str(rustc_path), "-vV"], env=env, nofail=True, recorded=False, timeout=30
    )
    if rustc_res.code != 0:
        detail = (rustc_res.stderr or rustc_res.stdout or "").strip()
        fail(f"rustc -vV exited with code {rustc_res.code}: {detail}")
    meta = parse_rustc_vv(rustc_res.stdout or "")

    cargo_res = footman.run(
        [str(cargo_path), "-V"], env=env, nofail=True, recorded=False, timeout=30
    )
    if cargo_res.code != 0:
        detail = (cargo_res.stderr or cargo_res.stdout or "").strip()
        fail(f"cargo -V exited with code {cargo_res.code}: {detail}")
    cargo_ver = _parse_cargo_version(cargo_res.stdout or "")

    receipt = ToolchainReceipt(
        version=meta["release"],
        host=meta["host"],
        commit_hash=meta.get("commit-hash", ""),
        llvm_version=meta.get("llvm version", ""),
        cargo_version=cargo_ver,
        rustc=str(rustc_path),
        cargo=str(cargo_path),
        linker=linker,
        targets=_declared_targets(root),
    )
    dest = root / RECEIPT_REL
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(
        json.dumps(receipt.to_json(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return receipt


def read_toolchain_receipt(root: Path) -> ToolchainReceipt | None:
    """Read ``.workshop/receipts/toolchain/rust.json`` if present under *root*."""
    path = root / RECEIPT_REL
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or "version" not in data or "host" not in data:
        return None
    return ToolchainReceipt.from_json(data)


def rust_tool_env(
    root: Path,
) -> dict[str, Callable[[Path, tuple[Package, ...]], dict[str, str]]]:
    """Answer ``tool.env`` so ``tools = ['rust']`` steps enter `rust_env`."""
    del root

    def _provider(ws_root: Path, packages: tuple[Package, ...]) -> dict[str, str]:
        return rust_env(ws_root, packages=packages or None)

    return {"rust": _provider}


def sync_toolchain(ctx: PhaseContext) -> None:
    """Workshop ``sync.rust`` phase entry point."""
    ensure_toolchain_receipt(ctx.root)
