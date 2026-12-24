"""Public Rust toolchain, Cargo workspace, manifest, and lockfile helpers.

Sibling extensions (`clippy`, `nextest`, `maturin`) read the workspace's
pinned Rust toolchain metadata, Cargo workspace members, and lockfile helpers
through this module's public exports.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.extensions.rust._lock import (
        cargo_lock_affected as cargo_lock_affected,
    )
    from livery.extensions.rust._lock import (
        cargo_workspace_locks as cargo_workspace_locks,
    )
    from livery.extensions.rust._lock import (
        stale_cargo_lock as stale_cargo_lock,
    )
    from livery.extensions.rust._lock import (
        update_cargo_lock as update_cargo_lock,
    )
    from livery.extensions.rust._lock import (
        write_cargo_lock as write_cargo_lock,
    )
    from livery.extensions.rust._manifest import (
        crate_name_of as crate_name_of,
    )
    from livery.extensions.rust._manifest import (
        crate_names_of as crate_names_of,
    )
    from livery.extensions.rust._manifest import (
        declare_requirement as declare_requirement,
    )
    from livery.extensions.rust._manifest import (
        declare_test_requirement as declare_test_requirement,
    )
    from livery.extensions.rust._manifest import (
        has_lib_target as has_lib_target,
    )
    from livery.extensions.rust._toolchain import (
        FORBIDDEN_TOOLCHAIN_FILES as FORBIDDEN_TOOLCHAIN_FILES,
    )
    from livery.extensions.rust._toolchain import RECEIPT_REL as RECEIPT_REL
    from livery.extensions.rust._toolchain import ToolchainReceipt as ToolchainReceipt
    from livery.extensions.rust._toolchain import (
        check_no_rustup_files as check_no_rustup_files,
    )
    from livery.extensions.rust._toolchain import (
        ensure_toolchain_receipt as ensure_toolchain_receipt,
    )
    from livery.extensions.rust._toolchain import (
        read_toolchain_receipt as read_toolchain_receipt,
    )
    from livery.extensions.rust._toolchain import (
        resolve_rust_tool as resolve_rust_tool,
    )
    from livery.extensions.rust._toolchain import rust_env as rust_env
    from livery.extensions.rust._toolchain import (
        rust_toolchain_env as rust_toolchain_env,
    )
    from livery.extensions.rust._workspace import (
        discover_cargo_members as discover_cargo_members,
    )
    from livery.extensions.rust._workspace import (
        render_cargo_config as render_cargo_config,
    )
    from livery.extensions.rust._workspace import (
        render_workspace_cargo_toml as render_workspace_cargo_toml,
    )

__version__: str = _distribution_version("livery-extensions-rust")

__all__ = [
    "FORBIDDEN_TOOLCHAIN_FILES",
    "RECEIPT_REL",
    "ToolchainReceipt",
    "__version__",
    "cargo_lock_affected",
    "cargo_workspace_locks",
    "check_no_rustup_files",
    "crate_name_of",
    "crate_names_of",
    "declare_requirement",
    "declare_test_requirement",
    "discover_cargo_members",
    "ensure_toolchain_receipt",
    "has_lib_target",
    "read_toolchain_receipt",
    "render_cargo_config",
    "render_workspace_cargo_toml",
    "resolve_rust_tool",
    "rust_env",
    "rust_toolchain_env",
    "stale_cargo_lock",
    "update_cargo_lock",
    "write_cargo_lock",
]

_EXPORTS: dict[str, str] = {
    "FORBIDDEN_TOOLCHAIN_FILES": "livery.extensions.rust._toolchain",
    "RECEIPT_REL": "livery.extensions.rust._toolchain",
    "ToolchainReceipt": "livery.extensions.rust._toolchain",
    "cargo_lock_affected": "livery.extensions.rust._lock",
    "cargo_workspace_locks": "livery.extensions.rust._lock",
    "check_no_rustup_files": "livery.extensions.rust._toolchain",
    "crate_name_of": "livery.extensions.rust._manifest",
    "crate_names_of": "livery.extensions.rust._manifest",
    "declare_requirement": "livery.extensions.rust._manifest",
    "declare_test_requirement": "livery.extensions.rust._manifest",
    "discover_cargo_members": "livery.extensions.rust._workspace",
    "ensure_toolchain_receipt": "livery.extensions.rust._toolchain",
    "has_lib_target": "livery.extensions.rust._manifest",
    "read_toolchain_receipt": "livery.extensions.rust._toolchain",
    "render_cargo_config": "livery.extensions.rust._workspace",
    "render_workspace_cargo_toml": "livery.extensions.rust._workspace",
    "resolve_rust_tool": "livery.extensions.rust._toolchain",
    "rust_env": "livery.extensions.rust._toolchain",
    "rust_toolchain_env": "livery.extensions.rust._toolchain",
    "stale_cargo_lock": "livery.extensions.rust._lock",
    "update_cargo_lock": "livery.extensions.rust._lock",
    "write_cargo_lock": "livery.extensions.rust._lock",
}


def __getattr__(name: str) -> object:
    """Serve a public helper lazily from ``livery.extensions.rust`` submodules."""
    import importlib

    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(
            f"module 'livery.extensions.rust' has no attribute {name!r}"
        )
    return getattr(importlib.import_module(module), name)
