"""Tier-1 isolated Cargo publisher (pure Python + stdlib HTTP).

Runs inside ``python -I -m livery.workshop._publish_entry`` without
importing ``setup.sh``, ``tasks.py``, ``.repo.env``, or running ``cargo``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from livery.extensions.rust import _answers, _manifest
from livery.extensions.rust._cargo_registry import (
    CargoSparseRegistry,
    exchange_crates_io_oidc_token,
    is_crates_io_url,
    put_crate_new,
)
from livery.footman import fail

if TYPE_CHECKING:
    from livery.forge import Registry
    from livery.workshop import Package, RegistryTarget

_CRATES_IO_BOOTSTRAP_HELP = (
    "crates.io RFC 3691 requires a crate to exist before a Trusted Publisher"
    " can be linked, so oidc = true cannot upload an initial 0.1.0 release"
    " for uncreated crate(s): {crates}.\n"
    "  Bootstrap once:\n"
    "    1. Create a scoped crates.io API token at https://crates.io/settings/tokens\n"
    "    2. Store it as CARGO_REGISTRY_TOKEN in the 'publish' environment\n"
    "    3. Re-run the release (publish falls back to CARGO_REGISTRY_TOKEN for 0.1.0)\n"
    "    4. Link the Trusted Publisher on crates.io and delete CARGO_REGISTRY_TOKEN"
)


class CargoIsolatedPublisher:
    """``livery.workshop.IsolatedPublisher`` implementation for Cargo crates."""

    ecosystem: str = _answers.ECOSYSTEM

    def __init__(self) -> None:
        self._uncreated_crates: set[str] = set()
        self._validated = False

    def is_publishable(self, package: Package) -> bool:
        """Return False when ``publish = false`` in workshop or Cargo."""
        return _answers.is_cargo_publishable(package)

    def registry_for(
        self, root: Path, package: Package, targets: tuple[RegistryTarget, ...]
    ) -> Registry:
        """Build a `CompositeRegistry` over Cargo sparse and release stores."""
        from livery.workshop import CompositeRegistry, ReleaseRegistry

        crate_name = _manifest.crate_name_of(package)
        aliases = {package.name: crate_name} if package.name != crate_name else None
        probes: list[Registry] = [
            ReleaseRegistry(root, target=target)
            if target.releases
            else CargoSparseRegistry(target.url, token=target.token, aliases=aliases)
            for target in targets
        ]
        if not probes:
            fail(f"{package.name}: no Cargo registry target configured")
        return probes[0] if len(probes) == 1 else CompositeRegistry(probes)

    def validate_wave(
        self,
        root: Path,
        packages: tuple[Package, ...],
        targets: tuple[RegistryTarget, ...],
        manifest: Mapping[str, str],
    ) -> None:
        """Refuse pre-wave if OIDC targets uncreated ``crates.io`` crates."""
        del root, manifest
        self._uncreated_crates.clear()
        self._validated = True
        oidc_crates_io = [
            target
            for target in targets
            if not target.releases
            and target.oidc
            and is_crates_io_url(target.url or target.publish_url)
        ]
        if not oidc_crates_io:
            return

        uncreated: list[str] = []
        for target in oidc_crates_io:
            probe = CargoSparseRegistry(
                target.url or "https://index.crates.io/", token=target.token
            )
            for package in packages:
                crate = _manifest.crate_name_of(package)
                if not probe.versions(crate):
                    self._uncreated_crates.add(crate)
                    if crate not in uncreated:
                        uncreated.append(crate)

        if not uncreated:
            return

        bootstrap_token = os.environ.get("CARGO_REGISTRY_TOKEN", "").strip()
        if not bootstrap_token and not any(t.token for t in oidc_crates_io):
            fail(_CRATES_IO_BOOTSTRAP_HELP.format(crates=", ".join(uncreated)))

    def upload(
        self,
        package: Package,
        root: Path,
        *,
        version: str,
        target: RegistryTarget,
    ) -> bool:
        """Upload SHA-256-verified ``.crate`` + metadata JSON to Cargo HTTP *target*."""
        del root
        if target.read_only or target.releases:
            return False

        crate = _manifest.crate_name_of(package)
        dist = package.directory / "dist"
        crate_path = dist / f"{crate}-{version}.crate"
        meta_path = dist / f"{crate}-{version}.cargo-publish.json"
        if not crate_path.is_file():
            fail(f"{package.name}: missing built crate archive {crate_path}")
        if not meta_path.is_file():
            fail(f"{package.name}: missing Cargo publish metadata {meta_path}")

        publish_url = target.publish_url or target.url
        token = target.token
        if target.oidc:
            if is_crates_io_url(publish_url) and crate in self._uncreated_crates:
                token = os.environ.get("CARGO_REGISTRY_TOKEN", "").strip() or token
                if not token:
                    fail(_CRATES_IO_BOOTSTRAP_HELP.format(crates=crate))
            else:
                token = exchange_crates_io_oidc_token(
                    publish_url,
                    audience=target.audience or "crates.io",
                )

        return put_crate_new(
            publish_url,
            metadata_bytes=meta_path.read_bytes(),
            crate_bytes=crate_path.read_bytes(),
            token=token,
            package_name=package.name,
        )


def publish_artifact(
    package: Package,
    root: Path,
    *,
    version: str,
    target: RegistryTarget,
) -> bool:
    """Upload *package* at *version* to Cargo *target* (HTTP or releases)."""
    if target.read_only:
        return False
    if target.releases:
        from livery.workshop import upload_release_assets

        crate = _manifest.crate_name_of(package)
        dist = package.directory / "dist"
        files = [
            path
            for path in (
                dist / f"{crate}-{version}.crate",
                dist / f"{crate}-{version}.cargo-publish.json",
            )
            if path.is_file()
        ]
        if not files:
            fail(f"{package.name}: no Cargo distributions in {dist}")
        return upload_release_assets(
            root, package=package, version=version, files=files
        )
    publisher = CargoIsolatedPublisher()
    publisher.validate_wave(root, (package,), (target,), {package.name: version})
    return publisher.upload(package, root, version=version, target=target)


def isolated_publisher(package: Package) -> CargoIsolatedPublisher | None:
    """Query answer for ``publish.isolated`` on Rust packages."""
    return CargoIsolatedPublisher() if _answers.is_cargo_publishable(package) else None
