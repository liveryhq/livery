"""Public Rust toolchain receipt and environment helpers.

Sibling extensions (`clippy`, `nextest`, `maturin`) read the workspace's
pinned Rust toolchain metadata and linker-entered environment through
[livery.extensions.rust.ToolchainReceipt][],
[livery.extensions.rust.ensure_toolchain_receipt][],
[livery.extensions.rust.read_toolchain_receipt][], and
[livery.extensions.rust.rust_env][].
"""

from __future__ import annotations

TYPE_CHECKING = False
if TYPE_CHECKING:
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
    from livery.extensions.rust._toolchain import rust_env as rust_env

__version__ = "0.1.0"

__all__ = [
    "FORBIDDEN_TOOLCHAIN_FILES",
    "RECEIPT_REL",
    "ToolchainReceipt",
    "__version__",
    "check_no_rustup_files",
    "ensure_toolchain_receipt",
    "read_toolchain_receipt",
    "rust_env",
]

_EXPORTS: dict[str, str] = {
    "FORBIDDEN_TOOLCHAIN_FILES": "livery.extensions.rust._toolchain",
    "RECEIPT_REL": "livery.extensions.rust._toolchain",
    "ToolchainReceipt": "livery.extensions.rust._toolchain",
    "check_no_rustup_files": "livery.extensions.rust._toolchain",
    "ensure_toolchain_receipt": "livery.extensions.rust._toolchain",
    "read_toolchain_receipt": "livery.extensions.rust._toolchain",
    "rust_env": "livery.extensions.rust._toolchain",
}


def __getattr__(name: str) -> object:
    """Serve a public helper lazily from ``livery.extensions.rust._toolchain``."""
    import importlib

    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(
            f"module 'livery.extensions.rust' has no attribute {name!r}"
        )
    return getattr(importlib.import_module(module), name)
