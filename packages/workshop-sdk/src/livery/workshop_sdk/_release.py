"""Where a workspace publishes, and the files it keeps on its releases."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol

from livery.workshop_sdk._asking import ask_workspace, paths, strings
from livery.workshop_sdk._host import ask
from livery.workshop_sdk._packages import Package
from livery.workshop_sdk._queries import Query
from livery.workshop_sdk._registries import RegistryTarget


def resolve_registries(root: Path, kind: str) -> tuple[RegistryTarget, ...]:
    """Every place the workspace at *root* publishes artifacts of *kind* to."""
    return tuple(ask_workspace("registry-targets", root, kind=kind))


def registry(root: Path, kind: str) -> RegistryTarget:
    """The first place the workspace at *root* publishes artifacts of *kind* to.

    Raises:
        ValueError: When the workspace publishes none of that kind.
    """
    targets = resolve_registries(root, kind)
    if not targets:
        raise ValueError(f"the workspace publishes no {kind} artifacts")
    return targets[0]


class ReleaseRegistry:
    """Read which versions of a package the forge's releases serve.

    A version counts once its release carries a sealed manifest that
    names the package and the version.
    """

    def __init__(self, root: Path, *, target: RegistryTarget) -> None:
        self._root = root
        self._target = target

    def versions(self, name: str) -> tuple[str, ...]:
        """Every version of *name* the releases serve."""
        return strings(
            ask_workspace(
                "release-versions", self._root, name=name, target=self._target
            )
        )


def upload_release_assets(
    root: Path,
    *,
    package: Package,
    version: str,
    files: Sequence[Path],
    body: str = "",
    content_types: Mapping[str, str] | None = None,
) -> bool:
    """Attach *files* and a sealed manifest to the release of *package* at *version*.

    Args:
        root: The workspace.
        package: The package released.
        version: The version.
        files: What to attach.
        body: The release's text, when the release is made here.
        content_types: The media type of a file, by its name.

    Returns:
        Whether anything was attached; False when the release already
        held every file.
    """
    return bool(
        ask_workspace(
            "attach-release-files",
            root,
            package=package,
            version=version,
            files=[str(file) for file in files],
            body=body,
            content_types=dict(content_types or {}),
        )
    )


def restore_release_assets(
    root: Path,
    *,
    kind: str,
    package_name: str,
    version: str,
    dest: Path,
    wanted_names: Sequence[str] = (),
    target: RegistryTarget | None = None,
) -> tuple[Path, ...]:
    """Download the files of a release into *dest*, each checked against its manifest.

    Args:
        root: The workspace.
        kind: The kind of artifact, which names the place to read.
        package_name: The package's name.
        version: The version.
        dest: The directory to write to.
        wanted_names: The files wanted; every file when empty.
        target: The place to read, when it is not the workspace's own.

    Returns:
        The files written.
    """
    return paths(
        ask_workspace(
            "restore-release-files",
            root,
            kind=kind,
            package_name=package_name,
            version=version,
            dest=str(dest),
            wanted_names=list(wanted_names),
            target=target,
        )
    )


class ReleaseNotes(Protocol):
    """What a release-notes provider answers."""

    def entry(self, root: Path, package: Package, version: str = "") -> str:
        """The notes the commits since *package*'s last release earn.

        Headed by *version* when one is given, as unreleased otherwise;
        empty when nothing unreleased touches the package.
        """
        ...

    def record(self, package: Package, version: str, entry: str) -> list[str]:
        """Write *version*'s *entry* into *package*'s history.

        An empty *entry* records a placeholder for a person to write.
        Returns the files changed, each with a note for the reader,
        empty when the history already holds the version's entry.
        """
        ...

    def verify(self, package: Package, version: str) -> list[str]:
        """The problems with *version*'s recorded notes; empty when sound."""
        ...


RELEASE_NOTES: Query[ReleaseNotes | None] = Query("release-notes")
"""The query the extension that writes the release history answers."""


def release_notes(root: Path) -> ReleaseNotes | None:
    """What writes the release notes of *root*; ``None`` when no extension does."""
    return ask(root, RELEASE_NOTES)
