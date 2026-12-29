"""Public Rust toolchain, Cargo workspace, manifest, and lockfile helpers.

Sibling extensions (`clippy`, `nextest`, `maturin`) read the workspace's
pinned Rust toolchain metadata, Cargo workspace members, and lockfile helpers
through this module's public exports.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.extensions.rust._cache import (
        DEFAULT_STATE_REL as DEFAULT_STATE_REL,
    )
    from livery.extensions.rust._cache import (
        RestoreResult as RestoreResult,
    )
    from livery.extensions.rust._cache import (
        restore_cargo_inputs as restore_cargo_inputs,
    )
    from livery.extensions.rust._cache import (
        snapshot_cargo_inputs as snapshot_cargo_inputs,
    )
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
    from livery.extensions.rust._manifest import (
        primary_cargo_dir as primary_cargo_dir,
    )
    from livery.extensions.rust._manifest import (
        raise_floors as raise_floors,
    )
    from livery.extensions.rust._manifest import stamp as stamp
    from livery.extensions.rust._splitter import (
        digest_rust_source_piece as digest_rust_source_piece,
    )
    from livery.extensions.rust._splitter import (
        discover_cfg_test_mod_files as discover_cfg_test_mod_files,
    )
    from livery.extensions.rust._splitter import (
        split_rust_pieces as split_rust_pieces,
    )
    from livery.extensions.rust._splitter import (
        verify_split_object_equivalence as verify_split_object_equivalence,
    )
    from livery.extensions.rust._targets import (
        CargoCrate as CargoCrate,
    )
    from livery.extensions.rust._targets import (
        CargoNarrowPlan as CargoNarrowPlan,
    )
    from livery.extensions.rust._targets import (
        CargoTarget as CargoTarget,
    )
    from livery.extensions.rust._targets import (
        collect_target_dep_footprints as collect_target_dep_footprints,
    )
    from livery.extensions.rust._targets import (
        depinfo_to_footprint as depinfo_to_footprint,
    )
    from livery.extensions.rust._targets import (
        discover_cargo_crates as discover_cargo_crates,
    )
    from livery.extensions.rust._targets import (
        narrow_cargo_targets as narrow_cargo_targets,
    )
    from livery.extensions.rust._targets import (
        parse_depinfo as parse_depinfo,
    )
    from livery.extensions.rust._toolchain import (
        FORBIDDEN_TOOLCHAIN_FILES as FORBIDDEN_TOOLCHAIN_FILES,
    )
    from livery.extensions.rust._toolchain import RECEIPT_REL as RECEIPT_REL
    from livery.extensions.rust._toolchain import ToolchainReceipt as ToolchainReceipt
    from livery.extensions.rust._toolchain import (
        apply_allow_features_guard as apply_allow_features_guard,
    )
    from livery.extensions.rust._toolchain import (
        apply_coverage_env as apply_coverage_env,
    )
    from livery.extensions.rust._toolchain import (
        cargo_unstable_cli_args as cargo_unstable_cli_args,
    )
    from livery.extensions.rust._toolchain import (
        check_no_rustup_files as check_no_rustup_files,
    )
    from livery.extensions.rust._toolchain import (
        declared_unstable_cargo_flags as declared_unstable_cargo_flags,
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
    "DEFAULT_STATE_REL",
    "FORBIDDEN_TOOLCHAIN_FILES",
    "RECEIPT_REL",
    "CargoCrate",
    "CargoNarrowPlan",
    "CargoTarget",
    "RestoreResult",
    "ToolchainReceipt",
    "__version__",
    "apply_allow_features_guard",
    "apply_coverage_env",
    "cargo_lock_affected",
    "cargo_unstable_cli_args",
    "cargo_workspace_locks",
    "check_no_rustup_files",
    "collect_target_dep_footprints",
    "crate_name_of",
    "crate_names_of",
    "declare_requirement",
    "declare_test_requirement",
    "declared_unstable_cargo_flags",
    "depinfo_to_footprint",
    "digest_rust_source_piece",
    "discover_cargo_crates",
    "discover_cargo_members",
    "discover_cfg_test_mod_files",
    "ensure_toolchain_receipt",
    "has_lib_target",
    "narrow_cargo_targets",
    "parse_depinfo",
    "primary_cargo_dir",
    "raise_floors",
    "read_toolchain_receipt",
    "render_cargo_config",
    "render_workspace_cargo_toml",
    "resolve_rust_tool",
    "restore_cargo_inputs",
    "rust_env",
    "rust_toolchain_env",
    "snapshot_cargo_inputs",
    "split_rust_pieces",
    "stale_cargo_lock",
    "stamp",
    "update_cargo_lock",
    "verify_split_object_equivalence",
    "write_cargo_lock",
]

_EXPORTS: dict[str, str] = {
    "CargoCrate": "livery.extensions.rust._targets",
    "CargoNarrowPlan": "livery.extensions.rust._targets",
    "CargoTarget": "livery.extensions.rust._targets",
    "DEFAULT_STATE_REL": "livery.extensions.rust._cache",
    "FORBIDDEN_TOOLCHAIN_FILES": "livery.extensions.rust._toolchain",
    "RECEIPT_REL": "livery.extensions.rust._toolchain",
    "RestoreResult": "livery.extensions.rust._cache",
    "ToolchainReceipt": "livery.extensions.rust._toolchain",
    "apply_allow_features_guard": "livery.extensions.rust._toolchain",
    "apply_coverage_env": "livery.extensions.rust._toolchain",
    "cargo_lock_affected": "livery.extensions.rust._lock",
    "cargo_unstable_cli_args": "livery.extensions.rust._toolchain",
    "cargo_workspace_locks": "livery.extensions.rust._lock",
    "check_no_rustup_files": "livery.extensions.rust._toolchain",
    "collect_target_dep_footprints": "livery.extensions.rust._targets",
    "crate_name_of": "livery.extensions.rust._manifest",
    "crate_names_of": "livery.extensions.rust._manifest",
    "declare_requirement": "livery.extensions.rust._manifest",
    "declare_test_requirement": "livery.extensions.rust._manifest",
    "declared_unstable_cargo_flags": "livery.extensions.rust._toolchain",
    "depinfo_to_footprint": "livery.extensions.rust._targets",
    "digest_rust_source_piece": "livery.extensions.rust._splitter",
    "discover_cargo_crates": "livery.extensions.rust._targets",
    "discover_cargo_members": "livery.extensions.rust._workspace",
    "discover_cfg_test_mod_files": "livery.extensions.rust._splitter",
    "ensure_toolchain_receipt": "livery.extensions.rust._toolchain",
    "has_lib_target": "livery.extensions.rust._manifest",
    "narrow_cargo_targets": "livery.extensions.rust._targets",
    "parse_depinfo": "livery.extensions.rust._targets",
    "primary_cargo_dir": "livery.extensions.rust._manifest",
    "raise_floors": "livery.extensions.rust._manifest",
    "read_toolchain_receipt": "livery.extensions.rust._toolchain",
    "render_cargo_config": "livery.extensions.rust._workspace",
    "render_workspace_cargo_toml": "livery.extensions.rust._workspace",
    "resolve_rust_tool": "livery.extensions.rust._toolchain",
    "restore_cargo_inputs": "livery.extensions.rust._cache",
    "rust_env": "livery.extensions.rust._toolchain",
    "rust_toolchain_env": "livery.extensions.rust._toolchain",
    "snapshot_cargo_inputs": "livery.extensions.rust._cache",
    "split_rust_pieces": "livery.extensions.rust._splitter",
    "stale_cargo_lock": "livery.extensions.rust._lock",
    "stamp": "livery.extensions.rust._manifest",
    "update_cargo_lock": "livery.extensions.rust._lock",
    "verify_split_object_equivalence": "livery.extensions.rust._splitter",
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
