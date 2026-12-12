"""Shared verified release-asset store: bound manifests, atomic probe, and restore.

Every package kind that publishes to a forge release store (``store = "releases"``)
uses this single module so upload, probing, and verified restore behave identically
across Python, Conan, and any future language extension:

1. **Write-once immutable uploads (`upload_release_assets`):** computes strongroom
   ``sha256`` digests once from the in-memory upload buffer, walks past already
   attached assets only when their bytes match, refuses loudly on mismatched bytes
   or on attempting to mutate an already-sealed manifest, and attaches
   `RELEASE_MANIFEST_ASSET` **very last** as the atomic completion seal.
2. **Atomic served probe (`ReleaseRegistry`):** treats a release as served only
   when `RELEASE_MANIFEST_ASSET` is attached, parses cleanly against strongroom's
   digest registry, and binds the expected package, version, and tag. Multi-target
   waves compose per-target probes with `CompositeRegistry` so every writable
   target must serve the version before a receipt completes.
3. **Verified restore (`restore_release_assets`):** downloads and checks the
   manifest binding first, verifies every listed asset is attached and no unlisted
   non-sidecar asset sits on the release, verifies downloaded bytes against both
   the manifest digest and the forge's own ``Asset.digest`` when reported, and
   supports both own-workspace and foreign ``repository = "owner/repo"`` entries.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from livery import git
from livery.footman import Failed, fail
from livery.strongroom import ALGORITHMS, SHA256, Digest, FormatError, digest_of

if TYPE_CHECKING:
    from livery.forge import Asset, Repository
    from livery.workshop._packages import Package
    from livery.workshop._publish import Registry
    from livery.workshop._registries import RegistryTarget

#: Filename of the bound manifest asset attached last to every forge release.
RELEASE_MANIFEST_ASSET = "livery-release-manifest.json"

#: Current JSON schema version of `RELEASE_MANIFEST_ASSET`.
MANIFEST_SCHEMA = 1

#: Permitted signature sidecar suffixes beside `RELEASE_MANIFEST_ASSET`.
PERMITTED_SIDECAR_SUFFIXES: tuple[str, ...] = (".ssh.sig", ".sigstore.json")


def _is_permitted_sidecar(name: str) -> bool:
    """Whether *name* is a recognized signature sidecar of `RELEASE_MANIFEST_ASSET`."""
    return any(
        name == f"{RELEASE_MANIFEST_ASSET}{suffix}"
        for suffix in PERMITTED_SIDECAR_SUFFIXES
    )


@dataclass(frozen=True)
class ReleaseBinding:
    """Identity binding embedded inside `ReleaseManifest`.

    Attributes:
        repository: Forge repository slug (``owner/repo``) that owns the release.
        tag: Release tag name (for example ``packages/foo/v1.2.3``).
        package: Published package name.
        version: Released version string.
        commit: Git commit SHA the release wave published from.
    """

    repository: str
    tag: str
    package: str
    version: str
    commit: str


@dataclass(frozen=True)
class ReleaseManifest:
    """Parsed `RELEASE_MANIFEST_ASSET` describing every artifact on a release.

    Attributes:
        schema: Manifest schema version (`MANIFEST_SCHEMA`).
        algorithm: Strongroom digest algorithm name (for example ``"sha256"``).
        binding: Identity binding preventing cross-tag or cross-repo transplants.
        assets: Mapping of attached asset filename to its parsed strongroom `Digest`.
    """

    schema: int
    algorithm: str
    binding: ReleaseBinding
    assets: Mapping[str, Digest]


def _require_algorithm(name: str) -> str:
    """Validate *name* against strongroom's `ALGORITHMS` registry."""
    if name not in ALGORITHMS:
        known = ", ".join(sorted(ALGORITHMS))
        fail(
            f"release manifest uses unregistered digest algorithm {name!r}"
            f" (registered in strongroom: {known})"
        )
    return name


def build_release_manifest(
    *,
    repository: str,
    tag: str,
    package: str,
    version: str,
    commit: str,
    assets: Mapping[str, bytes | Digest],
    algorithm: str = SHA256.name,
) -> tuple[ReleaseManifest, bytes]:
    """Build a deterministic `ReleaseManifest` and its UTF-8 JSON bytes.

    Args:
        repository: ``owner/repo`` slug owning the release.
        tag: Release tag name.
        package: Published package name.
        version: Released version string.
        commit: Git commit SHA released from.
        assets: Mapping of asset filename to raw bytes or precomputed `Digest`.
        algorithm: Registered strongroom algorithm name (default ``"sha256"``).

    Returns:
        ``(manifest, encoded_bytes)`` where *encoded_bytes* is canonical
        sorted-key UTF-8 JSON.

    Raises:
        Failed: when *algorithm* is not in strongroom's registry, *assets* is
            empty, or an asset's precomputed digest uses another algorithm.
    """
    alg = _require_algorithm(algorithm)
    if not assets:
        fail(f"release {tag}: cannot build a release manifest with no assets")
    digests: dict[str, Digest] = {}
    for name in sorted(assets):
        value = assets[name]
        if isinstance(value, Digest):
            if value.algorithm != alg:
                fail(
                    f"release {tag}: asset {name} digest uses {value.algorithm!r},"
                    f" expected manifest algorithm {alg!r}"
                )
            digests[name] = value
        else:
            digests[name] = digest_of(value, algorithm=alg)
    binding = ReleaseBinding(
        repository=repository,
        tag=tag,
        package=package,
        version=version,
        commit=commit,
    )
    manifest = ReleaseManifest(
        schema=MANIFEST_SCHEMA,
        algorithm=alg,
        binding=binding,
        assets=digests,
    )
    payload: dict[str, Any] = {
        "schema": manifest.schema,
        "algorithm": manifest.algorithm,
        "binding": {
            "repository": binding.repository,
            "tag": binding.tag,
            "package": binding.package,
            "version": binding.version,
            "commit": binding.commit,
        },
        "assets": {name: str(digest) for name, digest in digests.items()},
    }
    encoded = (json.dumps(payload, sort_keys=True, indent=2) + "\n").encode("utf-8")
    return manifest, encoded


def parse_release_manifest(
    data: bytes,
    *,
    expected_repository: str = "",
    expected_tag: str = "",
    expected_package: str = "",
    expected_version: str = "",
) -> ReleaseManifest:
    """Parse and validate `RELEASE_MANIFEST_ASSET` bytes.

    Checks binding fields before validating asset digests so a manifest lifted
    from another repository, tag, package, or version refuses immediately.

    Raises:
        Failed: when JSON is malformed, the schema or digest algorithm is
            unsupported, any binding field disagrees with an expected value,
            or any asset digest fails strongroom's `Digest.parse`.
    """
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        fail(f"release manifest {RELEASE_MANIFEST_ASSET} is not valid JSON: {error}")
    if not isinstance(raw, dict):
        fail(f"release manifest {RELEASE_MANIFEST_ASSET} must be a JSON object")
    schema = raw.get("schema")
    if schema != MANIFEST_SCHEMA:
        fail(
            f"release manifest {RELEASE_MANIFEST_ASSET} has unsupported schema"
            f" {schema!r}; expected {MANIFEST_SCHEMA}"
        )
    algorithm = raw.get("algorithm")
    if not isinstance(algorithm, str) or not algorithm:
        fail(f"release manifest {RELEASE_MANIFEST_ASSET} names no digest algorithm")
    alg = _require_algorithm(algorithm)

    raw_binding = raw.get("binding")
    if not isinstance(raw_binding, dict):
        fail(f"release manifest {RELEASE_MANIFEST_ASSET} has no binding object")
    binding = ReleaseBinding(
        repository=str(raw_binding.get("repository", "")),
        tag=str(raw_binding.get("tag", "")),
        package=str(raw_binding.get("package", "")),
        version=str(raw_binding.get("version", "")),
        commit=str(raw_binding.get("commit", "")),
    )
    if not binding.tag or not binding.package or not binding.version:
        fail(
            f"release manifest {RELEASE_MANIFEST_ASSET} binding must name tag,"
            " package, and version"
        )
    checks = (
        ("repository", expected_repository, binding.repository),
        ("tag", expected_tag, binding.tag),
        ("package", expected_package, binding.package),
        ("version", expected_version, binding.version),
    )
    for field_name, expected, actual in checks:
        if expected and actual != expected:
            fail(
                f"release manifest binding mismatch on {field_name}:"
                f" expected {expected!r}, manifest is bound to {actual!r}"
            )

    raw_assets = raw.get("assets")
    if not isinstance(raw_assets, dict) or not raw_assets:
        fail(f"release manifest {RELEASE_MANIFEST_ASSET} lists no assets")
    parsed_assets: dict[str, Digest] = {}
    for asset_name, raw_digest in sorted(raw_assets.items()):
        if not isinstance(asset_name, str) or not isinstance(raw_digest, str):
            fail(
                f"release manifest {RELEASE_MANIFEST_ASSET} has invalid asset"
                f" entry {asset_name!r}"
            )
        try:
            parsed = Digest.parse(raw_digest)
        except FormatError as error:
            fail(f"release manifest asset {asset_name!r}: {error}")
        if parsed.algorithm != alg:
            fail(
                f"release manifest asset {asset_name!r} uses {parsed.algorithm!r},"
                f" expected manifest algorithm {alg!r}"
            )
        parsed_assets[asset_name] = parsed

    return ReleaseManifest(
        schema=MANIFEST_SCHEMA,
        algorithm=alg,
        binding=binding,
        assets=parsed_assets,
    )


def verify_asset_digest(
    name: str,
    data: bytes,
    *,
    expected: Digest,
    forge_digest: str = "",
) -> str:
    """Verify downloaded *data* against manifest *expected* and optional *forge_digest*.

    Returns:
        Human-readable description of which witness(es) verified the bytes.

    Raises:
        Failed: when *data* does not match *expected*, *forge_digest* uses an
            unregistered or malformed digest, or *forge_digest* disagrees with
            the manifest or bytes.
    """
    actual = digest_of(data, algorithm=expected.algorithm)
    if actual != expected:
        fail(
            f"{name}: downloaded bytes do not match the release manifest digest"
            f" (wanted {expected}, read {actual})"
        )
    if not forge_digest:
        return "manifest (forge reported no digest)"
    try:
        reported = Digest.parse(forge_digest)
    except FormatError as error:
        fail(f"{name}: forge reported invalid asset digest {forge_digest!r}: {error}")
    if reported.algorithm == expected.algorithm and reported != expected:
        fail(
            f"{name}: forge asset digest ({reported}) disagrees with release"
            f" manifest ({expected})"
        )
    actual_for_forge = (
        actual
        if reported.algorithm == expected.algorithm
        else digest_of(data, algorithm=reported.algorithm)
    )
    if actual_for_forge != reported:
        fail(
            f"{name}: downloaded bytes do not match the forge's reported digest"
            f" (wanted {reported}, read {actual_for_forge})"
        )
    return "manifest and forge digest"


def _repository_slug(
    root: Path,
    *,
    target: RegistryTarget | None = None,
    repository: Repository | None = None,
) -> str:
    """Return ``owner/repo`` for *target* / *repository* (foreign or workspace)."""
    if target is not None and target.repository:
        return target.repository
    if repository is not None and repository.owner and repository.name:
        return f"{repository.owner}/{repository.name}"
    from livery.workshop._forge_lane import forge_repository

    return forge_repository(root)


def _open_repository(root: Path, *, target: RegistryTarget | None = None) -> Repository:
    """Open the forge `Repository` for *target* (foreign or own workspace)."""
    from livery import workshop

    if target is not None and target.repository:
        owner, _, name = target.repository.partition("/")
        if not owner or not name:
            fail(
                f"invalid release repository {target.repository!r}:"
                " expected 'owner/repo'"
            )
        forge = workshop.this_forge(root)
        return forge.repository(owner, name)
    return workshop.this_repository(root)


def _remote_asset_digest(
    repository: Repository, tag: str, asset: Asset, *, algorithm: str
) -> Digest:
    """Return *asset*'s strongroom `Digest` from forge metadata or downloaded bytes."""
    if asset.digest:
        try:
            parsed = Digest.parse(asset.digest)
        except FormatError:
            parsed = None
        if parsed is not None and parsed.algorithm == algorithm:
            return parsed
    return digest_of(
        repository.release.download_asset(tag, asset.name), algorithm=algorithm
    )


def upload_release_assets(
    root: Path,
    *,
    package: Package,
    version: str,
    files: Sequence[Path],
    commit: str = "",
    body: str = "",
    repository: Repository | None = None,
    repo_slug: str = "",
    content_types: Mapping[str, str] | None = None,
) -> bool:
    """Upload *files* and a sealed `RELEASE_MANIFEST_ASSET` to *package*'s release.

    Write-once immutable semantics:
    - Computes every file's strongroom ``sha256`` once from its in-memory buffer.
    - Walks past an already-attached asset only when its digest matches; refuses
      loudly when an already-attached asset has different bytes.
    - Uploads all package assets first, then uploads `RELEASE_MANIFEST_ASSET`
      **very last** as the atomic seal. If the manifest is already attached with
      identical bytes, walks past; if it differs, refuses loudly rather than
      mutating a sealed release.

    Returns:
        True if any asset or manifest was uploaded; False if everything was
        already attached with identical digests.
    """
    from livery.forge import ForgeError

    tag = f"{package.path}/v{version}"
    if not files:
        fail(f"{package.name}: no release files to attach to {tag}")
    ordered_files = sorted(files, key=lambda item: item.name)
    buffers: list[tuple[str, bytes, Digest]] = []
    seen_names: set[str] = set()
    for path in ordered_files:
        if path.name in seen_names:
            fail(f"{package.name}: duplicate release asset filename {path.name!r}")
        if path.name == RELEASE_MANIFEST_ASSET or _is_permitted_sidecar(path.name):
            fail(
                f"{package.name}: release file {path.name!r} collides with"
                " reserved release manifest name"
            )
        seen_names.add(path.name)
        raw = path.read_bytes()
        buffers.append((path.name, raw, digest_of(raw)))

    resolved_commit = commit
    if not resolved_commit:
        try:
            resolved_commit = git.head_sha(root)
        except git.GitError:
            resolved_commit = ""
    repo = repository if repository is not None else _open_repository(root)
    resolved_slug = repo_slug or _repository_slug(root, repository=repo)
    _manifest, manifest_bytes = build_release_manifest(
        repository=resolved_slug,
        tag=tag,
        package=package.name,
        version=version,
        commit=resolved_commit,
        assets={name: digest for name, _raw, digest in buffers},
    )
    manifest_digest = digest_of(manifest_bytes)

    uploaded = False
    try:
        if repo.release.get(tag) is None:
            repo.release.create(
                tag,
                name=f"{package.name} {version}",
                body=body,
            )
        attached = {asset.name: asset for asset in repo.release.assets(tag)}
        for name, raw, digest in buffers:
            existing = attached.get(name)
            if existing is not None:
                remote_digest = _remote_asset_digest(
                    repo, tag, existing, algorithm=digest.algorithm
                )
                if remote_digest != digest:
                    fail(
                        f"{package.name}: release {tag} already carries {name}"
                        f" with different bytes (remote {remote_digest},"
                        f" local {digest}); releases are immutable — bump the"
                        " version rather than overwriting published assets"
                    )
                print(
                    f"  {package.name}: {name} already attached (digest matches);"
                    " walking past"
                )
                continue
            ctype = (
                content_types.get(name, "application/octet-stream")
                if content_types
                else "application/octet-stream"
            )
            repo.release.upload_asset(tag, name, raw, content_type=ctype)
            print(f"  {package.name}: {name} attached to {tag}")
            uploaded = True

        existing_manifest = attached.get(RELEASE_MANIFEST_ASSET)
        if existing_manifest is not None:
            remote_manifest_digest = _remote_asset_digest(
                repo, tag, existing_manifest, algorithm=manifest_digest.algorithm
            )
            if remote_manifest_digest != manifest_digest:
                fail(
                    f"{package.name}: release {tag} is already sealed by a"
                    f" different {RELEASE_MANIFEST_ASSET}"
                    f" (remote {remote_manifest_digest}, local {manifest_digest});"
                    " releases are immutable"
                )
            print(
                f"  {package.name}: {RELEASE_MANIFEST_ASSET} already attached"
                " (digest matches); walking past"
            )
        else:
            repo.release.upload_asset(
                tag,
                RELEASE_MANIFEST_ASSET,
                manifest_bytes,
                content_type="application/json",
            )
            print(f"  {package.name}: {RELEASE_MANIFEST_ASSET} attached to {tag}")
            uploaded = True
    except ForgeError as error:
        fail(
            f"{package.name}: the forge refused the release {tag}: {error}."
            " Re-run the publish: the tag is cut, the release is reused,"
            " and each matching asset already attached is walked past."
        )
    return uploaded


def _member_path_for(root: Path, name: str) -> str:
    """Return workspace package path for *name*, or empty when absent."""
    from livery.workshop._packages import discover_packages

    if not (root / "workshop.toml").is_file():
        return ""
    for package in discover_packages(root):
        if package.name == name:
            return package.path
    return ""


class ReleaseRegistry:
    """Ecosystem-neutral `Registry` probe backed by `RELEASE_MANIFEST_ASSET`.

    A version reads as served only once `RELEASE_MANIFEST_ASSET` is attached to
    the release, parses cleanly, and binds the queried package and version.
    """

    def __init__(
        self,
        root: Path,
        *,
        target: RegistryTarget | None = None,
        repository: Repository | None = None,
        repo_slug: str = "",
    ) -> None:
        self._root = root
        self._target = target
        self._repository = repository
        self._repo_slug = repo_slug

    def _repo(self) -> Repository:
        if self._repository is None:
            self._repository = _open_repository(self._root, target=self._target)
        return self._repository

    def _slug(self, repository: Repository) -> str:
        if self._repo_slug:
            return self._repo_slug
        if self._target is not None and self._target.repository:
            return self._target.repository
        try:
            return _repository_slug(
                self._root, target=self._target, repository=repository
            )
        except (Failed, SystemExit):
            return ""

    def _candidate_tags(self, repository: Repository, name: str) -> tuple[str, ...]:
        """Tags that may hold releases of *name*."""
        if self._target is None or not self._target.repository:
            path = _member_path_for(self._root, name)
            if path:
                return repository.tags(prefix=f"{path}/v")
        return repository.tags()

    def versions(self, name: str) -> tuple[str, ...]:
        """Versions of *name* sealed by a valid `RELEASE_MANIFEST_ASSET`."""
        from livery.forge import ForgeError

        repository = self._repo()
        expected_repo = self._slug(repository)
        found: list[str] = []
        for tag in self._candidate_tags(repository, name):
            if "/v" in tag:
                version = tag.rsplit("/v", 1)[1]
            elif tag.startswith("v"):
                version = tag[1:]
            else:
                continue
            if not version:
                continue
            if repository.release.get(tag) is None:
                continue
            assets = repository.release.assets(tag)
            if not any(asset.name == RELEASE_MANIFEST_ASSET for asset in assets):
                continue
            try:
                manifest_bytes = repository.release.download_asset(
                    tag, RELEASE_MANIFEST_ASSET
                )
                manifest = parse_release_manifest(
                    manifest_bytes,
                    expected_repository=expected_repo,
                    expected_tag=tag,
                    expected_package=name,
                    expected_version=version,
                )
            except (ForgeError, Failed, SystemExit):
                continue
            found.append(manifest.binding.version)
        return tuple(sorted(set(found)))


class CompositeRegistry:
    """`Registry` probe requiring every wrapped target to serve a version."""

    def __init__(self, registries: Sequence[Registry]) -> None:
        self._registries = tuple(registries)

    def versions(self, name: str) -> tuple[str, ...]:
        """Intersection of versions served by every wrapped registry."""
        if not self._registries:
            return ()
        common: set[str] | None = None
        for reg in self._registries:
            served = set(reg.versions(name))
            common = served if common is None else (common & served)
            if not common:
                return ()
        return tuple(sorted(common or ()))


def _find_release_tag(
    repository: Repository,
    root: Path,
    *,
    target: RegistryTarget | None,
    package_name: str,
    version: str,
    expected_repo: str,
) -> tuple[str, bytes] | None:
    """Locate ``(tag, manifest_bytes)`` for ``(package_name, version)``."""
    from livery.forge import ForgeError

    candidates: list[str] = []
    if target is None or not target.repository:
        member_path = _member_path_for(root, package_name)
        if member_path:
            candidates.append(f"{member_path}/v{version}")
    if not candidates:
        suffix = f"/v{version}"
        exact = f"v{version}"
        candidates = [
            tag for tag in repository.tags() if tag.endswith(suffix) or tag == exact
        ]
    for tag in candidates:
        if repository.release.get(tag) is None:
            continue
        assets = repository.release.assets(tag)
        if not any(asset.name == RELEASE_MANIFEST_ASSET for asset in assets):
            continue
        try:
            raw = repository.release.download_asset(tag, RELEASE_MANIFEST_ASSET)
        except ForgeError:
            continue
        if len(candidates) == 1:
            return tag, raw
        try:
            parse_release_manifest(
                raw,
                expected_repository=expected_repo,
                expected_tag=tag,
                expected_package=package_name,
                expected_version=version,
            )
        except (Failed, SystemExit):
            continue
        return tag, raw
    return None


def restore_release_assets(
    root: Path,
    *,
    kind: str,
    package_name: str,
    version: str,
    dest: Path,
    wanted_names: Sequence[str] = (),
    target: RegistryTarget | None = None,
    repository: Repository | None = None,
    repo_slug: str = "",
) -> tuple[Path, ...]:
    """Download and verify release assets for *package_name* at *version* into *dest*.

    Resolves all ``store = "releases"`` targets for *kind* when *target* is
    omitted, validates manifest binding, refuses absent listed assets and
    unlisted non-sidecar assets, verifies every downloaded file against the
    manifest digest (and the forge's ``Asset.digest`` when reported), and writes
    verified files into *dest*.

    Returns:
        Paths of the verified files written into *dest*, in sorted filename order.
    """
    from livery.workshop._registries import RegistryTarget, resolve_registries

    if target is not None:
        entries: tuple[RegistryTarget, ...] = (target,)
    elif (root / "workshop.toml").is_file():
        entries = tuple(
            entry for entry in resolve_registries(root, kind) if entry.releases
        )
    else:
        entries = (RegistryTarget(kind=kind, url="", releases=True),)
    if not entries:
        fail(
            f"{package_name} {version}: no {kind} release store declared;"
            f" add [[registries.{kind}]] with store = 'releases' in workshop.toml"
        )

    tried: list[str] = []
    chosen_repo: Repository | None = None
    chosen_tag = ""
    chosen_slug = ""
    manifest_bytes: bytes | None = None
    for entry in entries:
        label = entry.repository or entry.url or "this repository's releases"
        tried.append(label)
        repo = (
            repository
            if repository is not None and len(entries) == 1
            else _open_repository(root, target=entry)
        )
        slug = (
            repo_slug
            if (repo_slug and len(entries) == 1)
            else _repository_slug(root, target=entry, repository=repo)
        )
        located = _find_release_tag(
            repo,
            root,
            target=entry,
            package_name=package_name,
            version=version,
            expected_repo=slug,
        )
        if located is not None:
            chosen_tag, manifest_bytes = located
            chosen_repo = repo
            chosen_slug = slug
            break

    if chosen_repo is None or manifest_bytes is None:
        fail(
            f"{package_name} {version}: no release store serves a sealed"
            f" release for it (tried: {', '.join(tried)})"
        )

    manifest = parse_release_manifest(
        manifest_bytes,
        expected_repository=chosen_slug,
        expected_tag=chosen_tag,
        expected_package=package_name,
        expected_version=version,
    )
    attached_list = chosen_repo.release.assets(chosen_tag)
    attached = {asset.name: asset for asset in attached_list}

    missing_assets = [name for name in sorted(manifest.assets) if name not in attached]
    if missing_assets:
        fail(
            f"release {chosen_tag}: manifest names absent asset(s):"
            f" {', '.join(missing_assets)}"
        )

    unlisted = [
        asset.name
        for asset in attached_list
        if asset.name != RELEASE_MANIFEST_ASSET
        and not _is_permitted_sidecar(asset.name)
        and asset.name not in manifest.assets
    ]
    if unlisted:
        fail(
            f"release {chosen_tag}: release carries unlisted asset(s) absent"
            f" from {RELEASE_MANIFEST_ASSET}: {', '.join(sorted(unlisted))}"
        )

    if wanted_names:
        to_fetch = list(wanted_names)
        for name in to_fetch:
            if name not in manifest.assets:
                carried = ", ".join(sorted(manifest.assets)) or "nothing"
                fail(
                    f"release {chosen_tag} carries no asset {name};"
                    f" manifest lists {carried}"
                )
    else:
        to_fetch = sorted(manifest.assets)

    dest.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name in to_fetch:
        expected_digest = manifest.assets[name]
        data = chosen_repo.release.download_asset(chosen_tag, name)
        witness = verify_asset_digest(
            name,
            data,
            expected=expected_digest,
            forge_digest=attached[name].digest,
        )
        out_path = dest / name
        out_path.write_bytes(data)
        print(f"  {kind}: verified {name} from {chosen_tag} ({witness})")
        written.append(out_path)
    return tuple(written)
