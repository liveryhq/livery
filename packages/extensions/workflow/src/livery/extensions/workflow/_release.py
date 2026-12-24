"""The release train's verbs: prepare helper, the driver, and verify.

``prepare_release`` stamps a version into native manifests and
changelog files idempotently for the release train. ``fm release.verify``
runs a member's verify phase: its latest released version installed
alone and tested at the release tag.
``fm release.driver`` installs a released workshop driver for recovery
re-dispatches.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated

import livery.toolroom.tools as tools
import livery.workshop as workshop
from livery import git
from livery.footman import Failed, doc, fail, group
from livery.workshop import (
    NO_RELEASE_NOTES_PROVIDER,
    Package,
    derive_version,
    discover_packages,
    workspace_root,
)

release = group("release", help="The release train's CI entries")

_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")


def stamp_if_served(
    package: Package,
    root: Path,
    version: str,
    *,
    floors: Mapping[str, str] | None = None,
) -> list[str]:
    """Stamp *package*, skipping ``publish = false`` members without a stamp step."""
    try:
        return workshop.stamp_package(package, root, version, floors=floors)
    except Failed as error:
        if not package.publish and "add no step to the stamp phase" in str(error):
            return []
        raise


def build_if_served(package: Package, root: Path) -> None:
    """Build release artifacts for *package*, skipping unserved ``publish = false``."""
    try:
        workshop.build_release(package, root)
    except Failed as error:
        msg = str(error)
        if not package.publish and (
            "add no step to the build phase" in msg or "provide no build output" in msg
        ):
            return
        raise


def _root() -> Path:
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    return root


def _last_released(root: Path, package: Package) -> str:
    """The newest released version *package*'s tags carry, or empty.

    Tags are the release identity and its receipt; a stamped version
    without its tag is an unfinished release, not a finished one.
    """
    from livery.workshop import latest_released

    return latest_released(git.tags(root)).get(package.path, "")


def prepare_release(root: Path, path: str, version: str = "") -> list[str]:
    """Stamp a release into *path*'s places; what changed.

    Without *version*, it is derived from the conventional commits
    under the package's paths since its last release tag
    (livery.workshop._versions), and the release notes provider
    writes the entry the commits earn. A given *version* wins and
    gets an empty entry for the human to write. With no provider
    mounted, the version is stamped and no notes are written.
    Idempotent either way: a place already carrying the version is
    left alone.
    """
    discovered = discover_packages(root)
    packages = {package.path: package for package in discovered}
    by_member = {package.member: package for package in discovered}
    package = packages.get(path) or by_member.get(path)
    if package is None:
        fail(f"{path} is not a workspace package")
    entry_body = ""
    notes = workshop.release_notes(root)
    if not version:
        derived = derive_version(root, package)
        released = _last_released(root, package)
        if not derived or derived == released:
            # The derivation answers with the last tag's version when
            # nothing unreleased touches the package. The tag is the
            # receipt (never the stamped pyproject: a stamp can land
            # without its release cutting, and judging by it would
            # strand that release forever). Releasing again would
            # republish the same code under a version the index
            # already has.
            print(f"  nothing to release: no unreleased commits touch {path}")
            return []
        version = derived
        entry_body = notes.entry(root, package, version) if notes else ""
        since = released or "the beginning"
        print(f"  derived {version} from the commits since {since}")
    if not _SEMVER_RE.fullmatch(version):
        fail(f"version {version!r} is not <major>.<minor>.<patch>")
    if notes and not entry_body and version != _last_released(root, package):
        # An explicitly passed version regenerates a stranded entry
        # too: the driver hands prepare the derived version, and a
        # heading without its tag under-documents what actually
        # ships either way.
        entry_body = notes.entry(root, package, version)
        if not entry_body:
            entry_body = (
                f"## [{version}]\n\n### Changed\n\n"
                "- Raise workspace sibling dependency bounds."
            )
    changed = stamp_if_served(package, root, version)
    if notes is not None:
        changed += notes.record(package, version, entry_body)
    else:
        print(f"  {NO_RELEASE_NOTES_PROVIDER}")
    lock = root / "uv.lock"
    if changed and lock.is_file():
        # The lock records every member's version, so a stamp without
        # a refresh leaves the lock claiming the old one: the first
        # sync after the release rewrites it, and the dirty tree then
        # blocks the train's own re-run. Refreshing here puts the lock
        # line inside the commit that stamps the version.
        before_lock = lock.read_bytes()
        result = tools.uv.opts(cwd=root, nofail=True, recorded=False)("lock")
        if result.code != 0:
            fail(
                f"uv lock after stamping {version} failed:"
                f"\n{result.stdout}{result.stderr}"
            )
        if lock.read_bytes() != before_lock:
            changed.append("uv.lock")
    return changed


@release.task(name="verify")
def release_verify(
    member: Annotated[str, doc("the member's directory under packages/")],
    *,
    python: Annotated[
        str, doc("the interpreter version for the plain environment")
    ] = "",
    extras: Annotated[str, doc("extras to install with the wheel, comma-joined")] = "",
    report: Annotated[
        bool, doc("file or extend the marker issue on red; the default inside CI")
    ] = False,
) -> None:
    """Verify a member's latest released wheel against its own tests.

    The member's verify phase: the pairing a consumer gets, the wheel
    the registry serves installed into a plain environment beside the
    tests at the release tag, imported from site-packages. The scheduled
    trigger schedules it through ``[[ci.tasks]]``; by hand it answers
    the same. A red verification fails, and inside CI (or with
    ``--report``) files or extends the marker issue through the forge
    first.
    """
    import sys

    from livery.extensions.workflow._verify import verify_flow
    from livery.forge import SimpleRegistry
    from livery.workshop import ci_run as run_context
    from livery.workshop import resolve_registry

    root = _root()
    discovered = discover_packages(root)
    packages = {p.member: p for p in discovered}
    by_path = {p.path: p for p in discovered}
    package = packages.get(member) or by_path.get(member)
    if package is None:
        fail(
            f"no member {member!r} in workspace; the members are"
            f" {', '.join(sorted(packages)) or 'none'}"
        )
    # The target's url is the read index itself, the wave's probe
    # reads it the same way; the install points uv at the same index.
    target = resolve_registry(root, "python")
    registry = SimpleRegistry(target.url, token=target.token)
    repo = None
    if report or run_context() is not None:
        from livery.workshop import this_repository

        repo = this_repository(root)
    verify_flow(
        root,
        package,
        python=python or f"{sys.version_info.major}.{sys.version_info.minor}",
        registry=registry,
        index=target.url,
        extras=extras,
        repo=repo,
    )


@release.task(name="driver", hidden=True)
def release_driver(
    workshop: Annotated[
        str,
        doc(
            "a released livery-workshop version to drive the wave; empty keeps"
            " the checkout's"
        ),
    ] = "",
) -> None:
    """Install the released workshop *workshop* names over the checkout's own.

    The wave's recovery for a run whose own workshop was the fault: a
    re-dispatch names a released driver, and this step installs it
    before the wave's verbs run, so they run under it. Empty, the
    checkout's workshop drives the wave and nothing is installed; a
    re-run then does what the first run did.
    """
    import livery.toolroom.tools as tools

    if not workshop:
        print("  driver: the checkout's own workshop drives the wave")
        return
    from livery.workshop import DRIVER_DIST, validate_workshop_version

    try:
        safe_version = validate_workshop_version(workshop)
    except ValueError as error:
        fail(str(error))

    tools.uv(
        "pip",
        "install",
        "--refresh-package",
        DRIVER_DIST,
        f"{DRIVER_DIST}=={safe_version}",
    )
    print(f"  driver: {DRIVER_DIST} {safe_version} installed over the checkout's")
