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
        "check_no_rustup_files",
        "ensure_toolchain_receipt",
        "read_toolchain_receipt",
        "rust_env",
    }
