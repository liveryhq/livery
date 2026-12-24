"""Linux ``cibuildwheel`` Rust toolchain mounts and ``musl`` target detection."""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from pathlib import Path

import livery.extensions.rust as rust
from livery.workshop import load_contract, store_home, tool_receipts


def container_mounts(paths: Sequence[Path]) -> str:
    """Docker ``-v`` arguments mounting each distinct *paths* root at its own path."""
    kept: list[Path] = []
    for path in paths:
        if not any(path == held or path.is_relative_to(held) for held in kept):
            kept = [held for held in kept if not held.is_relative_to(path)]
            kept.append(path)
    return " ".join(f"-v {path.as_posix()}:{path.as_posix()}" for path in kept)


def musl_target_configured(root: Path) -> bool:
    """Whether ``[toolchain.rust] targets`` in *root* includes any ``-musl`` target."""
    contract_file = root / "workshop.toml"
    if not contract_file.is_file():
        return False
    contract = load_contract(contract_file)
    toolchain = (contract.get("toolchain") or {}).get("rust") or {}
    targets = toolchain.get("targets") if isinstance(toolchain, dict) else ()
    if not isinstance(targets, list):
        return False
    return any("musl" in str(target).lower() for target in targets)


def rust_environment(
    root: Path,
    *,
    extra_mounts: Sequence[Path] = (),
    cargo_home_override: Path | None = None,
    pass_env_vars: Sequence[str] = (),
) -> dict[str, str]:
    """Environment overrides and Linux container mounts for ``maturin`` wheel builds."""
    cargo_path = rust.resolve_rust_tool(root, "cargo")
    rust_bin = cargo_path.parent
    raw_home = cargo_home_override or Path(
        os.environ.get("CARGO_HOME")
        or (root / ".workshop" / ".cache" / "maturin-cargo")
    )
    cargo_home = raw_home.resolve()
    cargo_home.mkdir(parents=True, exist_ok=True)
    env: dict[str, str] = {"CARGO_HOME": str(cargo_home)}
    if not sys.platform.startswith("linux"):
        return env

    mount_paths: list[Path] = [root.resolve(), store_home().root.resolve(), cargo_home]
    receipt = tool_receipts(root).get("rust")
    if receipt is not None and receipt.tool_dir:
        mount_paths.append(Path(receipt.tool_dir).resolve())
    mount_paths.append(rust_bin.resolve())
    mount_paths.extend(path.resolve() for path in extra_mounts)

    env["CIBW_CONTAINER_ENGINE"] = (
        f"docker; create_args: {container_mounts(mount_paths)}"
    )
    env["CIBW_ENVIRONMENT_LINUX"] = (
        f'PATH="{rust_bin.as_posix()}:$PATH" CARGO_HOME="{cargo_home.as_posix()}"'
    )
    passed = ["MATURIN_PEP517_ARGS", "CARGO_REGISTRIES_LIVERY_TOKEN", *pass_env_vars]
    env["CIBW_ENVIRONMENT_PASS_LINUX"] = " ".join(dict.fromkeys(passed))
    return env
