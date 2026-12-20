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

import importlib
import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from livery import git
from livery.footman import Failed, Secret, fail
from livery.strongroom import ALGORITHMS, SHA256, Digest, FormatError, digest_of

if TYPE_CHECKING:
    from livery.forge import Asset, Repository
    from livery.workshop._packages import Package
    from livery.workshop._publish import Registry
    from livery.workshop._registries import RegistryTarget

#: Filename of the bound manifest asset attached last to every forge release.
RELEASE_MANIFEST_ASSET = "livery-release-manifest.json"

#: Filename of the OpenSSH SSHSIG signature sidecar over `RELEASE_MANIFEST_ASSET`.
SSH_SIG_ASSET = f"{RELEASE_MANIFEST_ASSET}.ssh.sig"

#: Filename of the keyless Sigstore bundle sidecar over `RELEASE_MANIFEST_ASSET`.
SIGSTORE_BUNDLE_ASSET = f"{RELEASE_MANIFEST_ASSET}.sigstore.json"

#: OpenSSH SSHSIG namespace used for release-manifest signatures.
RELEASE_SSHSIG_NAMESPACE = "livery-release"

#: Environment variable carrying the SSH private key (or key file path) for signing.
RELEASE_SIGNING_KEY_ENV = "RELEASE_SIGNING_KEY"

#: Allowed values of ``[release] sign`` in ``workshop.toml``.
RELEASE_SIGN_MODES: tuple[str, ...] = ("none", "ssh", "sigstore", "both")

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


def release_sign_mode(root: Path) -> str:
    """Return the workspace's ``[release] sign`` mode (default ``"none"``)."""
    from livery.workshop._contract import load_contract

    contract_path = root / "workshop.toml"
    if not contract_path.is_file():
        return "none"
    contract = load_contract(contract_path)
    release_table = contract.get("release") or {}
    mode = (
        str(release_table.get("sign") or "none").strip()
        if isinstance(release_table, Mapping)
        else "none"
    ) or "none"
    if mode not in RELEASE_SIGN_MODES:
        allowed = ", ".join(RELEASE_SIGN_MODES)
        fail(f"[release] sign = {mode!r} is not supported; use one of {allowed}")
    return mode


def _ssh_keygen_program() -> str:
    """Locate OpenSSH ``ssh-keygen`` on PATH or fail loudly.

    Under Git Bash on Windows, ``/usr/bin/ssh-keygen.exe`` (MSYS2) precedes
    Win32-OpenSSH on ``PATH`` and maps NTFS ACLs set by ``icacls`` to open
    POSIX group/other bits (rejecting ``0o600`` private keys); prefer native
    Win32-OpenSSH when ``PATH`` resolves the MSYS2 binary.
    """
    program = shutil.which("ssh-keygen")
    if not program:
        fail(
            "ssh-keygen is not on PATH; install OpenSSH to sign or verify"
            " release manifests"
        )
    if os.name == "nt" and (
        "\\usr\\bin\\" in program.lower() or "/usr/bin/" in program.lower()
    ):
        sys_root = os.environ.get("SYSTEMROOT") or r"C:\Windows"
        win32_openssh = Path(sys_root) / "System32" / "OpenSSH" / "ssh-keygen.exe"
        if win32_openssh.is_file():
            return str(win32_openssh)
    return program


def _redact_secret(text: str, secret: Secret | None) -> str:
    """Scrub *secret* and any multi-character lines of it from *text*."""
    if secret is None:
        return text
    raw = secret.reveal()
    if not raw:
        return text
    cleaned = text.replace(raw, "***")
    for line in raw.splitlines():
        token = line.strip()
        if len(token) >= 8 and not token.startswith("-----"):
            cleaned = cleaned.replace(token, "***")
    return cleaned


def _lock_private_key_permissions(key_path: Path) -> None:
    """Restrict *key_path* to owner-only access (POSIX ``0o600`` / Windows ACL)."""
    if os.name != "nt":
        key_path.chmod(0o600)
        return
    icacls = shutil.which("icacls")
    if not icacls:
        return
    user = os.environ.get("USERNAME", "").strip()
    domain = os.environ.get("USERDOMAIN", "").strip()
    principal = f"{domain}\\{user}" if domain and user else user
    if not principal:
        return
    # Strip inherited NTFS ACEs (including S-1-3-4 OWNER RIGHTS) and grant only
    # the owner full control so Win32-OpenSSH accepts it and cleanup can unlink.
    subprocess.run(
        [icacls, str(key_path), "/inheritance:r", "/grant:r", f"{principal}:F"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )


def sign_manifest_ssh(
    manifest_bytes: bytes,
    *,
    key: Secret | str | Path | None = None,
    namespace: str = RELEASE_SSHSIG_NAMESPACE,
) -> bytes:
    """Sign *manifest_bytes* with OpenSSH ``ssh-keygen -Y sign``.

    Reads ``RELEASE_SIGNING_KEY`` as a `Secret` when *key* is omitted. Accepts
    either inline PEM private key material (written to a mode-``0o600``
    temporary file deleted in ``finally``) or a path to an existing key file.
    Raw key material is never printed in output or error diagnostics.
    """
    program = _ssh_keygen_program()
    secret_obj: Secret | None = None
    existing_path: Path | None = None

    if isinstance(key, Path):
        if not key.is_file():
            fail(f"release signing key file does not exist: {key}")
        existing_path = key
    else:
        raw_value = (
            os.environ.get(RELEASE_SIGNING_KEY_ENV, "") if key is None else str(key)
        )
        if not raw_value.strip():
            fail(
                f"release signing requires {RELEASE_SIGNING_KEY_ENV} to be set"
                " (SSH private key or path to a key file)"
            )
        secret_obj = key if isinstance(key, Secret) else Secret(raw_value)
        revealed = secret_obj.reveal()
        if "-----BEGIN " not in revealed:
            stripped = revealed.strip()
            candidate = Path(stripped).expanduser() if "\n" not in stripped else None
            if candidate is not None and candidate.is_file():
                existing_path = candidate
            else:
                fail(
                    f"{RELEASE_SIGNING_KEY_ENV} is neither a PEM private key"
                    " nor an existing key file"
                )

    env = dict(os.environ)
    env["SSH_ASKPASS_REQUIRE"] = "never"
    env.pop("SSH_AUTH_SOCK", None)

    with tempfile.TemporaryDirectory(prefix="livery-release-sign-") as tmpdir:
        tmp_path = Path(tmpdir)
        key_path = tmp_path / "release_signing_key"
        if existing_path is not None:
            raw_material = existing_path.read_text(encoding="utf-8")
            if secret_obj is None:
                secret_obj = Secret(raw_material)
        else:
            assert secret_obj is not None
            raw_material = secret_obj.reveal()
        normalised = raw_material.replace("\r\n", "\n")
        if not normalised.endswith("\n"):
            normalised += "\n"
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, normalised.encode("utf-8"))
        finally:
            os.close(fd)
        _lock_private_key_permissions(key_path)

        payload_path = tmp_path / RELEASE_MANIFEST_ASSET
        payload_path.write_bytes(manifest_bytes)
        proc = subprocess.run(
            [
                program,
                "-Y",
                "sign",
                "-f",
                str(key_path),
                "-n",
                namespace,
                str(payload_path),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            cwd=tmpdir,
            env=env,
        )
        if proc.returncode != 0:
            raw_detail = (
                (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
            )
            detail = _redact_secret(raw_detail, secret_obj)
            fail(
                f"ssh-keygen -Y sign failed (exit {proc.returncode}):"
                f" {detail or 'no output'}"
            )
        sig_path = Path(f"{payload_path}.sig")
        if sig_path.is_file():
            sig_bytes = sig_path.read_bytes()
        elif b"-----BEGIN SSH SIGNATURE-----" in proc.stdout:
            sig_bytes = proc.stdout
        else:
            fail("ssh-keygen -Y sign produced no SSH signature output")
        if b"-----BEGIN SSH SIGNATURE-----" not in sig_bytes:
            fail("ssh-keygen -Y sign did not produce an SSHSIG armor block")
        return sig_bytes


def verify_manifest_ssh(
    manifest_bytes: bytes,
    signature_bytes: bytes,
    *,
    allowed_signers: Path,
    principal: str = "",
    namespace: str = RELEASE_SSHSIG_NAMESPACE,
) -> str:
    """Verify *signature_bytes* over *manifest_bytes* with ``ssh-keygen -Y verify``.

    Reads *allowed_signers* strictly from the local consumer path (never from
    the release). Returns the verified signer principal name.
    """
    if not allowed_signers.is_file():
        fail(
            f"release verification policy requires allowed_signers file at"
            f" {allowed_signers}, which does not exist"
        )
    program = _ssh_keygen_program()
    with tempfile.TemporaryDirectory(prefix="livery-release-verify-") as tmpdir:
        sig_path = Path(tmpdir) / SSH_SIG_ASSET
        sig_path.write_bytes(signature_bytes)

        expected_principal = principal.strip()
        if not expected_principal:
            find_proc = subprocess.run(
                [
                    program,
                    "-Y",
                    "find-principals",
                    "-f",
                    str(allowed_signers),
                    "-s",
                    str(sig_path),
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
            )
            if find_proc.returncode != 0:
                detail = (
                    (find_proc.stderr or find_proc.stdout)
                    .decode("utf-8", errors="replace")
                    .strip()
                )
                fail(
                    f"ssh signature verification failed: signer is not trusted"
                    f" by {allowed_signers}: {detail or 'no matching principal'}"
                )
            lines = [
                line.strip()
                for line in find_proc.stdout.decode(
                    "utf-8", errors="replace"
                ).splitlines()
                if line.strip()
            ]
            if not lines:
                fail(
                    f"ssh signature verification failed: no principal in"
                    f" {allowed_signers} matched the release signature"
                )
            expected_principal = lines[0]

        verify_proc = subprocess.run(
            [
                program,
                "-Y",
                "verify",
                "-f",
                str(allowed_signers),
                "-I",
                expected_principal,
                "-n",
                namespace,
                "-s",
                str(sig_path),
            ],
            input=manifest_bytes,
            capture_output=True,
            check=False,
        )
        if verify_proc.returncode != 0:
            detail = (
                (verify_proc.stderr or verify_proc.stdout)
                .decode("utf-8", errors="replace")
                .strip()
            )
            fail(
                f"ssh signature verification failed for principal"
                f" {expected_principal!r} (namespace {namespace!r},"
                f" allowed_signers {allowed_signers}): {detail or 'invalid signature'}"
            )
        return expected_principal


def _resolve_allowed_signers(root: Path, entry: RegistryTarget, *, tag: str) -> Path:
    """Resolve the consumer's ``allowed_signers`` path (never from the release)."""
    if entry.verify_signers:
        candidate = Path(entry.verify_signers).expanduser()
        signers_path = candidate if candidate.is_absolute() else (root / candidate)
    else:
        configured = git.config_get(root, "gpg.ssh.allowedSignersFile").strip()
        if not configured:
            fail(
                f"release {tag}: verify-scheme = 'ssh' requires verify-signers"
                " in workshop.toml or git config gpg.ssh.allowedSignersFile"
            )
        signers_path = Path(configured).expanduser()
    if not signers_path.is_file():
        fail(f"release {tag}: allowed_signers file does not exist at {signers_path}")
    return signers_path


def _import_sigstore() -> tuple[Any, Any, Any, Any, Any, Any]:
    """Lazily import optional ``sigstore`` modules or fail naming the extra."""
    try:
        models_mod = importlib.import_module("sigstore.models")
        oidc_mod = importlib.import_module("sigstore.oidc")
        sign_mod = importlib.import_module("sigstore.sign")
        verify_mod = importlib.import_module("sigstore.verify")
        policy_mod = importlib.import_module("sigstore.verify.policy")
        errors_mod = importlib.import_module("sigstore.errors")
    except ImportError as error:
        fail(
            "keyless Sigstore signing and verification require the optional"
            " 'livery-workshop[sigstore]' extra"
            f" (install with: uv pip install 'livery-workshop[sigstore]'): {error}"
        )
    return models_mod, oidc_mod, sign_mod, verify_mod, policy_mod, errors_mod


def sign_manifest_sigstore(
    manifest_bytes: bytes,
    *,
    identity_token: str = "",
) -> bytes:
    """Sign *manifest_bytes* keylessly via Sigstore OIDC and return bundle JSON bytes.

    Requires the opt-in ``livery-workshop[sigstore]`` extra and an ambient CI
    OIDC credential (or ``SIGSTORE_ID_TOKEN``). Never inferred by default.
    """
    _models_mod, oidc_mod, sign_mod, _verify_mod, _policy_mod, _errors_mod = (
        _import_sigstore()
    )
    raw_token = (
        identity_token
        or os.environ.get("SIGSTORE_ID_TOKEN", "").strip()
        or str(oidc_mod.detect_credential() or "").strip()
    )
    if not raw_token:
        fail(
            "keyless Sigstore signing requires an ambient OIDC token"
            " (SIGSTORE_ID_TOKEN or CI OIDC environment with id-token: write)"
        )
    try:
        oidc_token = oidc_mod.IdentityToken(raw_token)
        ctx = sign_mod.SigningContext.production()
        with ctx.signer(oidc_token, cache=True) as signer:
            bundle = signer.sign_artifact(manifest_bytes)
        return str(bundle.to_json()).encode("utf-8")
    except Exception as error:
        fail(f"keyless Sigstore signing failed: {error}")


def verify_manifest_sigstore(
    manifest_bytes: bytes,
    bundle_bytes: bytes,
    *,
    issuer: str,
    workflow: str,
    repository: str = "",
    ref: str = "",
) -> str:
    """Verify Sigstore *bundle_bytes* over *manifest_bytes* strictly offline.

    Verifies against the pinned Sigstore production trust root
    (``Verifier.production(offline=True)``) matching exact ``(issuer, workflow,
    repository, ref)``. Returns the verified SAN identity string.
    """
    models_mod, _oidc_mod, _sign_mod, verify_mod, policy_mod, errors_mod = (
        _import_sigstore()
    )
    if not issuer.strip() or not workflow.strip():
        fail("Sigstore verification requires both verify-issuer and verify-workflow")
    clean_issuer = issuer.strip()
    clean_workflow = workflow.strip()
    full_ref = ref if (not ref or ref.startswith("refs/")) else f"refs/tags/{ref}"
    if clean_workflow.startswith("https://"):
        expected_san = (
            clean_workflow
            if ("@" in clean_workflow or not full_ref)
            else f"{clean_workflow}@{full_ref}"
        )
    elif clean_issuer == "https://token.actions.githubusercontent.com":
        base = f"https://github.com/{clean_workflow.lstrip('/')}"
        expected_san = f"{base}@{full_ref}" if full_ref else base
    else:
        base = f"{clean_issuer.rstrip('/')}/{clean_workflow.lstrip('/')}"
        expected_san = f"{base}@{full_ref}" if full_ref else base

    checks: list[Any] = [
        policy_mod.OIDCIssuer(clean_issuer),
        policy_mod.Identity(identity=expected_san, issuer=clean_issuer),
    ]
    if clean_issuer == "https://token.actions.githubusercontent.com":
        if repository:
            checks.append(policy_mod.GitHubWorkflowRepository(repository))
        if full_ref:
            checks.append(policy_mod.GitHubWorkflowRef(full_ref))
    verification_policy = policy_mod.AllOf(checks)

    try:
        bundle = models_mod.Bundle.from_json(bundle_bytes.decode("utf-8"))
        verifier = verify_mod.Verifier.production(offline=True)
        verifier.verify_artifact(
            input_=manifest_bytes,
            bundle=bundle,
            policy=verification_policy,
        )
    except (
        errors_mod.VerificationError,
        ValueError,
        UnicodeDecodeError,
    ) as error:
        fail(
            f"sigstore verification failed for workflow {clean_workflow!r}"
            f" (issuer {clean_issuer!r}): {error}"
        )
    return expected_san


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
    sign: str | None = None,
    signing_key: Secret | str | Path | None = None,
    sigstore_token: str = "",
) -> bool:
    """Upload *files*, optional signatures, and `RELEASE_MANIFEST_ASSET` to a release.

    Write-once immutable semantics:
    - Computes every file's strongroom ``sha256`` once from its in-memory buffer.
    - Signs the in-memory manifest bytes (when ``[release] sign`` is enabled)
      before touching the forge so misconfigured credentials fail cleanly.
    - Walks past an already-attached asset or signature only when its digest
      matches; refuses loudly when an already-attached asset has different bytes.
    - Uploads all package assets first, signature sidecars next, and
      `RELEASE_MANIFEST_ASSET` **very last** as the atomic seal. If the
      manifest is already attached with identical bytes, walks past; if it
      differs, refuses loudly rather than mutating a sealed release.

    Returns:
        True if any asset, signature, or manifest was uploaded; False if
        everything was already attached with identical digests.
    """
    from livery.forge import ForgeError

    tag = f"{package.path}/v{version}"
    if not files:
        fail(f"{package.name}: no release files to attach to {tag}")
    sign_mode = release_sign_mode(root) if sign is None else (sign.strip() or "none")
    if sign_mode not in RELEASE_SIGN_MODES:
        allowed = ", ".join(RELEASE_SIGN_MODES)
        fail(
            f"{package.name}: release sign mode {sign_mode!r} is not supported;"
            f" use one of {allowed}"
        )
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

    sidecars: list[tuple[str, bytes, Digest, str]] = []
    if sign_mode in ("ssh", "both"):
        ssh_sig_bytes = sign_manifest_ssh(manifest_bytes, key=signing_key)
        sidecars.append(
            (SSH_SIG_ASSET, ssh_sig_bytes, digest_of(ssh_sig_bytes), "text/plain")
        )
    if sign_mode in ("sigstore", "both"):
        sigstore_bytes = sign_manifest_sigstore(
            manifest_bytes, identity_token=sigstore_token
        )
        sidecars.append(
            (
                SIGSTORE_BUNDLE_ASSET,
                sigstore_bytes,
                digest_of(sigstore_bytes),
                "application/json",
            )
        )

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

        for sidecar_name, sidecar_bytes, sidecar_digest, sidecar_ctype in sidecars:
            existing_sidecar = attached.get(sidecar_name)
            if existing_sidecar is not None:
                remote_sidecar_digest = _remote_asset_digest(
                    repo,
                    tag,
                    existing_sidecar,
                    algorithm=sidecar_digest.algorithm,
                )
                if remote_sidecar_digest != sidecar_digest:
                    fail(
                        f"{package.name}: release {tag} already carries"
                        f" {sidecar_name} with different bytes"
                        f" (remote {remote_sidecar_digest}, local {sidecar_digest});"
                        " releases are immutable"
                    )
                print(
                    f"  {package.name}: {sidecar_name} already attached"
                    " (digest matches); walking past"
                )
                continue
            repo.release.upload_asset(
                tag, sidecar_name, sidecar_bytes, content_type=sidecar_ctype
            )
            print(f"  {package.name}: {sidecar_name} attached to {tag}")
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
    chosen_entry: RegistryTarget | None = None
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
            chosen_entry = entry
            chosen_slug = slug
            break

    if chosen_repo is None or chosen_entry is None or manifest_bytes is None:
        fail(
            f"{package_name} {version}: no release store serves a sealed"
            f" release for it (tried: {', '.join(tried)})"
        )

    attached_list = chosen_repo.release.assets(chosen_tag)
    attached = {asset.name: asset for asset in attached_list}

    # Verify manifest signature BEFORE parsing manifest contents or trusting digests.
    scheme = chosen_entry.verify_scheme.strip()
    if not scheme:
        print(
            f"  {kind}: {chosen_tag}: integrity only (no verification policy declared)"
        )
    elif scheme == "ssh":
        signers_path = _resolve_allowed_signers(root, chosen_entry, tag=chosen_tag)
        if SSH_SIG_ASSET not in attached:
            fail(
                f"release {chosen_tag}: verification policy requires ssh"
                f" signature ({SSH_SIG_ASSET}), which is not attached to"
                " the release"
            )
        sig_bytes = chosen_repo.release.download_asset(chosen_tag, SSH_SIG_ASSET)
        verified_principal = verify_manifest_ssh(
            manifest_bytes,
            sig_bytes,
            allowed_signers=signers_path,
            principal=chosen_entry.verify_principal,
        )
        print(
            f"  {kind}: verified {RELEASE_MANIFEST_ASSET} signature on"
            f" {chosen_tag} (ssh: {verified_principal})"
        )
    elif scheme == "sigstore":
        if SIGSTORE_BUNDLE_ASSET not in attached:
            if SSH_SIG_ASSET in attached:
                fail(
                    f"release {chosen_tag}: verification policy requires sigstore"
                    f" bundle ({SIGSTORE_BUNDLE_ASSET}), which is not attached"
                    f" (found ssh signature {SSH_SIG_ASSET}; refusing to downgrade)"
                )
            fail(
                f"release {chosen_tag}: verification policy requires sigstore"
                f" bundle ({SIGSTORE_BUNDLE_ASSET}), which is not attached to"
                " the release"
            )
        bundle_bytes = chosen_repo.release.download_asset(
            chosen_tag, SIGSTORE_BUNDLE_ASSET
        )
        verified_identity = verify_manifest_sigstore(
            manifest_bytes,
            bundle_bytes,
            issuer=chosen_entry.verify_issuer,
            workflow=chosen_entry.verify_workflow,
            repository=chosen_slug,
            ref=chosen_tag,
        )
        print(
            f"  {kind}: verified {RELEASE_MANIFEST_ASSET} signature on"
            f" {chosen_tag} (sigstore: {verified_identity})"
        )
    else:
        fail(f"release {chosen_tag}: unsupported verify-scheme {scheme!r}")

    manifest = parse_release_manifest(
        manifest_bytes,
        expected_repository=chosen_slug,
        expected_tag=chosen_tag,
        expected_package=package_name,
        expected_version=version,
    )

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
