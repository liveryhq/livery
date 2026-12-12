"""Registry-side upstream artifact verification before index admission.

Verification runs at ingestion time on the registry side, never on
consumer machines. Each tool record may declare a `verify` trust anchor
naming one of `VERIFY_METHODS`:

- `attestation`: GitHub build provenance attestation (verified offline
  when a Sigstore/in-toto bundle asset is provided, or via `gh
  attestation verify --repo <repo>`).
- `cosign`: Sigstore cosign blob verification against a pinned
  certificate `identity` (or `identity_regexp`) and `oidc_issuer`.
- `minisign`: pure-stdlib Ed25519 verification of a `.minisig` detached
  signature (both legacy `Ed` and BLAKE2b-512 prehashed `ED` modes)
  against a pinned minisign or `ed25519:` public key.
- `checksum`: SHA-256 verification against a vendor checksum manifest
  (`SHA256SUMS`, `<asset>.sha256`, or a configured URL/pattern).
- `pin-on-first-sight`: explicit trust-on-first-use admission when
  upstream publishes no cryptographic signature or checksum manifest.
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from livery.toolroom.env import (
    VERIFY_METHODS,
    SignatureError,
    decode_public_key,
    ed25519_verify,
    fetch_bytes,
)

VerifierRunner = Callable[[Sequence[str], Path], tuple[int, str]]
"""Runs an external verifier (`gh` or `cosign`) returning ``(returncode, output)``."""

Fetcher = Callable[[str], bytes]
"""Fetches bytes from a URL; replaced in tests to stay offline."""

_HEX64 = re.compile(r"^[a-fA-F0-9]{64}$")


class VerificationError(ValueError):
    """An upstream artifact failed its declared verification rule."""


@dataclass(frozen=True)
class VerificationResult:
    """Outcome of verifying one downloaded artifact against a `verify` rule.

    Attributes:
        passed: Whether the artifact satisfied the rule.
        method: The verification method from `VERIFY_METHODS`.
        detail: Human-readable verdict or refusal reason.
        provenance: Plain JSON object recorded on the admitted version.
    """

    passed: bool
    method: str
    detail: str
    provenance: dict[str, Any] = field(default_factory=dict)


def _utc_now(now: datetime | None = None) -> str:
    instant = (now or datetime.now(tz=UTC)).astimezone(UTC)
    return instant.strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_fetch(url: str) -> bytes:
    return fetch_bytes(url, connect_timeout=10.0, transfer_timeout=120.0)


def _default_runner(argv: Sequence[str], cwd: Path) -> tuple[int, str]:
    try:
        completed = subprocess.run(
            list(argv),
            cwd=cwd,
            env=dict(os.environ),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as error:
        return 127, str(error)
    return completed.returncode, (completed.stdout + completed.stderr).strip()


def _find_asset_url(
    asset_name: str,
    url: str,
    release_assets: Sequence[tuple[str, str]],
    *,
    explicit_url: str = "",
    file_pattern: str = "",
    suffixes: Sequence[str] = (),
    fallbacks: Sequence[str] = (),
    version: str = "",
) -> str | None:
    """Locate a companion verification asset URL (checksum, minisig, or bundle)."""
    if explicit_url:
        return explicit_url.format(url=url, asset=asset_name, version=version)
    if file_pattern:
        rendered = file_pattern.format(asset=asset_name, version=version)
        for name, candidate_url in release_assets:
            if name == rendered or fnmatch.fnmatch(name, rendered):
                return candidate_url
        return None
    by_name = dict(release_assets)
    for suffix in suffixes:
        candidate = asset_name + suffix
        if candidate in by_name:
            return by_name[candidate]
    for fallback in fallbacks:
        for name, candidate_url in release_assets:
            if name.lower() == fallback.lower() or fnmatch.fnmatch(
                name.lower(), fallback.lower()
            ):
                return candidate_url
    return None


_CHECKSUM_ALGORITHMS: dict[str, tuple[int, str]] = {
    "sha256": (64, "SHA256"),
    "sha384": (96, "SHA384"),
    "sha512": (128, "SHA512"),
}


def parse_checksum_manifest(
    text: str, asset_name: str, *, algorithm: str = "sha256"
) -> str | None:
    """Extract the expected lowercase digest for *asset_name* from *text*.

    Supports single-hash files, BSD format (``SHA256 (file) = <hex>``,
    ``SHA384``, ``SHA512``), and GNU format (``<hex>  file``).
    """
    spec = _CHECKSUM_ALGORITHMS.get(algorithm.lower())
    if spec is None:
        return None
    hex_len, bsd_tag = spec
    hex_re = re.compile(rf"^[a-fA-F0-9]{{{hex_len}}}$")
    bsd_re = re.compile(rf"^{bsd_tag}\s*\((.+)\)\s*=\s*([a-fA-F0-9]{{{hex_len}}})$")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) == 1 and hex_re.match(lines[0]):
        return lines[0].lower()
    target = asset_name.rsplit("/", 1)[-1]
    for line in lines:
        if line.startswith("#"):
            continue
        bsd = bsd_re.match(line)
        if bsd:
            fname = bsd.group(1).strip().rsplit("/", 1)[-1]
            if fname == target:
                return bsd.group(2).lower()
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or not hex_re.match(parts[0]):
            continue
        raw_name = parts[1].lstrip("*").strip()
        if raw_name == asset_name or raw_name.rsplit("/", 1)[-1] == target:
            return parts[0].lower()
    return None


def _decode_minisign_public_key(encoded: str) -> tuple[bytes | None, bytes]:
    """Decode a minisign key (`RW...`) or `ed25519:<b64>` to ``(keyid, pub32)``."""
    text = encoded.strip()
    if text.startswith("ed25519:"):
        return None, decode_public_key(text)
    # Multi-line minisign public key file: take the non-comment line.
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    body = lines[-1] if lines else ""
    try:
        raw = base64.b64decode(body, validate=True)
    except ValueError as error:
        raise VerificationError(f"malformed minisign public key: {error}") from None
    if len(raw) != 42 or raw[:2] != b"Ed":
        raise VerificationError(
            "minisign public key must decode to 42 bytes starting with 'Ed'"
        )
    return raw[2:10], raw[10:42]


def verify_minisign_bytes(
    data: bytes, signature_text: str, public_key: str
) -> tuple[bool, str]:
    """Verify a minisign detached signature over *data* using pure-stdlib Ed25519."""
    try:
        expected_keyid, pub32 = _decode_minisign_public_key(public_key)
    except (VerificationError, SignatureError) as error:
        return False, str(error)
    lines = [line.strip() for line in signature_text.splitlines() if line.strip()]
    if len(lines) < 2 or not lines[0].startswith("untrusted comment:"):
        return False, "malformed minisign signature file"
    try:
        sig_blob = base64.b64decode(lines[1], validate=True)
    except ValueError as error:
        return False, f"malformed minisign signature base64: {error}"
    if len(sig_blob) != 74:
        return False, f"minisign signature must be 74 bytes, got {len(sig_blob)}"
    alg = sig_blob[:2]
    sig_keyid = sig_blob[2:10]
    sig64 = sig_blob[10:74]
    if expected_keyid is not None and sig_keyid != expected_keyid:
        return False, "minisign signature key id does not match pinned public key"
    if alg == b"Ed":
        payload = data
    elif alg == b"ED":
        payload = hashlib.blake2b(data, digest_size=64).digest()
    else:
        return False, f"unsupported minisign algorithm tag {alg!r}"
    if not ed25519_verify(pub32, payload, sig64):
        return False, "minisign Ed25519 signature verification failed"
    return True, "minisign signature verified"


def _verify_offline_attestation_bundle(
    bundle_bytes: bytes, *, expected_sha256: str, expected_repo: str
) -> tuple[bool, str]:
    """Verify an in-toto/Sigstore attestation JSON bundle against digest and repo."""
    try:
        doc = json.loads(bundle_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        return False, f"malformed attestation bundle JSON: {error}"
    if not isinstance(doc, dict):
        return False, "attestation bundle is not a JSON object"
    dsse = doc.get("dsseEnvelope")
    if isinstance(dsse, dict) and isinstance(dsse.get("payload"), str):
        try:
            statement = json.loads(base64.b64decode(dsse["payload"]).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as error:
            return False, f"malformed DSSE payload in attestation bundle: {error}"
    else:
        statement = doc
    if not isinstance(statement, dict):
        return False, "attestation statement is not a JSON object"
    subjects = statement.get("subject", [])
    if not isinstance(subjects, list):
        return False, "attestation statement carries no subject list"
    matched_digest = any(
        isinstance(item, dict)
        and isinstance(item.get("digest"), dict)
        and str(item["digest"].get("sha256", "")).lower() == expected_sha256
        for item in subjects
    )
    if not matched_digest:
        return (
            False,
            f"attestation subjects do not include sha256:{expected_sha256}",
        )
    repo_text = json.dumps(statement.get("predicate", {}), sort_keys=True)
    if expected_repo.lower() not in repo_text.lower():
        return (
            False,
            f"attestation predicate does not match pinned repo {expected_repo!r}",
        )
    return True, f"attestation bundle verified for {expected_repo}"


def verify_artifact(
    data: bytes,
    *,
    url: str,
    asset_name: str,
    rule: Mapping[str, Any],
    release_assets: Sequence[tuple[str, str]] = (),
    fetch: Fetcher | None = None,
    runner: VerifierRunner | None = None,
    now: datetime | None = None,
    version: str = "",
) -> VerificationResult:
    """Verify downloaded *data* against the record's declarative *rule*.

    When *rule* is empty, defaults to `pin-on-first-sight` and records
    that method explicitly in provenance.
    """
    actual_sha = hashlib.sha256(data).hexdigest()
    stamp = _utc_now(now)
    method = str(rule.get("method") or "pin-on-first-sight")
    if method not in VERIFY_METHODS:
        return VerificationResult(
            False,
            method,
            f"unsupported verification method {method!r}",
        )
    if method == "pin-on-first-sight":
        return VerificationResult(
            True,
            "pin-on-first-sight",
            "admitted by pin-on-first-sight (no vendor signature rule)",
            {
                "method": "pin-on-first-sight",
                "verified-at": stamp,
                "sha256": actual_sha,
            },
        )
    do_fetch = fetch or _default_fetch
    do_run = runner or _default_runner

    if method == "checksum":
        alg = str(rule.get("algorithm") or "sha256").strip().lower()
        if alg not in _CHECKSUM_ALGORITHMS:
            return VerificationResult(
                False,
                "checksum",
                f"unsupported checksum algorithm {alg!r};"
                f" expected one of {', '.join(_CHECKSUM_ALGORITHMS)}",
            )
        checksum_url = _find_asset_url(
            asset_name,
            url,
            release_assets,
            explicit_url=str(rule.get("url", "")),
            file_pattern=str(rule.get("file", "") or rule.get("pattern", "")),
            suffixes=(f".{alg}", f".{alg}sum", f".{alg}.txt"),
            fallbacks=(
                f"{alg.upper()}SUMS",
                f"{alg.upper()}SUMS.txt",
                "checksums.txt",
                f"*{alg}*",
            ),
            version=version,
        )
        if not checksum_url:
            return VerificationResult(
                False,
                "checksum",
                f"no checksum manifest found for {asset_name!r}",
            )
        try:
            manifest_text = do_fetch(checksum_url).decode("utf-8", errors="replace")
        except Exception as error:
            return VerificationResult(
                False,
                "checksum",
                f"failed to fetch checksum manifest {checksum_url}: {error}",
            )
        expected = parse_checksum_manifest(manifest_text, asset_name, algorithm=alg)
        if expected is None:
            return VerificationResult(
                False,
                "checksum",
                f"checksum manifest {checksum_url} has no {alg} entry for"
                f" {asset_name!r}",
            )
        actual_digest = (
            actual_sha if alg == "sha256" else hashlib.new(alg, data).hexdigest()
        )
        if expected != actual_digest:
            return VerificationResult(
                False,
                "checksum",
                f"{alg} checksum mismatch for {asset_name!r}: expected {expected},"
                f" got {actual_digest}",
            )
        prov: dict[str, Any] = {
            "method": "checksum",
            "verified-at": stamp,
            "source": checksum_url,
            "sha256": actual_sha,
        }
        if alg != "sha256":
            prov["algorithm"] = alg
            prov[alg] = actual_digest
        return VerificationResult(
            True,
            "checksum",
            f"{alg} checksum matched {checksum_url}",
            prov,
        )

    if method == "minisign":
        pub = str(rule.get("public_key", "") or rule.get("public-key", ""))
        if not pub:
            return VerificationResult(
                False, "minisign", "verify rule names no public_key"
            )
        sig_url = _find_asset_url(
            asset_name,
            url,
            release_assets,
            explicit_url=str(rule.get("sig_url", "") or rule.get("sig-url", "")),
            file_pattern=str(rule.get("file", "")),
            suffixes=(".minisig",),
        )
        if not sig_url:
            return VerificationResult(
                False,
                "minisign",
                f"no .minisig signature asset found for {asset_name!r}",
            )
        try:
            sig_text = do_fetch(sig_url).decode("utf-8")
        except Exception as error:
            return VerificationResult(
                False,
                "minisign",
                f"failed to fetch minisign signature {sig_url}: {error}",
            )
        ok, detail = verify_minisign_bytes(data, sig_text, pub)
        if not ok:
            return VerificationResult(False, "minisign", detail)
        return VerificationResult(
            True,
            "minisign",
            detail,
            {
                "method": "minisign",
                "verified-at": stamp,
                "signature-url": sig_url,
                "sha256": actual_sha,
            },
        )

    if method == "attestation":
        repo = str(rule.get("repo", ""))
        if not repo:
            return VerificationResult(
                False, "attestation", "verify rule names no GitHub repo"
            )
        bundle_url = _find_asset_url(
            asset_name,
            url,
            release_assets,
            explicit_url=str(rule.get("bundle_url", "") or rule.get("bundle-url", "")),
            file_pattern=str(rule.get("file", "")),
            suffixes=(".sigstore.json", ".attestation.json", ".intoto.jsonl"),
        )
        if bundle_url:
            try:
                bundle_bytes = do_fetch(bundle_url)
            except Exception as error:
                return VerificationResult(
                    False,
                    "attestation",
                    f"failed to fetch attestation bundle {bundle_url}: {error}",
                )
            ok, detail = _verify_offline_attestation_bundle(
                bundle_bytes, expected_sha256=actual_sha, expected_repo=repo
            )
            if not ok:
                return VerificationResult(False, "attestation", detail)
            return VerificationResult(
                True,
                "attestation",
                detail,
                {
                    "method": "attestation",
                    "verified-at": stamp,
                    "repo": repo,
                    "bundle-url": bundle_url,
                    "sha256": actual_sha,
                },
            )
        with tempfile.TemporaryDirectory(prefix="toolroom-attest-") as scratch:
            artifact_path = Path(scratch) / (
                asset_name.rsplit("/", 1)[-1] or "artifact"
            )
            artifact_path.write_bytes(data)
            code, output = do_run(
                ["gh", "attestation", "verify", str(artifact_path), "--repo", repo],
                Path(scratch),
            )
        if code != 0:
            return VerificationResult(
                False,
                "attestation",
                f"gh attestation verify failed for {repo} (exit {code}): {output}",
            )
        return VerificationResult(
            True,
            "attestation",
            f"GitHub attestation verified for {repo}",
            {
                "method": "attestation",
                "verified-at": stamp,
                "repo": repo,
                "sha256": actual_sha,
            },
        )

    # method == "cosign"
    identity = str(rule.get("identity", ""))
    identity_regexp = str(
        rule.get("identity_regexp", "") or rule.get("identity-regexp", "")
    )
    issuer = str(rule.get("oidc_issuer", "") or rule.get("oidc-issuer", ""))
    if (not identity and not identity_regexp) or not issuer:
        return VerificationResult(
            False,
            "cosign",
            "cosign verify rule requires oidc_issuer and identity (or identity_regexp)",
        )
    bundle_url = _find_asset_url(
        asset_name,
        url,
        release_assets,
        explicit_url=str(rule.get("bundle_url", "") or rule.get("bundle-url", "")),
        file_pattern=str(rule.get("file", "")),
        suffixes=(".bundle", ".sigstore.json"),
    )
    if not bundle_url:
        return VerificationResult(
            False,
            "cosign",
            f"no cosign bundle asset found for {asset_name!r}",
        )
    try:
        bundle_bytes = do_fetch(bundle_url)
    except Exception as error:
        return VerificationResult(
            False,
            "cosign",
            f"failed to fetch cosign bundle {bundle_url}: {error}",
        )
    with tempfile.TemporaryDirectory(prefix="toolroom-cosign-") as scratch:
        artifact_path = Path(scratch) / (asset_name.rsplit("/", 1)[-1] or "artifact")
        bundle_path = Path(scratch) / "bundle.json"
        artifact_path.write_bytes(data)
        bundle_path.write_bytes(bundle_bytes)
        cmd = [
            "cosign",
            "verify-blob",
            "--bundle",
            str(bundle_path),
            "--certificate-oidc-issuer",
            issuer,
        ]
        if identity:
            cmd.extend(["--certificate-identity", identity])
        else:
            cmd.extend(["--certificate-identity-regexp", identity_regexp])
        cmd.append(str(artifact_path))
        code, output = do_run(cmd, Path(scratch))
    if code != 0:
        return VerificationResult(
            False,
            "cosign",
            f"cosign verify-blob failed (exit {code}): {output}",
        )
    return VerificationResult(
        True,
        "cosign",
        f"cosign verified ({identity or identity_regexp})",
        {
            "method": "cosign",
            "verified-at": stamp,
            "identity": identity or identity_regexp,
            "oidc-issuer": issuer,
            "bundle-url": bundle_url,
            "sha256": actual_sha,
        },
    )
