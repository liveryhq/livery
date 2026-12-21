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
    }
