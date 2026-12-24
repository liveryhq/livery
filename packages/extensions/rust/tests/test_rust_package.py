# Seeded from the python-library template at
# birth; this file is the workspace's own. Edit it directly:
# nothing rewrites it.
"""The package imports, carries its version, and pins its surface."""

from __future__ import annotations

import livery.extensions.rust as package


def test_imports_and_carries_a_version() -> None:
    from importlib.metadata import version

    assert package.__version__ == version("livery-extensions-rust")


def test_the_public_surface_is_pinned() -> None:
    assert set(package.__all__) == {
        "CargoCrate",
        "CargoNarrowPlan",
        "CargoTarget",
        "DEFAULT_STATE_REL",
        "FORBIDDEN_TOOLCHAIN_FILES",
        "RECEIPT_REL",
        "RestoreResult",
        "ToolchainReceipt",
        "__version__",
        "apply_allow_features_guard",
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
    }
