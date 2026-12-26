"""Tier-1 isolated Conan publisher.

Runs inside ``python -I -m livery.workshop._publish_entry`` without
importing ``setup.sh``, ``tasks.py``, or ``.repo.env``. Remote targets
provision ``conan`` from ``toolroom.lock`` into a job-local ``CONAN_HOME``
before probing or uploading saved cache archives collected in ``dist/``.
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import livery.toolroom.tools as tools
from livery.extensions.conan import _package
from livery.footman import fail

if TYPE_CHECKING:
    from livery.forge import Registry
    from livery.workshop import Package, RegistryTarget

_CONAN_SETUP_LOCK = threading.Lock()


class ConanIsolatedPublisher:
    """``livery.workshop.IsolatedPublisher`` implementation for Conan packages."""

    ecosystem: str = "conan"

    def is_publishable(self, package: Package) -> bool:
        """Return True when *package* publishes a Conan recipe reference."""
        return package.publish and _package.names_a_reference(package)

    def _ensure_isolated_conan(self, root: Path) -> None:
        """Isolate ``CONAN_HOME`` and ensure locked ``conan`` is materialised."""
        from livery.workshop import materialise, try_deployed_tool

        with _CONAN_SETUP_LOCK:
            if "CONAN_HOME" not in os.environ:
                home_dir = tempfile.mkdtemp(prefix="livery-t1-conan-")
                atexit.register(shutil.rmtree, home_dir, True)
                os.environ["CONAN_HOME"] = home_dir
            if (
                tools.Tool.is_live(tools.conan)
                and try_deployed_tool(root, "conan") is None
            ):
                materialise(root, ("conan",))

    def registry_for(
        self, root: Path, package: Package, targets: tuple[RegistryTarget, ...]
    ) -> Registry:
        """Build a `Registry` probe over Conan remotes, folders, and releases."""
        from livery.workshop import CompositeRegistry, ReleaseRegistry

        if not targets:
            fail(f"{package.name}: no Conan registry target configured")
        if any(not target.releases and not target.local for target in targets):
            self._ensure_isolated_conan(root)
        probes: list[Registry] = [
            ReleaseRegistry(root, target=target)
            if target.releases
            else _package.ConanRegistry(target, root=root)
            for target in targets
        ]
        return probes[0] if len(probes) == 1 else CompositeRegistry(probes)

    def validate_wave(
        self,
        root: Path,
        packages: tuple[Package, ...],
        targets: tuple[RegistryTarget, ...],
        manifest: Mapping[str, str],
    ) -> None:
        """Refuse pre-wave when any Conan package lacks a saved cache in ``dist/``."""
        del root, targets
        for package in packages:
            version = manifest[package.name]
            if not _package.collected_caches(package, version):
                expected = _package.cache_name(package.name, version)
                fail(
                    f"{package.name}: dist/ holds no saved conan cache for"
                    f" {version} (expected {expected})"
                )

    def upload(
        self,
        package: Package,
        root: Path,
        *,
        version: str,
        target: RegistryTarget,
    ) -> bool:
        """Restore saved cache archives and upload *package* to *target*."""
        if target.read_only or target.releases:
            return False
        self._ensure_isolated_conan(root)
        effective = replace(target, url=target.publish_url or target.url)
        return _package.publish_artifact(
            package,
            root,
            version=version,
            target=effective,
            prebuilt=True,
        )


def isolated_publisher(package: Package) -> ConanIsolatedPublisher | None:
    """Query answer for ``publish.isolated`` on Conan packages."""
    return ConanIsolatedPublisher() if _package.names_a_reference(package) else None
