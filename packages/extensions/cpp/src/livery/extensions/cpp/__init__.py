"""Public host compiler and linker helpers exported by the ``cpp`` extension.

Extensions whose toolchains link native binaries through the host C/C++
toolchain (such as ``rust``) reach [livery.extensions.cpp.cxx_stdlib][],
[livery.extensions.cpp.toolchain_env][], and
[livery.extensions.cpp.vswhere_path][] here without crossing private
module boundaries.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.extensions.cpp._toolchain import cxx_stdlib as cxx_stdlib
    from livery.extensions.cpp._toolchain import toolchain_env as toolchain_env
    from livery.extensions.cpp._toolchain import vswhere_path as vswhere_path

__version__: str = _distribution_version("livery-extensions-cpp")

__all__ = [
    "__version__",
    "cxx_stdlib",
    "toolchain_env",
    "vswhere_path",
]

_EXPORTS: dict[str, str] = {
    "cxx_stdlib": "livery.extensions.cpp._toolchain",
    "toolchain_env": "livery.extensions.cpp._toolchain",
    "vswhere_path": "livery.extensions.cpp._toolchain",
}


def __getattr__(name: str) -> object:
    """Serve a public helper lazily from ``livery.extensions.cpp._toolchain``."""
    import importlib

    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(
            f"module 'livery.extensions.cpp' has no attribute {name!r}"
        )
    return getattr(importlib.import_module(module), name)
