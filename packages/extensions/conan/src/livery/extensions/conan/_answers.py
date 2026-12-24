"""The conan extension's answers about a package, from its recipe."""

from __future__ import annotations

from typing import TYPE_CHECKING

from livery.extensions.conan import _package

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from livery.workshop import ManifestEdge, Package, RequirementWriter


def current_version(package: Package) -> str:
    """The version the recipe's ``version`` attribute declares.

    A consumer's recipe, one that names no reference, declares no
    version: it answers empty, which leaves the version to the set's
    other answers.
    """
    if not _package.names_a_reference(package):
        return ""
    return _package.current_version(package)


def version_files(package: Package) -> tuple[Path, ...]:
    """The recipe, ``conanfile.py``, the one file the version lives in.

    Empty for a consumer's recipe, one that names no reference: no
    version lives in it.
    """
    if not _package.names_a_reference(package):
        return ()
    return tuple(_package.stamp_version(package).homes())


def requirements(package: Package) -> Mapping[str, str]:
    """The conan references the recipe requires, each name to its version range."""
    return _package.declared_requirements(package)


def manifest_edges(package: Package) -> tuple[ManifestEdge, ...]:
    """Sibling edges extracted from *package*'s ``conanfile.py``."""
    return _package.manifest_edges(package)


def requirement_writers(package: Package) -> tuple[RequirementWriter, ...]:
    """The recipe's writer of a requirement on a sibling that is a conan package."""
    del package
    return (_package.declare_requirement,)


#: The ecosystem a conan package is released to, as the ``distributions``
#: query names it.
ECOSYSTEM = "conan"


def distributions(package: Package) -> tuple[tuple[str, str], ...]:
    """The conan package the recipe releases, as its ecosystem and its name.

    A recipe that declares both ``name`` and ``version`` names a
    reference and releases the package; a consumer's recipe,
    requirements alone, releases nothing, so it answers empty.
    """
    if not _package.names_a_reference(package):
        return ()
    return ((ECOSYSTEM, package.name),)


def registry(package: Package) -> _package.ConanRegistry | None:
    """The conan target the recipe's package goes to, as a probe of its versions.

    The target is the one the registry ladder resolves for conan in the
    package's workspace ([livery.workshop.registry][]): a conan remote,
    a folder, or the forge's releases. A consumer's recipe releases
    nothing, so it answers None.
    """
    if not _package.names_a_reference(package):
        return None
    from livery.workshop import registry as resolved

    root = package.root
    return _package.ConanRegistry(resolved(root, ECOSYSTEM), root=root)


def package_type_option(directory: Path) -> str | None:
    """Read the ``package-type`` birth option back from ``conanfile.py``."""
    import re

    recipe = directory / "conanfile.py"
    if not recipe.is_file():
        return None
    match = re.search(
        r"""^\s*package_type\s*=\s*["']([^"']+)["']""",
        recipe.read_text("utf-8"),
        flags=re.MULTILINE,
    )
    return match.group(1) if match else None
