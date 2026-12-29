"""Record a version's release artifacts, one per host, by downloading them.

A tool read from a forge tier has a release with one asset per host,
and node publishes one build per host under its own release index.
The record needs the asset's URL and its sha256 for every host before
the store can supply the version, and the only honest hash is the hash
of bytes the bench had: each asset is picked for its host from the
release's asset list, downloaded once, hashed, landed in the bench's
store so the ingest verification stages it without a second download,
and written on the version line as `artifacts[host]`.

A host the release publishes no asset for is absent from the version:
not a hole, not a refusal. A tool on a package tier (PyPI, npm) has no
artifacts to record, since its installer supplies it.

`fm toolroom.artifacts <tool>` records a version already read; the
assembler calls the same function for every fresh version of a
forge-tier tool.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from livery.toolroom import HOSTS

if TYPE_CHECKING:
    from livery.toolroom import Record, Store
    from livery.toolroom_registry._drivers import Driver
    from livery.toolroom_registry._verify import VerifierRunner

FORGE_TIERS = ("github", "gitlab", "gitea", "bun")
"""The provision tiers whose releases publish per-host assets on a forge."""

ASSET_TIERS = (*FORGE_TIERS, "nodejs", "dotnet")
"""Every tier a version's artifacts can be recorded from: the forges,
node's own release index, and Microsoft's for the .NET SDK."""


class ArtifactError(Exception):
    """A version's artifacts could not be recorded; the message says why."""


class VerificationRejectedError(ArtifactError):
    """An artifact failed origin pinning or its record's `verify` rule."""


@dataclass(frozen=True)
class Recorded:
    """What one version's artifact step found.

    Attributes:
        version: The version recorded.
        found: Per host, the asset's name and its size in bytes.
        absent: The hosts the release publishes no asset for.
    """

    version: str
    found: dict[str, tuple[str, int]]
    absent: tuple[str, ...]

    def lines(self, name: str) -> list[str]:
        """The step as report lines, one per host."""
        out = [f"  {name} {self.version}: {len(self.found)} artifact(s) recorded"]
        for host, (asset, size) in self.found.items():
            out.append(f"    {host}: {asset} ({size // 1024} KB)")
        if self.absent:
            out.append(f"    no asset for {', '.join(self.absent)}")
        return out


def forge_of(driver: Driver) -> str:
    """The forge to list assets from, or empty for a tier that is not a forge."""
    kind = driver.provision.kind
    if kind not in FORGE_TIERS:
        return ""
    return kind if kind in ("gitlab", "gitea") else "github"


def lists_assets(driver: Driver) -> bool:
    """Whether the driver's tier publishes per-host assets to record."""
    return driver.provision.kind in ASSET_TIERS


def _fetch(url: str) -> bytes:
    """The bytes at *url*, retried on a transient failure; the seam a test replaces."""
    from livery.toolroom import fetch_bytes

    return fetch_bytes(url, connect_timeout=10.0, transfer_timeout=600.0)


def record_version(
    record: Record,
    driver: Driver,
    version: str,
    tag: str,
    *,
    store: Store,
    hosts: tuple[str, ...] = HOSTS,
    runner: VerifierRunner | None = None,
    now: datetime | None = None,
) -> tuple[Record, Recorded]:
    """*record* with *version*'s artifacts for every host that has an asset.

    Lists the release at *tag* (the version when the tag is empty),
    picks one asset per host, enforces `allowed-origins`, downloads and
    hashes each, verifies each against `record.verify`, lands the bytes
    in *store*, and writes the artifacts, `published-at`, and
    `provenance` on the version line. Hosts already recorded on the
    version are left as they are. The record's `hosts` gains every host
    recorded. The record validates itself as it is rebuilt, so a layout
    the record lacks refuses here, naming what is missing, and never on
    disk.

    Raises:
        VerificationRejectedError: when an artifact URL falls outside
            `allowed-origins` or fails `record.verify`.
        ArtifactError: for a driver on a package tier, a version the
            record does not track, a release with no asset for any
            host, or a host whose deployment does not resolve whole.
    """
    from livery.toolroom import Artifact, RecordError
    from livery.toolroom_registry import _provision, _verify

    if not lists_assets(driver):
        raise ArtifactError(
            f"{record.name} is read from the {driver.provision.kind!r} tier, which"
            " has no release assets to record; its installer supplies it"
        )
    if version not in {delta.version for delta in record.deltas}:
        raise ArtifactError(f"{record.name} does not track {version}")
    universal = ""
    if driver.provision.asset:
        # One file for every host, at a versioned address the release
        # lists no asset for: no listing is asked for and no host is
        # absent.
        universal = driver.provision.asset.format(
            repo=driver.provision.repo, tag=tag or version
        )
        assets = [(universal.rsplit("/", 1)[-1], universal)]
    elif driver.provision.kind in ("nodejs", "dotnet"):
        from livery.toolroom_registry._toolfetch import dotnet_assets, nodejs_assets

        assets = (
            nodejs_assets(version)
            if driver.provision.kind == "nodejs"
            else dotnet_assets(version)
        )
    else:
        forge = forge_of(driver)
        assets = _assets(record.name, forge, driver.provision.repo, version, tag)
    delta = record.delta_for(version)
    artifacts = dict(delta.artifacts)
    found: dict[str, tuple[str, int]] = {}
    absent: list[str] = []
    per_host_prov: dict[str, dict[str, Any]] = {}
    stamp = (now or datetime.now(tz=UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    for host in hosts:
        if host in artifacts:
            continue
        try:
            asset, url = (
                assets[0] if universal else _provision._pick_asset(assets, host=host)
            )
        except _provision.ProvisionError:
            absent.append(host)
            continue
        from livery.toolroom import FetchError, origin_matches

        if record.allowed_origins and not any(
            origin_matches(url, origin) for origin in record.allowed_origins
        ):
            raise VerificationRejectedError(
                f"{record.name} {version} ({host}): url {url!r} is outside"
                f" allowed-origins ({', '.join(record.allowed_origins)})"
            )
        try:
            data = _fetch(url)
        except (OSError, FetchError) as error:
            raise ArtifactError(f"{record.name} {version}: {url}: {error}") from None
        verdict = _verify.verify_artifact(
            data,
            url=url,
            asset_name=asset,
            rule=record.verify,
            release_assets=assets,
            fetch=_fetch,
            runner=runner,
            now=now,
            version=version,
        )
        if not verdict.passed:
            raise VerificationRejectedError(
                f"{record.name} {version} ({host}): verification ({verdict.method})"
                f" failed: {verdict.detail}"
            )
        digest = store.objects.put(data)
        detected_libc = ""
        detected_min_glibc = ""
        if host.startswith("linux-") and record.kind == "download":
            import shutil
            import tempfile
            from pathlib import Path

            from livery.toolroom import RecordError, StoreError, resolve
            from livery.toolroom_registry import _ingest

            provisional = replace(
                delta,
                artifacts={**artifacts, host: Artifact(url, digest.encoded)},
            )
            try:
                provisional_rec = replace(
                    record,
                    hosts=tuple(
                        h
                        for h in HOSTS
                        if h in record.hosts or h in provisional.artifacts
                    ),
                    deltas=tuple(
                        provisional if d.version == version else d
                        for d in record.deltas
                    ),
                )
                provisional_dep = resolve(provisional_rec, version, host)
            except RecordError:
                provisional_dep = None
            if provisional_dep is not None:
                with tempfile.TemporaryDirectory(
                    prefix=f"abi-{record.name}-"
                ) as scratch:
                    into = Path(scratch) / "tree"
                    into.mkdir()
                    try:
                        store.stage(
                            record.name, record.kind, version, provisional_dep, into
                        )
                    except StoreError:
                        pass
                    else:
                        for src_rel, dst_rel in provisional_dep.rename.items():
                            src_path = into / src_rel
                            dst_path = into / dst_rel
                            if src_path.exists():
                                dst_path.parent.mkdir(parents=True, exist_ok=True)
                                shutil.move(str(src_path), str(dst_path))
                        detected_libc, detected_min_glibc, abi_findings = (
                            _ingest.inspect_linux_tree_abi(host, provisional_dep, into)
                        )
                        if abi_findings:
                            detail = "; ".join(f.detail for f in abi_findings)
                            raise VerificationRejectedError(
                                f"{record.name} {version} ({host}): ABI check failed:"
                                f" {detail}"
                            )
        artifacts[host] = Artifact(
            url, digest.encoded, libc=detected_libc, min_glibc=detected_min_glibc
        )
        found[host] = (asset, len(data))
        per_host_prov[host] = verdict.provenance
    if not found and not delta.artifacts:
        raise ArtifactError(
            f"{record.name} {version}: the release at {tag or version} has no asset"
            f" for any of {', '.join(hosts)}; it has {_names(assets)}"
        )
    ordered = {host: artifacts[host] for host in HOSTS if host in artifacts}
    method = str(record.verify.get("method") or "pin-on-first-sight")
    existing_hosts = (
        dict(delta.provenance.get("hosts", {}))
        if isinstance(delta.provenance.get("hosts"), dict)
        else {}
    )
    existing_hosts.update(per_host_prov)
    provenance: dict[str, Any] = (
        {
            "method": method,
            "verified-at": stamp,
            "hosts": existing_hosts,
        }
        if found
        else dict(delta.provenance)
    )
    published_at = delta.published_at or (stamp if found else "")
    deltas = tuple(
        replace(
            d,
            artifacts=ordered,
            published_at=published_at,
            provenance=provenance,
        )
        if d.version == version
        else d
        for d in record.deltas
    )
    known = tuple(host for host in HOSTS if host in record.hosts or host in ordered)
    try:
        # A record validates itself on construction: a host whose deployment
        # does not resolve whole is refused here, with the field named.
        updated = replace(record, hosts=known, deltas=deltas)
    except RecordError as error:
        raise ArtifactError(str(error)) from None
    return updated, Recorded(version, found, tuple(absent))


def _assets(
    name: str, forge: str, repo: str, version: str, tag: str
) -> list[tuple[str, str]]:
    """The release's asset list, addressed by *tag*, else the version's spellings.

    A forge tag is `v2.96.0` on one project and `2.96.0` on the next, so a
    version read from another index (PyPI, before a tool moved) is tried
    both ways. The tag a listing recorded wins when there is one.
    """
    from livery.toolroom_registry import _provision

    tried: list[str] = []
    for candidate in (tag, version, f"v{version}"):
        if not candidate or candidate in tried:
            continue
        tried.append(candidate)
        try:
            return _provision.assets_for(forge, repo, candidate)
        except _provision.ProvisionError:
            continue
    raise ArtifactError(
        f"{name} {version}: no release on {forge} at {', '.join(tried)}"
    )


def _names(assets: list[tuple[str, str]]) -> str:
    return ", ".join(name for name, _url in assets) or "no assets"
