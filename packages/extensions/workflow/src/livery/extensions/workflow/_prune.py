"""``workflow.release.prune``: bounded forge release and package retention.

Deletes forge release entries (and their attached assets) and, when the
forge supports ``package_delete``, forge-hosted package versions beyond
the newest ``keep`` versions per workspace package. Git tags and git
history are never modified or rewritten.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from livery.extensions.workflow._release_driver import release_group
from livery.footman import doc, fail
from livery.forge import (
    Forge,
    ForgeError,
    PackageVersion,
    RegistryKind,
    Release,
    Repository,
    Unsupported,
)
from livery.workshop import (
    discover_packages,
    release_tag,
    this_forge,
    this_repository,
    workspace_root,
)

#: Default forge package ecosystems checked when the forge supports ``package_delete``.
DEFAULT_PACKAGE_KINDS: tuple[RegistryKind, ...] = ("python", "conan")

_NUMERIC_PREFIX_RE = re.compile(r"^v?(\d+(?:\.\d+)*)(.*)$")


@dataclass(frozen=True)
class PruneResult:
    """What a retention pass kept and deleted (or would delete on ``--dry-run``)."""

    releases_kept: tuple[str, ...]
    releases_deleted: tuple[str, ...]
    packages_kept: tuple[tuple[str, str, str], ...]
    packages_deleted: tuple[tuple[str, str, str], ...]
    dry_run: bool = False


def _normalised_name(name: str) -> str:
    """Normalise a distribution name per PEP 503 for cross-registry matching."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _version_sort_key(version: str) -> tuple[tuple[int, ...], int, str]:
    """Deterministic ordering key for SemVer / PEP 440 version strings.

    Numeric segments sort numerically; a final release sorts above a
    pre-release or dev version sharing the same numeric core; the raw
    version string breaks any remaining tie.
    """
    match = _NUMERIC_PREFIX_RE.match(version.strip())
    if match is None:
        return ((), 0, version)
    numeric = tuple(int(part) for part in match.group(1).split("."))
    suffix = match.group(2).strip()
    is_final = 1 if not suffix else 0
    return (numeric, is_final, version)


def _list_forge_packages(
    forge: Forge, owner: str, repo_name: str, kind: RegistryKind
) -> tuple[PackageVersion, ...]:
    """List forge *kind* packages for *owner*/*repo_name*, skipping unsupported."""
    try:
        return forge.admin.list_packages(owner, kind=kind, repo=repo_name)
    except Unsupported:
        return ()
    except ForgeError as error:
        if error.status in (404, 501):
            return ()
        raise


def prune_releases(
    repo: Repository,
    root: Path,
    *,
    forge: Forge | None = None,
    keep: int = 5,
    dry_run: bool = False,
    package_kinds: tuple[RegistryKind, ...] = DEFAULT_PACKAGE_KINDS,
) -> PruneResult:
    """Prune forge releases and forge-hosted package versions beyond *keep* per package.

    Only releases matching a discovered workspace package tag
    (``<pkg.path>/v<version>``) and forge packages matching a discovered
    workspace package name are eligible; unrelated releases and sibling
    repositories' packages are never touched. Git tags remain intact.
    """
    if keep < 1:
        fail(f"--keep must be at least 1 (got {keep})")
    packages = discover_packages(root)
    known_paths = {pkg.path for pkg in packages}
    known_names = {_normalised_name(pkg.name) for pkg in packages}

    grouped_releases: dict[str, list[tuple[str, Release]]] = {}
    for release in repo.release.list():
        parsed = release_tag(release.tag)
        if parsed is None:
            continue
        pkg_path, version = parsed
        if pkg_path not in known_paths:
            continue
        grouped_releases.setdefault(pkg_path, []).append((version, release))

    releases_kept: list[str] = []
    releases_deleted: list[str] = []
    for pkg_path in sorted(grouped_releases):
        ordered = sorted(
            grouped_releases[pkg_path],
            key=lambda item: (_version_sort_key(item[0]), item[1].tag),
            reverse=True,
        )
        for _ver, rel in ordered[:keep]:
            releases_kept.append(rel.tag)
        for _ver, rel in ordered[keep:]:
            if not dry_run:
                repo.release.delete(rel.tag)
            releases_deleted.append(rel.tag)

    packages_kept: list[tuple[str, str, str]] = []
    packages_deleted: list[tuple[str, str, str]] = []
    if forge is not None and forge.supports("package_delete"):
        for kind in package_kinds:
            listed = _list_forge_packages(forge, repo.owner, repo.name, kind)
            grouped_pkgs: dict[str, list[PackageVersion]] = {}
            for item in listed:
                norm = _normalised_name(item.name)
                if norm not in known_names:
                    continue
                grouped_pkgs.setdefault(norm, []).append(item)
            for norm in sorted(grouped_pkgs):
                ordered_pkgs = sorted(
                    grouped_pkgs[norm],
                    key=lambda item: (_version_sort_key(item.version), item.version),
                    reverse=True,
                )
                for item in ordered_pkgs[:keep]:
                    packages_kept.append((kind, item.name, item.version))
                for item in ordered_pkgs[keep:]:
                    if not dry_run:
                        forge.admin.delete_package_version(
                            repo.owner,
                            kind,
                            item.name,
                            item.version,
                            repo=repo.name,
                        )
                    packages_deleted.append((kind, item.name, item.version))

    return PruneResult(
        releases_kept=tuple(releases_kept),
        releases_deleted=tuple(releases_deleted),
        packages_kept=tuple(packages_kept),
        packages_deleted=tuple(packages_deleted),
        dry_run=dry_run,
    )


def render_prune_result(result: PruneResult) -> None:
    """Print a concise summary of a retention pass."""
    verb = "would delete" if result.dry_run else "deleted"
    if not result.releases_deleted and not result.packages_deleted:
        print(
            f"  prune: nothing to delete ({len(result.releases_kept)} release(s),"
            f" {len(result.packages_kept)} package version(s) kept)"
        )
        return
    if result.releases_deleted:
        print(
            f"  prune: {verb} {len(result.releases_deleted)} release(s)"
            f" (kept {len(result.releases_kept)}):"
        )
        for tag in result.releases_deleted:
            print(f"    {tag}")
    if result.packages_deleted:
        print(
            f"  prune: {verb} {len(result.packages_deleted)} package version(s)"
            f" (kept {len(result.packages_kept)}):"
        )
        for kind, name, version in result.packages_deleted:
            print(f"    [{kind}] {name}=={version}")


@release_group.task(name="prune")
def workflow_release_prune(
    keep: Annotated[
        int, doc("newest forge releases and package versions to retain per package")
    ] = 5,
    dry_run: Annotated[
        bool, doc("report what would be pruned without deleting anything")
    ] = False,
) -> None:
    """Prune old forge releases and forge package versions, keeping git tags intact."""
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    repo = this_repository(root)
    forge = this_forge(root)
    result = prune_releases(repo, root, forge=forge, keep=keep, dry_run=dry_run)
    render_prune_result(result)
