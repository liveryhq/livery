"""End-to-end tests for verified ``store = "releases"`` publish and restore.

Covers both deterministic Gitea-lane rehearsals (always run in CI) and a live
host-mode Gitea lodge proof (run when ``LIVERY_LIVE_LODGE_PROOF=1`` is set,
using real Gitea HTTP API, real git push/tags, real OpenSSH ``ssh-keygen``
signing and verification, and write-once immutability).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from livery.footman import Failed
from livery.forge import GiteaForge
from livery.forge.testing import FakeForge
from livery.workshop import Package
from livery.workshop._registries import RegistryTarget
from livery.workshop._release_store import (
    RELEASE_MANIFEST_ASSET,
    RELEASE_SIGNING_KEY_ENV,
    SSH_SIG_ASSET,
    ReleaseRegistry,
    restore_release_assets,
    upload_release_assets,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

_FAILURES = (Failed, SystemExit)


def _git(cwd: Path, *args: str) -> str:
    """Run an unsigned git command in *cwd* and return stripped stdout."""
    proc = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Lodge Bot",
            "-c",
            "user.email=bot@lodge.test",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _generate_ssh_keypair(tmp_path: Path, label: str) -> tuple[Path, str]:
    """Generate an ephemeral unencrypted Ed25519 SSH keypair for testing."""
    key_path = tmp_path / f"id_ed25519_{label}"
    subprocess.run(
        [
            "ssh-keygen",
            "-q",
            "-t",
            "ed25519",
            "-N",
            "",
            "-C",
            f"{label}@lodge.test",
            "-f",
            str(key_path),
        ],
        check=True,
        capture_output=True,
    )
    parts = Path(f"{key_path}.pub").read_text(encoding="utf-8").strip().split()[:2]
    return key_path, " ".join(parts)


def _write_allowed_signers(path: Path, entries: Sequence[tuple[str, str]]) -> Path:
    """Write an OpenSSH ``allowed_signers`` file for namespace ``livery-release``."""
    lines = [
        f'{principal} namespaces="livery-release" {pubkey}'
        for principal, pubkey in entries
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _seed_workspace(
    root: Path,
    *,
    forge_kind: str,
    owner: str,
    repo_name: str,
    remote_url: str,
    extra_workshop: str = "",
    forge_url: str = "",
) -> tuple[Path, Package]:
    """Initialize a minimal git workspace with one Python package member."""
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "remote", "add", "origin", remote_url)
    url_line = f'url = "{forge_url}"\n' if forge_url else ""
    (root / "workshop.toml").write_text(
        f"""
[workspace]
name = "{repo_name}"
description = "Verified release E2E workspace."
extensions = ["python"]

[forge]
kind = "{forge_kind}"
owner = "{owner}"
{url_line}{extra_workshop}
""".lstrip(),
        encoding="utf-8",
    )
    pkg_dir = root / "packages" / "alpha"
    (pkg_dir / "src" / "demo_alpha").mkdir(parents=True)
    (pkg_dir / "src" / "demo_alpha" / "__init__.py").write_text(
        '__version__ = "0.2.0"\n', encoding="utf-8"
    )
    (pkg_dir / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "demo-alpha"\n', encoding="utf-8"
    )
    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "demo-alpha"\nversion = "0.2.0"\n', encoding="utf-8"
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "chore: seed workspace")
    pkg = Package(
        directory=pkg_dir,
        path="packages/alpha",
        name="demo-alpha",
        depends=(),
        extensions=("python",),
    )
    return root, pkg


def test_e2e_verified_release_refuses_unsigned_tampered_and_untrusted_on_gitea_lane(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refusal-first Gitea-lane E2E: unsigned, untrusted, and tampered assets refuse."""
    owner, repo_name = "lodge-org", "producer"
    trusted_key, trusted_pub = _generate_ssh_keypair(tmp_path, "trusted")
    rogue_key, _rogue_pub = _generate_ssh_keypair(tmp_path, "rogue")

    producer_root, pkg = _seed_workspace(
        tmp_path / "producer",
        forge_kind="gitea",
        owner=owner,
        repo_name=repo_name,
        remote_url=f"http://localhost:3000/{owner}/{repo_name}.git",
        forge_url="http://localhost:3000",
        extra_workshop='[release]\nsign = "ssh"\n',
    )
    consumer_root, _consumer_pkg = _seed_workspace(
        tmp_path / "consumer",
        forge_kind="gitea",
        owner=owner,
        repo_name="consumer",
        remote_url=f"http://localhost:3000/{owner}/consumer.git",
        forge_url="http://localhost:3000",
        extra_workshop=f"""
[[registries.python]]
store = "releases"
repository = "{owner}/{repo_name}"
verify-scheme = "ssh"
verify-signers = "allowed_signers"
verify-principal = "release@lodge.test"
""",
    )
    _write_allowed_signers(
        consumer_root / "allowed_signers",
        [("release@lodge.test", trusted_pub)],
    )

    fake = FakeForge()
    prod_repo = fake.create_repo(owner, repo_name)
    fake.create_repo(owner, "consumer")

    # Simulate Gitea's lack of Asset.digest on release assets.
    real_assets = prod_repo.release.assets

    def _assets_without_digest(tag: str) -> tuple[object, ...]:
        from dataclasses import replace

        return tuple(replace(asset, digest="") for asset in real_assets(tag))

    monkeypatch.setattr(prod_repo.release, "assets", _assets_without_digest)
    real_repo = fake.repository
    monkeypatch.setattr(
        fake,
        "repository",
        lambda o, n: prod_repo if (o, n) == (owner, repo_name) else real_repo(o, n),
    )
    monkeypatch.setattr("livery.workshop.this_forge", lambda _r: fake)
    monkeypatch.setattr("livery.workshop._forge_lane.this_forge", lambda _r: fake)
    monkeypatch.setattr("livery.workshop.this_repository", lambda _r: prod_repo)
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _r: prod_repo
    )

    # 1. Unsigned release refuses under consumer's SSH verification policy.
    fake.create_tag(owner, repo_name, "packages/alpha/v0.1.0")
    wheel_010 = tmp_path / "demo_alpha-0.1.0-py3-none-any.whl"
    wheel_010.write_bytes(b"unsigned-wheel")
    upload_release_assets(
        producer_root,
        package=pkg,
        version="0.1.0",
        files=[wheel_010],
        sign="none",
        repository=prod_repo,
        repo_slug=f"{owner}/{repo_name}",
    )
    with pytest.raises(_FAILURES, match="requires ssh signature"):
        restore_release_assets(
            consumer_root,
            kind="python",
            package_name="demo-alpha",
            version="0.1.0",
            dest=tmp_path / "out_unsigned",
        )

    # 2. Release signed by untrusted key refuses.
    fake.create_tag(owner, repo_name, "packages/alpha/v0.2.0")
    wheel_020 = tmp_path / "demo_alpha-0.2.0-py3-none-any.whl"
    wheel_020.write_bytes(b"untrusted-wheel")
    upload_release_assets(
        producer_root,
        package=pkg,
        version="0.2.0",
        files=[wheel_020],
        signing_key=rogue_key,
        repository=prod_repo,
        repo_slug=f"{owner}/{repo_name}",
    )
    with pytest.raises(_FAILURES, match=r"signature|verify"):
        restore_release_assets(
            consumer_root,
            kind="python",
            package_name="demo-alpha",
            version="0.2.0",
            dest=tmp_path / "out_untrusted",
        )

    # 3. Validly signed release whose wheel bytes are tampered in transit refuses
    #    even though Gitea reports no Asset.digest.
    fake.create_tag(owner, repo_name, "packages/alpha/v0.3.0")
    wheel_030 = tmp_path / "demo_alpha-0.3.0-py3-none-any.whl"
    wheel_030.write_bytes(b"good-wheel-bytes")
    upload_release_assets(
        producer_root,
        package=pkg,
        version="0.3.0",
        files=[wheel_030],
        signing_key=trusted_key,
        repository=prod_repo,
        repo_slug=f"{owner}/{repo_name}",
    )
    real_download = prod_repo.release.download_asset

    def _corrupt_wheel(tag: str, name: str) -> bytes:
        if tag == "packages/alpha/v0.3.0" and name == wheel_030.name:
            return b"corrupted-wheel-bytes"
        return real_download(tag, name)

    monkeypatch.setattr(prod_repo.release, "download_asset", _corrupt_wheel)
    with pytest.raises(_FAILURES, match="do not match the release manifest digest"):
        restore_release_assets(
            consumer_root,
            kind="python",
            package_name="demo-alpha",
            version="0.3.0",
            dest=tmp_path / "out_tampered",
        )


def test_e2e_verified_release_ssh_signed_publish_probe_and_consumer_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Producer publishes SSH-signed release; foreign consumer probes and restores."""
    owner, repo_name = "lodge-org", "producer"
    trusted_key, trusted_pub = _generate_ssh_keypair(tmp_path, "release")

    producer_root, pkg = _seed_workspace(
        tmp_path / "producer",
        forge_kind="gitea",
        owner=owner,
        repo_name=repo_name,
        remote_url=f"http://localhost:3000/{owner}/{repo_name}.git",
        forge_url="http://localhost:3000",
        extra_workshop='[release]\nsign = "ssh"\n',
    )
    consumer_root, _consumer_pkg = _seed_workspace(
        tmp_path / "consumer",
        forge_kind="gitea",
        owner=owner,
        repo_name="consumer",
        remote_url=f"http://localhost:3000/{owner}/consumer.git",
        forge_url="http://localhost:3000",
        extra_workshop=f"""
[[registries.python]]
store = "releases"
repository = "{owner}/{repo_name}"
verify-scheme = "ssh"
verify-signers = "allowed_signers"
verify-principal = "release@lodge.test"
""",
    )
    _write_allowed_signers(
        consumer_root / "allowed_signers",
        [("release@lodge.test", trusted_pub)],
    )

    fake = FakeForge()
    prod_repo = fake.create_repo(owner, repo_name)
    fake.create_repo(owner, "consumer")
    fake.create_tag(owner, repo_name, "packages/alpha/v0.2.0")

    real_assets = prod_repo.release.assets

    def _assets_without_digest(tag: str) -> tuple[object, ...]:
        from dataclasses import replace

        return tuple(replace(asset, digest="") for asset in real_assets(tag))

    monkeypatch.setattr(prod_repo.release, "assets", _assets_without_digest)
    real_repo = fake.repository
    monkeypatch.setattr(
        fake,
        "repository",
        lambda o, n: prod_repo if (o, n) == (owner, repo_name) else real_repo(o, n),
    )
    monkeypatch.setattr("livery.workshop.this_forge", lambda _r: fake)
    monkeypatch.setattr("livery.workshop._forge_lane.this_forge", lambda _r: fake)
    monkeypatch.setattr("livery.workshop.this_repository", lambda _r: prod_repo)
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _r: prod_repo
    )

    wheel = tmp_path / "demo_alpha-0.2.0-py3-none-any.whl"
    wheel.write_bytes(b"verified-gitea-wheel")

    monkeypatch.setenv(RELEASE_SIGNING_KEY_ENV, trusted_key.read_text(encoding="utf-8"))
    assert upload_release_assets(
        producer_root,
        package=pkg,
        version="0.2.0",
        files=[wheel],
        repository=prod_repo,
        repo_slug=f"{owner}/{repo_name}",
    )

    # Atomic probe via ReleaseRegistry sees the sealed release.
    probe = ReleaseRegistry(
        consumer_root,
        target=RegistryTarget(
            kind="python",
            url=f"http://localhost:3000/{owner}/{repo_name}",
            releases=True,
            read_only=True,
            repository=f"{owner}/{repo_name}",
        ),
        repository=prod_repo,
        repo_slug=f"{owner}/{repo_name}",
    )
    assert probe.versions("demo-alpha") == ("0.2.0",)

    # Consumer verifies SSHSIG and manifest digest (naming Gitea's absent digest).
    capsys.readouterr()
    restored = restore_release_assets(
        consumer_root,
        kind="python",
        package_name="demo-alpha",
        version="0.2.0",
        dest=tmp_path / "out_verified",
    )
    assert [p.name for p in restored] == [wheel.name]
    assert restored[0].read_bytes() == b"verified-gitea-wheel"
    out = capsys.readouterr().out
    assert "ssh: release@lodge.test" in out
    assert "manifest (forge reported no digest)" in out


@pytest.mark.skipif(
    os.environ.get("LIVERY_LIVE_LODGE_PROOF") != "1",
    reason="live Gitea lodge proof runs when LIVERY_LIVE_LODGE_PROOF=1",
)
def test_live_gitea_lodge_ssh_signed_release_publish_and_consumer_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Live proof against a running Gitea lodge over real HTTP + git + ssh-keygen.

    Expects ``LIVERY_LIVE_LODGE_URL``, ``LIVERY_LIVE_LODGE_TOKEN``, and
    ``LIVERY_LIVE_LODGE_OWNER`` (or a running lodge named by
    ``LIVERY_LIVE_LODGE_NAME``, default ``verified-release-proof``).
    """
    from livery.forge.testing import lodge_credentials

    url = os.environ.get("LIVERY_LIVE_LODGE_URL", "").strip()
    token = os.environ.get("LIVERY_LIVE_LODGE_TOKEN", "").strip()
    owner = os.environ.get("LIVERY_LIVE_LODGE_OWNER", "").strip() or "livery"
    if not (url and token):
        lodge_name = os.environ.get(
            "LIVERY_LIVE_LODGE_NAME", "verified-release-proof"
        ).strip()
        creds = lodge_credentials("gitea", name=lodge_name)
        assert creds, f"lodge {lodge_name!r} is not running or missing"
        url = creds["GITEA_URL"]
        token = creds["GITEA_TOKEN"]

    forge = GiteaForge(f"{url.rstrip('/')}/api/v1", token=token)
    repo_name = f"verified-release-{os.getpid()}"
    prod_repo = forge.create_repo(owner, repo_name, private=False)

    trusted_key, trusted_pub = _generate_ssh_keypair(tmp_path, "live")
    rogue_key, _rogue_pub = _generate_ssh_keypair(tmp_path, "rogue")

    # Authenticated HTTP remote URL for real git push of main and release tags.
    scheme, _, rest = url.partition("://")
    push_url = (
        f"{scheme}://livery-admin:{token}@{rest.rstrip('/')}/{owner}/{repo_name}.git"
    )

    producer_root, pkg = _seed_workspace(
        tmp_path / "live_producer",
        forge_kind="gitea",
        owner=owner,
        repo_name=repo_name,
        remote_url=push_url,
        forge_url=url,
        extra_workshop='[release]\nsign = "ssh"\n',
    )
    _git(producer_root, "push", "-q", "--force", "-u", "origin", "main")
    for tag in ("packages/alpha/v0.2.0", "packages/alpha/v0.3.0"):
        _git(producer_root, "tag", tag)
        _git(producer_root, "push", "-q", "origin", tag)

    consumer_root, _consumer_pkg = _seed_workspace(
        tmp_path / "live_consumer",
        forge_kind="gitea",
        owner=owner,
        repo_name="live-consumer",
        remote_url=f"{url.rstrip('/')}/{owner}/live-consumer.git",
        forge_url=url,
        extra_workshop=f"""
[[registries.python]]
store = "releases"
repository = "{owner}/{repo_name}"
verify-scheme = "ssh"
verify-signers = "allowed_signers"
verify-principal = "release@lodge.test"
""",
    )
    _write_allowed_signers(
        consumer_root / "allowed_signers",
        [("release@lodge.test", trusted_pub)],
    )

    monkeypatch.setattr("livery.workshop.this_forge", lambda _r: forge)
    monkeypatch.setattr("livery.workshop._forge_lane.this_forge", lambda _r: forge)
    monkeypatch.setattr("livery.workshop.this_repository", lambda _r: prod_repo)
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _r: prod_repo
    )

    # 1. Publish SSH-signed release v0.2.0 to real Gitea lodge.
    wheel = tmp_path / "demo_alpha-0.2.0-py3-none-any.whl"
    wheel.write_bytes(b"live-gitea-lodge-signed-wheel-bytes")
    monkeypatch.setenv(RELEASE_SIGNING_KEY_ENV, trusted_key.read_text(encoding="utf-8"))
    assert upload_release_assets(
        producer_root,
        package=pkg,
        version="0.2.0",
        files=[wheel],
        repository=prod_repo,
        repo_slug=f"{owner}/{repo_name}",
    )
    asset_names = {a.name for a in prod_repo.release.assets("packages/alpha/v0.2.0")}
    assert {wheel.name, SSH_SIG_ASSET, RELEASE_MANIFEST_ASSET} <= asset_names

    # 2. Idempotent re-run walks past identical wheel, signature, and manifest.
    assert not upload_release_assets(
        producer_root,
        package=pkg,
        version="0.2.0",
        files=[wheel],
        repository=prod_repo,
        repo_slug=f"{owner}/{repo_name}",
    )

    # 3. Write-once immutability refuses mismatched bytes under the same tag.
    mutated = tmp_path / "mutated" / wheel.name
    mutated.parent.mkdir()
    mutated.write_bytes(b"different-bytes-must-refuse")
    with pytest.raises(_FAILURES, match="different bytes"):
        upload_release_assets(
            producer_root,
            package=pkg,
            version="0.2.0",
            files=[mutated],
            repository=prod_repo,
            repo_slug=f"{owner}/{repo_name}",
        )

    # 4. Live ReleaseRegistry probe confirms v0.2.0 is served.
    probe = ReleaseRegistry(
        consumer_root,
        target=RegistryTarget(
            kind="python",
            url=f"{url.rstrip('/')}/{owner}/{repo_name}",
            releases=True,
            read_only=True,
            repository=f"{owner}/{repo_name}",
        ),
        repository=prod_repo,
        repo_slug=f"{owner}/{repo_name}",
    )
    assert "0.2.0" in probe.versions("demo-alpha")

    # 5. Live consumer restore verifies SSHSIG + manifest SHA-256 over real HTTP.
    capsys.readouterr()
    restored = restore_release_assets(
        consumer_root,
        kind="python",
        package_name="demo-alpha",
        version="0.2.0",
        dest=tmp_path / "live_restored",
    )
    assert [p.name for p in restored] == [wheel.name]
    assert restored[0].read_bytes() == b"live-gitea-lodge-signed-wheel-bytes"
    out = capsys.readouterr().out
    assert "ssh: release@lodge.test" in out
    assert "manifest (forge reported no digest)" in out

    # 6. Live unsigned release v0.3.0 refuses under consumer's SSH policy.
    wheel_030 = tmp_path / "demo_alpha-0.3.0-py3-none-any.whl"
    wheel_030.write_bytes(b"live-unsigned-wheel")
    upload_release_assets(
        producer_root,
        package=pkg,
        version="0.3.0",
        files=[wheel_030],
        sign="none",
        repository=prod_repo,
        repo_slug=f"{owner}/{repo_name}",
    )
    with pytest.raises(_FAILURES, match="requires ssh signature"):
        restore_release_assets(
            consumer_root,
            kind="python",
            package_name="demo-alpha",
            version="0.3.0",
            dest=tmp_path / "live_unsigned_out",
        )

    # 7. Live consumer with untrusted allowed_signers refuses v0.2.0.
    untrusted_signers = _write_allowed_signers(
        tmp_path / "rogue_allowed_signers",
        [("release@lodge.test", Path(f"{rogue_key}.pub").read_text("utf-8").strip())],
    )
    untrusted_target = RegistryTarget(
        kind="python",
        url=f"{url.rstrip('/')}/{owner}/{repo_name}",
        releases=True,
        read_only=True,
        repository=f"{owner}/{repo_name}",
        verify_scheme="ssh",
        verify_signers=str(untrusted_signers),
        verify_principal="release@lodge.test",
    )
    with pytest.raises(_FAILURES, match=r"signature|verify"):
        restore_release_assets(
            consumer_root,
            kind="python",
            package_name="demo-alpha",
            version="0.2.0",
            dest=tmp_path / "live_rogue_out",
            target=untrusted_target,
        )
