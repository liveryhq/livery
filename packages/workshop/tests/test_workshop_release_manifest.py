"""Tests for verified release-asset manifests, probing, and multi-target waves."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from livery import git
from livery.footman import Failed
from livery.forge import Asset, Repository
from livery.forge.testing import FakeForge
from livery.strongroom import digest_of
from livery.workshop import (
    RELEASE_MANIFEST_ASSET,
    CompositeRegistry,
    Package,
    RegistryTarget,
    ReleaseRegistry,
    build_release_manifest,
    parse_release_manifest,
    restore_release_assets,
    upload_release_assets,
    verify_asset_digest,
)
from livery.workshop._publish import (
    DIST_MANIFEST,
    MANIFEST,
    isolated_publish_release,
    publish_release,
)

if TYPE_CHECKING:
    from livery.workshop._publish import Registry

_FAILURES = (Failed, SystemExit)
OWNER = "acme"
REPO = "demo"


def _git_repo(tmp_path: Path, *, extra_workshop: str = "") -> Path:
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@acme.example"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "remote", "add", "origin", f"https://github.com/{OWNER}/{REPO}.git"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    (root / "workshop.toml").write_text(
        f"""
[workspace]
name = "demo"
description = "Demo workspace."
extensions = ["python", "conan"]

[forge]
kind = "github"
owner = "{OWNER}"
{extra_workshop}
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
    subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "--no-gpg-sign", "-qm", "init"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return root


def _alpha(root: Path) -> Package:
    return Package(
        directory=root / "packages" / "alpha",
        path="packages/alpha",
        name="demo-alpha",
        depends=(),
        extensions=("python",),
    )


def _wire_fake(
    monkeypatch: pytest.MonkeyPatch,
    *,
    owner: str = OWNER,
    repo_name: str = REPO,
    extra_repos: tuple[tuple[str, str], ...] = (),
) -> tuple[FakeForge, Repository]:
    fake = FakeForge()
    fake.create_repo(owner, repo_name)
    for other_owner, other_name in extra_repos:
        fake.create_repo(other_owner, other_name)
    repository = fake.repository(owner, repo_name)
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_forge", lambda _r, **_kw: fake
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _r: repository
    )
    monkeypatch.setattr("livery.workshop.this_repository", lambda _r: repository)
    monkeypatch.setattr("livery.workshop.this_forge", lambda _r, **_kw: fake)
    return fake, repository


# --- Refusals first ----------------------------------------------------------


def test_manifest_naming_absent_asset_or_wrong_tag_binding_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _git_repo(tmp_path)
    fake, repo = _wire_fake(monkeypatch)
    tag = "packages/alpha/v0.2.0"
    fake.create_tag(OWNER, REPO, tag)
    repo.release.create(tag, name="demo-alpha 0.2.0")

    # Wrong tag binding refuses before any digest is checked.
    _m, bad_binding = build_release_manifest(
        repository=f"{OWNER}/{REPO}",
        tag="packages/alpha/v0.1.0",
        package="demo-alpha",
        version="0.2.0",
        commit="a" * 40,
        assets={"demo_alpha-0.2.0-py3-none-any.whl": b"wheel"},
    )
    with pytest.raises(_FAILURES, match="binding mismatch on tag"):
        parse_release_manifest(
            bad_binding,
            expected_repository=f"{OWNER}/{REPO}",
            expected_tag=tag,
            expected_package="demo-alpha",
            expected_version="0.2.0",
        )

    # Manifest naming an asset that is not attached to the release refuses.
    _m2, encoded = build_release_manifest(
        repository=f"{OWNER}/{REPO}",
        tag=tag,
        package="demo-alpha",
        version="0.2.0",
        commit="a" * 40,
        assets={"demo_alpha-0.2.0-py3-none-any.whl": b"wheel"},
    )
    repo.release.upload_asset(tag, RELEASE_MANIFEST_ASSET, encoded)
    target = RegistryTarget(kind="python", url=f"fake://{OWNER}/{REPO}", releases=True)
    with pytest.raises(_FAILURES, match="manifest names absent asset"):
        restore_release_assets(
            root,
            kind="python",
            package_name="demo-alpha",
            version="0.2.0",
            dest=tmp_path / "out",
            target=target,
        )


def test_unregistered_digest_algorithm_refuses_naming_it() -> None:
    with pytest.raises(_FAILURES, match="unregistered digest algorithm 'md5'"):
        build_release_manifest(
            repository=f"{OWNER}/{REPO}",
            tag="packages/alpha/v0.2.0",
            package="demo-alpha",
            version="0.2.0",
            commit="a" * 40,
            assets={"a.whl": b"bytes"},
            algorithm="md5",
        )

    bad_json = json.dumps(
        {
            "schema": 1,
            "algorithm": "blake2b",
            "binding": {
                "repository": f"{OWNER}/{REPO}",
                "tag": "packages/alpha/v0.2.0",
                "package": "demo-alpha",
                "version": "0.2.0",
                "commit": "a" * 40,
            },
            "assets": {"a.whl": "blake2b:" + "0" * 64},
        }
    ).encode("utf-8")
    with pytest.raises(_FAILURES, match="unregistered digest algorithm 'blake2b'"):
        parse_release_manifest(bad_json)


def test_unlisted_asset_on_release_and_forge_digest_disagreement_refuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _git_repo(tmp_path)
    fake, repo = _wire_fake(monkeypatch)
    tag = "packages/alpha/v0.2.0"
    fake.create_tag(OWNER, REPO, tag)
    pkg = _alpha(root)
    dist = pkg.directory / "dist"
    dist.mkdir()
    whl = dist / "demo_alpha-0.2.0-py3-none-any.whl"
    whl.write_bytes(b"wheel-bytes")

    assert upload_release_assets(root, package=pkg, version="0.2.0", files=[whl])
    # Permitted sidecars are allowed, but an unlisted extra artifact refuses.
    repo.release.upload_asset(tag, f"{RELEASE_MANIFEST_ASSET}.ssh.sig", b"sig")
    target = RegistryTarget(kind="python", url=f"fake://{OWNER}/{REPO}", releases=True)
    written = restore_release_assets(
        root,
        kind="python",
        package_name="demo-alpha",
        version="0.2.0",
        dest=tmp_path / "ok",
        target=target,
    )
    assert [p.name for p in written] == [whl.name]

    repo.release.upload_asset(tag, "sneaky.whl", b"evil")
    with pytest.raises(_FAILURES, match="unlisted asset"):
        restore_release_assets(
            root,
            kind="python",
            package_name="demo-alpha",
            version="0.2.0",
            dest=tmp_path / "bad",
            target=target,
        )

    # Forge digest disagreeing with manifest refuses.
    expected = digest_of(b"wheel-bytes")
    with pytest.raises(_FAILURES, match="disagrees with release manifest"):
        verify_asset_digest(
            whl.name,
            b"wheel-bytes",
            expected=expected,
            forge_digest="sha256:" + "0" * 64,
        )


def test_rerun_walks_past_matching_bytes_refuses_mismatch_and_uploads_manifest_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _git_repo(tmp_path)
    fake, repo = _wire_fake(monkeypatch)
    tag = "packages/alpha/v0.2.0"
    fake.create_tag(OWNER, REPO, tag)
    pkg = _alpha(root)
    dist = pkg.directory / "dist"
    dist.mkdir()
    whl = dist / "demo_alpha-0.2.0-py3-none-any.whl"
    sdist = dist / "demo_alpha-0.2.0.tar.gz"
    whl.write_bytes(b"wheel-v1")
    sdist.write_bytes(b"sdist-v1")

    # Simulate an interrupted wave: one artifact landed, manifest did not.
    repo.release.create(tag, name="demo-alpha 0.2.0")
    repo.release.upload_asset(tag, whl.name, b"wheel-v1")
    probe = ReleaseRegistry(root, repository=repo, repo_slug=f"{OWNER}/{REPO}")
    assert probe.versions("demo-alpha") == ()

    # Re-run walks past matching whl, uploads missing sdist, seals manifest last.
    assert upload_release_assets(root, package=pkg, version="0.2.0", files=[whl, sdist])
    names_in_order = [asset.name for asset in repo.release.assets(tag)]
    assert names_in_order[-1] == RELEASE_MANIFEST_ASSET
    assert probe.versions("demo-alpha") == ("0.2.0",)

    # Second re-run with identical bytes walks past everything and returns False.
    assert not upload_release_assets(
        root, package=pkg, version="0.2.0", files=[whl, sdist]
    )

    # Mutating local bytes on a re-run refuses loudly (write-once immutability).
    whl.write_bytes(b"wheel-v2-mutated")
    with pytest.raises(_FAILURES, match="releases are immutable"):
        upload_release_assets(root, package=pkg, version="0.2.0", files=[whl, sdist])


def test_forge_without_asset_digest_verifies_from_manifest_and_names_witness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _git_repo(tmp_path)
    fake, repo = _wire_fake(monkeypatch)
    tag = "packages/alpha/v0.2.0"
    fake.create_tag(OWNER, REPO, tag)
    pkg = _alpha(root)
    dist = pkg.directory / "dist"
    dist.mkdir()
    whl = dist / "demo_alpha-0.2.0-py3-none-any.whl"
    whl.write_bytes(b"gitea-wheel")
    upload_release_assets(root, package=pkg, version="0.2.0", files=[whl])

    # Strip Asset.digest as Gitea and GitLab do.
    real_assets = repo.release.assets
    monkeypatch.setattr(
        repo.release,
        "assets",
        lambda t: tuple(replace(a, digest="") for a in real_assets(t)),
    )
    capsys.readouterr()
    target = RegistryTarget(kind="python", url=f"fake://{OWNER}/{REPO}", releases=True)
    written = restore_release_assets(
        root,
        kind="python",
        package_name="demo-alpha",
        version="0.2.0",
        dest=tmp_path / "dl",
        target=target,
    )
    assert len(written) == 1 and written[0].read_bytes() == b"gitea-wheel"
    out = capsys.readouterr().out
    assert "manifest (forge reported no digest)" in out


# --- Round trips and multi-target waves --------------------------------------


def test_release_probe_and_restore_serve_python_find_links_and_foreign_conan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extra = """
[[registries.python]]
store = "releases"

[[registries.conan]]
store = "releases"
repository = "vendor/native-lib"
"""
    root = _git_repo(tmp_path, extra_workshop=extra)
    fake, _own_repo = _wire_fake(monkeypatch, extra_repos=(("vendor", "native-lib"),))

    # Own-repo python release publish -> ReleaseRegistry -> restore_release_assets.
    py_tag = "packages/alpha/v0.2.0"
    fake.create_tag(OWNER, REPO, py_tag)
    pkg = _alpha(root)
    dist = pkg.directory / "dist"
    dist.mkdir()
    whl = dist / "demo_alpha-0.2.0-py3-none-any.whl"
    whl.write_bytes(b"python-wheel-bytes")
    assert upload_release_assets(root, package=pkg, version="0.2.0", files=[whl])

    py_probe = ReleaseRegistry(root)
    assert py_probe.versions("demo-alpha") == ("0.2.0",)
    restored = restore_release_assets(
        root,
        kind="python",
        package_name="demo-alpha",
        version="0.2.0",
        dest=tmp_path / "find-links",
    )
    assert [p.name for p in restored] == [whl.name]
    assert restored[0].read_bytes() == b"python-wheel-bytes"

    # Foreign conan repository release store restores cleanly without workspace member.
    foreign_repo = fake.repository("vendor", "native-lib")
    conan_tag = "packages/widget/v1.4.0"
    fake.create_tag("vendor", "native-lib", conan_tag)
    cache_file = "vendor-widget-1.4.0-linux-x64.tgz"
    foreign_repo.release.create(conan_tag, name="vendor-widget 1.4.0")
    foreign_repo.release.upload_asset(conan_tag, cache_file, b"foreign-conan-cache")
    _m, encoded = build_release_manifest(
        repository="vendor/native-lib",
        tag=conan_tag,
        package="vendor-widget",
        version="1.4.0",
        commit="b" * 40,
        assets={cache_file: b"foreign-conan-cache"},
    )
    foreign_repo.release.upload_asset(conan_tag, RELEASE_MANIFEST_ASSET, encoded)

    foreign_written = restore_release_assets(
        root,
        kind="conan",
        package_name="vendor-widget",
        version="1.4.0",
        dest=tmp_path / "conan-dl",
        wanted_names=(cache_file,),
    )
    assert [p.name for p in foreign_written] == [cache_file]
    assert foreign_written[0].read_bytes() == b"foreign-conan-cache"


class _MemoryRegistry:
    """In-memory Registry stub for multi-target wave testing."""

    def __init__(self) -> None:
        self._served: dict[str, set[str]] = {}

    def serve(self, name: str, version: str) -> None:
        self._served.setdefault(name, set()).add(version)

    def versions(self, name: str) -> tuple[str, ...]:
        return tuple(sorted(self._served.get(name, ())))


def test_isolated_and_standard_waves_support_releases_only_and_multi_target_probing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extra = """
[[registries.python]]
url = "https://idx.example/simple"
publish = "https://idx.example/upload"

[[registries.python]]
store = "releases"
"""
    root = _git_repo(tmp_path, extra_workshop=extra)
    fake, repo = _wire_fake(monkeypatch)
    # Prepare release manifest + changelog + dists on a release squash commit.
    pkg = _alpha(root)
    (root / MANIFEST).write_text(
        json.dumps({"members": [{"dir": "alpha", "version": "0.2.0"}]}),
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "--no-gpg-sign", "-qm", "release: demo-alpha 0.2.0"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    sha = git.head_sha(root)

    dist = pkg.directory / "dist"
    dist.mkdir()
    whl = dist / "demo_alpha-0.2.0-py3-none-any.whl"
    whl.write_bytes(b"multi-target-wheel")
    (root / DIST_MANIFEST).write_text(
        json.dumps(
            {
                "ref": sha,
                "members": {
                    "packages/alpha": {
                        "files": {
                            "demo_alpha-0.2.0-py3-none-any.whl": digest_of(
                                b"multi-target-wheel"
                            ).encoded
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    # Intercept cut_tag so local git tag is created AND mirrored onto FakeForge.
    def _cut_tag(repo_root: Path, tag: str, commit: str) -> None:
        if tag not in git.tags(repo_root):
            subprocess.run(
                ["git", "tag", tag, commit],
                cwd=repo_root,
                check=True,
                capture_output=True,
            )
        if tag not in fake.repository(OWNER, REPO).tags():
            fake.create_tag(OWNER, REPO, tag)

    monkeypatch.setattr("livery.workshop._publish.cut_tag", _cut_tag)
    monkeypatch.setattr(
        "livery.workshop._publish.verify_release", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        "livery.workshop._publish.movement_check", lambda *_a, **_kw: None
    )

    http_reg = _MemoryRegistry()
    release_reg = ReleaseRegistry(root, repository=repo, repo_slug=f"{OWNER}/{REPO}")
    combined: Registry = CompositeRegistry((http_reg, release_reg))

    http_uploads: list[str] = []

    def _fake_http_upload(package: Package, url: str, tok: str) -> bool:
        del tok
        http_uploads.append(f"{package.name}@{url}")
        http_reg.serve(package.name, "0.2.0")
        return True

    receipts = isolated_publish_release(
        root,
        ref=sha,
        registry_for=lambda _p: combined,
        uploader=_fake_http_upload,
        probe_timeout=5,
        probe_poll=0.01,
    )
    assert len(receipts) == 1 and receipts[0].published is True
    assert http_uploads == ["demo-alpha@https://idx.example/upload"]
    assert release_reg.versions("demo-alpha") == ("0.2.0",)
    assert combined.versions("demo-alpha") == ("0.2.0",)

    # CompositeRegistry requires EVERY wrapped target to serve a version.
    empty_reg = _MemoryRegistry()
    assert CompositeRegistry((http_reg, empty_reg)).versions("demo-alpha") == ()

    # Standard publish_release with releases-only python works with index_url="".
    rel_root = _git_repo(
        tmp_path / "rel_only",
        extra_workshop='\n[[registries.python]]\nstore = "releases"\n',
    )
    (rel_root / MANIFEST).write_text(
        json.dumps({"members": [{"dir": "alpha", "version": "0.2.0"}]}),
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=rel_root, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "--no-gpg-sign", "-qm", "release: demo-alpha 0.2.0"],
        cwd=rel_root,
        check=True,
        capture_output=True,
    )
    rel_sha = git.head_sha(rel_root)
    rel_fake, rel_repo = _wire_fake(monkeypatch)

    def _rel_cut_tag(repo_root: Path, tag: str, commit: str) -> None:
        if tag not in git.tags(repo_root):
            subprocess.run(
                ["git", "tag", tag, commit],
                cwd=repo_root,
                check=True,
                capture_output=True,
            )
        if tag not in rel_fake.repository(OWNER, REPO).tags():
            rel_fake.create_tag(OWNER, REPO, tag)

    monkeypatch.setattr("livery.workshop._publish.cut_tag", _rel_cut_tag)
    monkeypatch.setattr("livery.workshop._lifecycle.ecosystem", lambda _p: "python")
    monkeypatch.setattr(
        "livery.workshop._lifecycle.build_release",
        lambda p, _r, **_kw: (
            (p.directory / "dist").mkdir(exist_ok=True),
            (p.directory / "dist" / "demo_alpha-0.2.0-py3-none-any.whl").write_bytes(
                b"rel-only-whl"
            ),
        ),
    )

    rel_probe = ReleaseRegistry(
        rel_root, repository=rel_repo, repo_slug=f"{OWNER}/{REPO}"
    )
    seen_targets: list[RegistryTarget] = []

    def _lifecycle_publish(
        package: Package,
        ws_root: Path,
        *,
        version: str,
        target: RegistryTarget,
        prebuilt: bool = False,
    ) -> bool:
        del prebuilt
        seen_targets.append(target)
        assert target.releases
        return upload_release_assets(
            ws_root,
            package=package,
            version=version,
            files=sorted((package.directory / "dist").glob("*")),
        )

    monkeypatch.setattr("livery.workshop._lifecycle.publish", _lifecycle_publish)
    rel_receipts = publish_release(
        rel_root,
        lambda _p: rel_probe,
        ref=rel_sha,
        probe_timeout=5,
        probe_poll=0.01,
    )
    assert len(rel_receipts) == 1 and rel_receipts[0].published is True
    assert len(seen_targets) == 1 and seen_targets[0].releases
    assert rel_probe.versions("demo-alpha") == ("0.2.0",)
    # Confirm Asset import stays cleanly typed for any forge digest override.
    assert isinstance(rel_repo.release.assets("packages/alpha/v0.2.0")[0], Asset)


def test_release_manifest_edge_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Malformed manifests, bad upload inputs, and sealed mutations all refuse."""
    with pytest.raises(_FAILURES, match="no assets"):
        build_release_manifest(
            repository="acme/demo",
            tag="packages/alpha/v0.2.0",
            package="demo-alpha",
            version="0.2.0",
            commit="a" * 40,
            assets={},
        )

    for bad_bytes, match in (
        (b"{not json", "not valid JSON"),
        (b"[]", "must be a JSON object"),
        (b'{"schema": 99}', "unsupported schema"),
        (b'{"schema": 1}', "names no digest algorithm"),
        (b'{"schema": 1, "algorithm": "sha256"}', "no binding object"),
        (
            b'{"schema": 1, "algorithm": "sha256", "binding": {}}',
            "must name tag, package, and version",
        ),
        (
            json.dumps(
                {
                    "schema": 1,
                    "algorithm": "sha256",
                    "binding": {
                        "repository": "acme/demo",
                        "tag": "t",
                        "package": "p",
                        "version": "1.0.0",
                        "commit": "a" * 40,
                    },
                    "assets": {},
                }
            ).encode(),
            "lists no assets",
        ),
        (
            json.dumps(
                {
                    "schema": 1,
                    "algorithm": "sha256",
                    "binding": {
                        "repository": "acme/demo",
                        "tag": "t",
                        "package": "p",
                        "version": "1.0.0",
                        "commit": "a" * 40,
                    },
                    "assets": {"a.whl": 123},
                }
            ).encode(),
            "invalid asset entry",
        ),
        (
            json.dumps(
                {
                    "schema": 1,
                    "algorithm": "sha256",
                    "binding": {
                        "repository": "acme/demo",
                        "tag": "t",
                        "package": "p",
                        "version": "1.0.0",
                        "commit": "a" * 40,
                    },
                    "assets": {"a.whl": "not-a-digest"},
                }
            ).encode(),
            "OCI grammar",
        ),
    ):
        with pytest.raises(_FAILURES, match=match):
            parse_release_manifest(bad_bytes)

    with pytest.raises(_FAILURES, match="invalid asset digest"):
        verify_asset_digest(
            "a.whl",
            b"ok",
            expected=digest_of(b"ok"),
            forge_digest="bogus",
        )

    root = _git_repo(tmp_path)
    fake, _repo = _wire_fake(monkeypatch)
    pkg = _alpha(root)
    tag = "packages/alpha/v0.2.0"
    fake.create_tag(OWNER, REPO, tag)

    with pytest.raises(_FAILURES, match="no release files"):
        upload_release_assets(root, package=pkg, version="0.2.0", files=[])

    dup = tmp_path / "a.whl"
    dup.write_bytes(b"x")
    with pytest.raises(_FAILURES, match="duplicate release asset filename"):
        upload_release_assets(root, package=pkg, version="0.2.0", files=[dup, dup])

    reserved = tmp_path / RELEASE_MANIFEST_ASSET
    reserved.write_bytes(b"{}")
    with pytest.raises(_FAILURES, match="reserved release manifest name"):
        upload_release_assets(root, package=pkg, version="0.2.0", files=[reserved])

    # Sealed release refuses adding a new file on re-run (manifest digest differs).
    f1 = tmp_path / "one.whl"
    f2 = tmp_path / "two.whl"
    f1.write_bytes(b"1")
    f2.write_bytes(b"2")
    assert upload_release_assets(root, package=pkg, version="0.2.0", files=[f1])
    with pytest.raises(_FAILURES, match="already sealed by a different"):
        upload_release_assets(root, package=pkg, version="0.2.0", files=[f1, f2])

    # Restoring when no release store is declared refuses clearly.
    with pytest.raises(_FAILURES, match="no python release store declared"):
        restore_release_assets(
            root,
            kind="python",
            package_name="demo-alpha",
            version="0.2.0",
            dest=tmp_path / "none",
        )

    # Invalid foreign repository slug refuses clearly.
    bad_target = RegistryTarget(
        kind="python", url="fake://bad", releases=True, read_only=True, repository="bad"
    )
    with pytest.raises(_FAILURES, match="expected 'owner/repo'"):
        restore_release_assets(
            root,
            kind="python",
            package_name="demo-alpha",
            version="0.2.0",
            dest=tmp_path / "bad_repo",
            target=bad_target,
        )

    # CompositeRegistry over empty sequence returns ().
    assert CompositeRegistry(()).versions("demo-alpha") == ()
