"""The conan environment a nanobind build takes, and the Linux build container's.

Delegates to the shared Conan consumer helpers in
``livery.extensions.conan`` while preserving ``_container``'s public names
for tests and callers.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import livery.extensions.conan as conan

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

#: Where a Linux build container keeps the conan it installs for itself.
CONTAINER_CONAN: str = conan.CONTAINER_CONAN

#: What a Linux build container runs as ``conan``.
CONTAINER_CONAN_COMMAND: str = conan.CONTAINER_CONAN_COMMAND

#: Where a Linux build container finds the conan workspace file.
CONTAINER_WORKSPACE: str = conan.CONTAINER_WORKSPACE


def conan_environment(root: Path) -> dict[str, str]:
    """The variables a native build takes from the store; a caller's own win."""
    return conan.cmake_conan_environment(
        root,
        tools_fn=conan_tools,
        version_fn=conan_version,
    )


def conan_version(root: Path, conan_dir: str) -> str:
    """The version of the conan a build uses: the receipt's, else the binary's own."""
    return conan.conan_version(root, conan_dir)


def container_conan_install(version: str, *, uv: str = "uv") -> str:
    """The shell line a Linux build container runs before any wheel builds."""
    return conan.container_conan_install(version, uv=uv)


def container_conan_wrapper(
    conan_bin: str = f"{CONTAINER_CONAN}/bin/conan",
) -> str:
    """The script a Linux build container runs as ``conan``: *conan_bin*, then chown."""
    return conan.container_conan_wrapper(conan_bin)


def write_script(path: str, text: str) -> str:
    """The shell line that writes *text* to *path* as an executable script."""
    return conan.write_script(path, text)


def container_workspace(root: Path) -> Path | None:
    """The conan workspace file a Linux build container mounts; None without one."""
    return conan.container_workspace(root)


def container_mounts(paths: Sequence[Path]) -> str:
    """The docker arguments that mount each of *paths* at its own path."""
    return conan.container_mounts(paths)


def conan_tools(root: Path) -> tuple[str, str, str]:
    """The provider file, conan's directory, and why either is missing."""
    return conan.conan_tools(root, require_provider=True, caller="nanobind")
