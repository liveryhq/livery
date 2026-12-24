"""The conan extension's names another extension reads to build against its packages.

The conan extension builds a member whose recipe, ``conanfile.py``,
names a reference into the conan cache, and releases it. An extension
whose builds link such a member reads six of its names. The
workspace's conan members resolve one another from their sources
through the conan workspace file at the root,
[livery.extensions.conan.WORKSPACE_FILE][], whose text
[livery.extensions.conan.workspace_file][] renders.
[livery.extensions.conan.workspace_aside][] hides that file for a
block, so a build in it resolves each member from the conan cache.
A release's build saves the package it created out of the cache with
[livery.extensions.conan.save_cache][], one file per host, and
[livery.extensions.conan.restore_from_releases][] restores a released
version from the member's release on the forge. A release's stamp
raises the floors a recipe declares on the members released with it
through [livery.extensions.conan.raise_floors][], a consumer's recipe
among them.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

# The literal-False spelling the checkers honour without importing
# `typing`: the names below are what a checker sees, and at runtime
# `__getattr__` serves each from its module when it is read, so importing
# this module loads none of the extension's modules.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.extensions.conan._consumer import (
        CONTAINER_CONAN as CONTAINER_CONAN,
    )
    from livery.extensions.conan._consumer import (
        CONTAINER_CONAN_COMMAND as CONTAINER_CONAN_COMMAND,
    )
    from livery.extensions.conan._consumer import (
        CONTAINER_WORKSPACE as CONTAINER_WORKSPACE,
    )
    from livery.extensions.conan._consumer import (
        check_rust_staticlib_closure as check_rust_staticlib_closure,
    )
    from livery.extensions.conan._consumer import (
        cmake_conan_environment as cmake_conan_environment,
    )
    from livery.extensions.conan._consumer import conan_home_dir as conan_home_dir
    from livery.extensions.conan._consumer import conan_tools as conan_tools
    from livery.extensions.conan._consumer import conan_version as conan_version
    from livery.extensions.conan._consumer import (
        container_conan_install as container_conan_install,
    )
    from livery.extensions.conan._consumer import (
        container_conan_wrapper as container_conan_wrapper,
    )
    from livery.extensions.conan._consumer import container_mounts as container_mounts
    from livery.extensions.conan._consumer import (
        container_workspace as container_workspace,
    )
    from livery.extensions.conan._consumer import (
        derive_conan_settings as derive_conan_settings,
    )
    from livery.extensions.conan._consumer import install_consumer as install_consumer
    from livery.extensions.conan._consumer import rust_build_env as rust_build_env
    from livery.extensions.conan._consumer import rust_crt_mode as rust_crt_mode
    from livery.extensions.conan._consumer import (
        validate_rust_profile as validate_rust_profile,
    )
    from livery.extensions.conan._consumer import (
        verify_pkgconfig_outputs as verify_pkgconfig_outputs,
    )
    from livery.extensions.conan._consumer import write_script as write_script
    from livery.extensions.conan._package import WORKSPACE_FILE as WORKSPACE_FILE
    from livery.extensions.conan._package import (
        conan_requirements as conan_requirements,
    )
    from livery.extensions.conan._package import (
        names_a_reference as names_a_reference,
    )
    from livery.extensions.conan._package import raise_floors as raise_floors
    from livery.extensions.conan._package import (
        restore_from_releases as restore_from_releases,
    )
    from livery.extensions.conan._package import save_cache as save_cache
    from livery.extensions.conan._package import workspace_aside as workspace_aside
    from livery.extensions.conan._package import workspace_file as workspace_file

__version__: str = _distribution_version("livery-extensions-conan")

__all__ = [
    "CONTAINER_CONAN",
    "CONTAINER_CONAN_COMMAND",
    "CONTAINER_WORKSPACE",
    "WORKSPACE_FILE",
    "__version__",
    "check_rust_staticlib_closure",
    "cmake_conan_environment",
    "conan_home_dir",
    "conan_requirements",
    "conan_tools",
    "conan_version",
    "container_conan_install",
    "container_conan_wrapper",
    "container_mounts",
    "container_workspace",
    "derive_conan_settings",
    "install_consumer",
    "names_a_reference",
    "raise_floors",
    "restore_from_releases",
    "rust_build_env",
    "rust_crt_mode",
    "save_cache",
    "validate_rust_profile",
    "verify_pkgconfig_outputs",
    "workspace_aside",
    "workspace_file",
    "write_script",
]

# The module each lazily served name lives in.
_EXPORTS: dict[str, str] = {
    "CONTAINER_CONAN": "livery.extensions.conan._consumer",
    "CONTAINER_CONAN_COMMAND": "livery.extensions.conan._consumer",
    "CONTAINER_WORKSPACE": "livery.extensions.conan._consumer",
    "WORKSPACE_FILE": "livery.extensions.conan._package",
    "check_rust_staticlib_closure": "livery.extensions.conan._consumer",
    "cmake_conan_environment": "livery.extensions.conan._consumer",
    "conan_home_dir": "livery.extensions.conan._consumer",
    "conan_requirements": "livery.extensions.conan._package",
    "conan_tools": "livery.extensions.conan._consumer",
    "conan_version": "livery.extensions.conan._consumer",
    "container_conan_install": "livery.extensions.conan._consumer",
    "container_conan_wrapper": "livery.extensions.conan._consumer",
    "container_mounts": "livery.extensions.conan._consumer",
    "container_workspace": "livery.extensions.conan._consumer",
    "derive_conan_settings": "livery.extensions.conan._consumer",
    "install_consumer": "livery.extensions.conan._consumer",
    "names_a_reference": "livery.extensions.conan._package",
    "raise_floors": "livery.extensions.conan._package",
    "restore_from_releases": "livery.extensions.conan._package",
    "rust_build_env": "livery.extensions.conan._consumer",
    "rust_crt_mode": "livery.extensions.conan._consumer",
    "save_cache": "livery.extensions.conan._package",
    "validate_rust_profile": "livery.extensions.conan._consumer",
    "verify_pkgconfig_outputs": "livery.extensions.conan._consumer",
    "workspace_aside": "livery.extensions.conan._package",
    "workspace_file": "livery.extensions.conan._package",
    "write_script": "livery.extensions.conan._consumer",
}


def __getattr__(name: str) -> object:
    """Serve a public name from its module, each time it is read.

    The value is never kept here, so a test that patches the name in
    its module is read through.
    """
    import importlib

    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(
            f"module 'livery.extensions.conan' has no attribute {name!r}"
        )
    return getattr(importlib.import_module(module), name)
