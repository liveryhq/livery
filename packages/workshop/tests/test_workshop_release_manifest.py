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
from livery.git.testing import seeded
from livery.strongroom import digest_of
from livery.workshop import Package
from livery.workshop._publish import (
    DIST_MANIFEST,
    isolated_publish_release,
    publish_release,
    release_manifest_path,
)
from livery.workshop._release_store import (
    RELEASE_MANIFEST_ASSET,
    ReleaseRegistry,
    build_release_manifest,
    parse_release_manifest,
    restore_release_assets,
    upload_release_assets,
    verify_asset_digest,
)
from livery.workshop_sdk import CompositeRegistry, RegistryTarget

if TYPE_CHECKING:
    from collections.abc import Sequence

    from livery.workshop._publish import Registry

_FAILURES = (Failed, SystemExit)
OWNER = "acme"
REPO = "demo"


def _build_git_repo(base: Path) -> None:
    root = base / "repo"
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
""".lstrip(),
        encoding="utf-8",
    )
    pkg_dir = root / "packages" / "alpha"
    (pkg_dir / "src" / "demo_alpha").mkdir(parents=True)
    (pkg_dir / "src" / "demo_alpha" / "__init__.py").write_text(
        '__version__ = "0.2.0"\n', encoding="utf-8"
    )
    (pkg_dir / "workshop.toml").write_text('name = "demo-alpha"\n', encoding="utf-8")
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


def _git_repo(tmp_path: Path, *, extra_workshop: str = "") -> Path:
    root = seeded(_build_git_repo, tmp_path) / "repo"
    if extra_workshop:
        with (root / "workshop.toml").open("a", encoding="utf-8") as contract:
            contract.write(f"{extra_workshop}\n")
        subprocess.run(
            ["git", "commit", "--no-gpg-sign", "-qam", "init"],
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
        "livery.workshop._forge_lane.this_repository", lambda _r: repository
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_forge", lambda _r, **_kw: fake
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_forge", lambda _r, **_kw: fake
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _r: repository
    )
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
    from workshop_installed import ensure_example_registries

    ensure_example_registries("conan")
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
    manifest_file = root / release_manifest_path(("alpha",))
    manifest_file.parent.mkdir(parents=True, exist_ok=True)
    manifest_file.write_text(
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
    rel_manifest = rel_root / release_manifest_path(("alpha",))
    rel_manifest.parent.mkdir(parents=True, exist_ok=True)
    rel_manifest.write_text(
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


# ---------------------------------------------------------------------------
# Phase 2: SSHSIG key-based signing and consumer verification policy
# ---------------------------------------------------------------------------


def _generate_ssh_keypair(tmp_path: Path, name: str = "release") -> tuple[Path, str]:
    """Generate an ephemeral unencrypted Ed25519 SSH keypair for testing."""
    key_path = tmp_path / f"id_ed25519_{name}"
    subprocess.run(
        [
            "ssh-keygen",
            "-q",
            "-t",
            "ed25519",
            "-N",
            "",
            "-C",
            f"{name}@acme.test",
            "-f",
            str(key_path),
        ],
        check=True,
        capture_output=True,
    )
    pub_parts = Path(f"{key_path}.pub").read_text(encoding="utf-8").strip().split()[:2]
    return key_path, " ".join(pub_parts)


def _write_allowed_signers(path: Path, entries: Sequence[tuple[str, str]]) -> Path:
    """Write an OpenSSH allowed_signers file from ``(principal, pubkey)`` pairs."""
    lines = [
        f'{principal} namespaces="livery-release" {pubkey}'
        for principal, pubkey in entries
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_signature_by_unnamed_signer_or_wrong_principal_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unnamed signers, wrong principals, wrong namespaces, and forged signers."""
    from livery.workshop._release_store import (
        SSH_SIG_ASSET,
        sign_manifest_ssh,
        verify_manifest_ssh,
    )

    trusted_key, trusted_pub = _generate_ssh_keypair(tmp_path, "trusted")
    untrusted_key, untrusted_pub = _generate_ssh_keypair(tmp_path, "untrusted")

    root = _git_repo(
        tmp_path,
        extra_workshop="""
[release]
sign = "ssh"

[[registries.python]]
store = "releases"
verify-scheme = "ssh"
verify-signers = "allowed_signers"
""",
    )
    signers_file = _write_allowed_signers(
        root / "allowed_signers", [("release@acme.test", trusted_pub)]
    )
    fake, repo = _wire_fake(monkeypatch)
    pkg = _alpha(root)
    tag = "packages/alpha/v0.2.0"
    fake.create_tag(OWNER, REPO, tag)

    wheel = tmp_path / "demo_alpha-0.2.0-py3-none-any.whl"
    wheel.write_bytes(b"wheel-bytes-signed")

    # 1. Signed by an untrusted key not in consumer allowed_signers -> refuse!
    #    Even if an attacker attaches an allowed_signers file to the release,
    #    consumer verification never trusts release-hosted signers.
    upload_release_assets(
        root,
        package=pkg,
        version="0.2.0",
        files=[wheel],
        signing_key=untrusted_key,
    )
    with pytest.raises(_FAILURES, match=r"allowed_signers|signature|principal"):
        restore_release_assets(
            root,
            kind="python",
            package_name="demo-alpha",
            version="0.2.0",
            dest=tmp_path / "out_untrusted",
        )

    # 2. Signed by the trusted key, but consumer demands another principal -> refuse.
    tag2 = "packages/alpha/v0.3.0"
    fake.create_tag(OWNER, REPO, tag2)
    wheel2 = tmp_path / "demo_alpha-0.3.0-py3-none-any.whl"
    wheel2.write_bytes(b"wheel-bytes-030")
    upload_release_assets(
        root,
        package=pkg,
        version="0.3.0",
        files=[wheel2],
        signing_key=trusted_key,
    )
    wrong_principal_target = RegistryTarget(
        kind="python",
        url=repo.web_url(),
        releases=True,
        verify_scheme="ssh",
        verify_signers=str(signers_file),
        verify_principal="someone-else@acme.test",
    )
    with pytest.raises(_FAILURES, match=r"someone-else@acme\.test|signature|verify"):
        restore_release_assets(
            root,
            kind="python",
            package_name="demo-alpha",
            version="0.3.0",
            dest=tmp_path / "out_wrong_principal",
            target=wrong_principal_target,
        )

    # 3. Signed in the wrong SSHSIG namespace -> verify_manifest_ssh refuses!
    bad_ns_sig = sign_manifest_ssh(
        b'{"test": true}\n', key=trusted_key, namespace="wrong-namespace"
    )
    with pytest.raises(_FAILURES, match=r"livery-release|verify|signature"):
        verify_manifest_ssh(
            b'{"test": true}\n',
            bad_ns_sig,
            allowed_signers=signers_file,
            principal="release@acme.test",
        )

    # Confirm untrusted key validates under its own allowed_signers (sanity check)
    # and that the signature asset was indeed attached as SSH_SIG_ASSET.
    assert any(a.name == SSH_SIG_ASSET for a in repo.release.assets(tag))
    untrusted_signers = _write_allowed_signers(
        tmp_path / "untrusted_signers", [("untrusted@acme.test", untrusted_pub)]
    )
    assert (
        verify_manifest_ssh(
            repo.release.download_asset(tag, RELEASE_MANIFEST_ASSET),
            repo.release.download_asset(tag, SSH_SIG_ASSET),
            allowed_signers=untrusted_signers,
        )
        == "untrusted@acme.test"
    )


def test_policy_with_missing_signature_or_missing_allowed_signers_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing SSH signature or missing allowed_signers refuses; git fallback works."""
    trusted_key, trusted_pub = _generate_ssh_keypair(tmp_path, "fallback")

    root = _git_repo(
        tmp_path,
        extra_workshop="""
[[registries.python]]
store = "releases"
verify-scheme = "ssh"
verify-signers = "missing_allowed_signers"
""",
    )
    fake, repo = _wire_fake(monkeypatch)
    pkg = _alpha(root)
    tag = "packages/alpha/v0.2.0"
    fake.create_tag(OWNER, REPO, tag)

    wheel = tmp_path / "demo_alpha-0.2.0-py3-none-any.whl"
    wheel.write_bytes(b"unsigned-wheel")
    # Upload unsigned release ([release] sign defaults to "none").
    upload_release_assets(root, package=pkg, version="0.2.0", files=[wheel])

    # 1. Policy names a missing allowed_signers file -> refuses naming the path.
    with pytest.raises(_FAILURES, match="missing_allowed_signers"):
        restore_release_assets(
            root,
            kind="python",
            package_name="demo-alpha",
            version="0.2.0",
            dest=tmp_path / "out_missing_signers",
        )

    # 2. Policy has an existing allowed_signers file, but release has no .ssh.sig.
    signers = _write_allowed_signers(
        root / "missing_allowed_signers", [("release@acme.test", trusted_pub)]
    )
    with pytest.raises(_FAILURES, match="requires ssh signature"):
        restore_release_assets(
            root,
            kind="python",
            package_name="demo-alpha",
            version="0.2.0",
            dest=tmp_path / "out_missing_sig",
        )

    # 3. Policy omits verify-signers and git gpg.ssh.allowedSignersFile is unset.
    target_no_signers = RegistryTarget(
        kind="python",
        url=repo.web_url(),
        releases=True,
        verify_scheme="ssh",
    )
    tag2 = "packages/alpha/v0.3.0"
    fake.create_tag(OWNER, REPO, tag2)
    wheel2 = tmp_path / "demo_alpha-0.3.0-py3-none-any.whl"
    wheel2.write_bytes(b"signed-wheel-030")
    upload_release_assets(
        root,
        package=pkg,
        version="0.3.0",
        files=[wheel2],
        sign="ssh",
        signing_key=trusted_key,
    )
    # Isolate git config from host user global config for deterministic absence.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty.gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    with pytest.raises(_FAILURES, match=r"gpg\.ssh\.allowedSignersFile|verify-signers"):
        restore_release_assets(
            root,
            kind="python",
            package_name="demo-alpha",
            version="0.3.0",
            dest=tmp_path / "out_no_git_fallback",
            target=target_no_signers,
        )

    # 4. Setting local git gpg.ssh.allowedSignersFile lets fallback succeed!
    subprocess.run(
        ["git", "config", "gpg.ssh.allowedSignersFile", str(signers)],
        cwd=root,
        check=True,
        capture_output=True,
    )
    restored = restore_release_assets(
        root,
        kind="python",
        package_name="demo-alpha",
        version="0.3.0",
        dest=tmp_path / "out_git_fallback",
        target=target_no_signers,
    )
    assert [p.name for p in restored] == [wheel2.name]
    assert restored[0].read_bytes() == b"signed-wheel-030"


def test_tampered_manifest_fails_signature_before_digest_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tampered manifest fails SSH signature check BEFORE parsing or digest checks."""
    from livery.workshop import _release_store

    trusted_key, trusted_pub = _generate_ssh_keypair(tmp_path, "tamper")
    root = _git_repo(
        tmp_path,
        extra_workshop="""
[release]
sign = "ssh"

[[registries.python]]
store = "releases"
verify-scheme = "ssh"
verify-signers = "allowed_signers"
""",
    )
    _write_allowed_signers(
        root / "allowed_signers", [("release@acme.test", trusted_pub)]
    )
    fake, repo = _wire_fake(monkeypatch)
    pkg = _alpha(root)
    tag = "packages/alpha/v0.2.0"
    fake.create_tag(OWNER, REPO, tag)

    wheel = tmp_path / "demo_alpha-0.2.0-py3-none-any.whl"
    wheel.write_bytes(b"legitimate-wheel")
    upload_release_assets(
        root,
        package=pkg,
        version="0.2.0",
        files=[wheel],
        signing_key=trusted_key,
    )

    # Simulate a compromised forge serving tampered manifest bytes beside .ssh.sig.
    raw_manifest = repo.release.download_asset(tag, RELEASE_MANIFEST_ASSET)
    doc = json.loads(raw_manifest.decode("utf-8"))
    doc["assets"][wheel.name] = str(digest_of(b"evil-wheel"))
    tampered = (json.dumps(doc, sort_keys=True, indent=2) + "\n").encode("utf-8")
    real_download = repo.release.download_asset

    def _tampered_download(release_tag: str, name: str) -> bytes:
        if release_tag == tag and name == RELEASE_MANIFEST_ASSET:
            return tampered
        return real_download(release_tag, name)

    monkeypatch.setattr(repo.release, "download_asset", _tampered_download)

    # Assert neither parse_release_manifest nor verify_asset_digest is reached!
    def _must_not_parse(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("parse_release_manifest ran before signature verification")

    def _must_not_verify_digest(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("verify_asset_digest ran before signature verification")

    monkeypatch.setattr(_release_store, "parse_release_manifest", _must_not_parse)
    monkeypatch.setattr(_release_store, "verify_asset_digest", _must_not_verify_digest)

    with pytest.raises(_FAILURES, match=r"signature|verify"):
        restore_release_assets(
            root,
            kind="python",
            package_name="demo-alpha",
            version="0.2.0",
            dest=tmp_path / "out_tampered",
        )


def test_no_policy_verifies_integrity_only_and_says_so(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Restore without verification policy verifies digests and notes integrity-only."""
    root = _git_repo(
        tmp_path,
        extra_workshop="""
[[registries.python]]
store = "releases"
""",
    )
    fake, _repo = _wire_fake(monkeypatch)
    pkg = _alpha(root)
    tag = "packages/alpha/v0.2.0"
    fake.create_tag(OWNER, REPO, tag)

    wheel = tmp_path / "demo_alpha-0.2.0-py3-none-any.whl"
    wheel.write_bytes(b"integrity-only-bytes")
    upload_release_assets(root, package=pkg, version="0.2.0", files=[wheel])
    capsys.readouterr()

    restored = restore_release_assets(
        root,
        kind="python",
        package_name="demo-alpha",
        version="0.2.0",
        dest=tmp_path / "out_integrity",
    )
    assert [p.name for p in restored] == [wheel.name]
    assert restored[0].read_bytes() == b"integrity-only-bytes"
    out = capsys.readouterr().out
    assert "integrity only" in out


def test_ssh_signing_roundtrip_verifies_via_ssh_keygen_and_redacts_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """SSH signing roundtrip: upload order, rerun, mismatch refusal, redaction."""
    from livery.footman import Secret
    from livery.workshop._release_store import (
        RELEASE_SIGNING_KEY_ENV,
        SSH_SIG_ASSET,
        sign_manifest_ssh,
    )

    trusted_key, trusted_pub = _generate_ssh_keypair(tmp_path, "roundtrip")
    other_key, _other_pub = _generate_ssh_keypair(tmp_path, "other")
    key_pem = trusted_key.read_text(encoding="utf-8")

    root = _git_repo(
        tmp_path,
        extra_workshop="""
[release]
sign = "ssh"

[[registries.python]]
store = "releases"
verify-scheme = "ssh"
verify-signers = "allowed_signers"
verify-principal = "release@acme.test"
""",
    )
    _write_allowed_signers(
        root / "allowed_signers", [("release@acme.test", trusted_pub)]
    )
    fake, repo = _wire_fake(monkeypatch)
    pkg = _alpha(root)
    tag = "packages/alpha/v0.2.0"
    fake.create_tag(OWNER, REPO, tag)

    wheel = tmp_path / "demo_alpha-0.2.0-py3-none-any.whl"
    wheel.write_bytes(b"signed-roundtrip-wheel")

    # Track exact upload order: artifact -> .ssh.sig -> manifest VERY LAST!
    upload_order: list[str] = []
    real_upload = repo.release.upload_asset

    def _recording_upload(
        release_tag: str,
        name: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> Asset:
        upload_order.append(name)
        return real_upload(release_tag, name, data, content_type=content_type)

    monkeypatch.setattr(repo.release, "upload_asset", _recording_upload)

    # Supply inline PEM private key via RELEASE_SIGNING_KEY env var.
    monkeypatch.setenv(RELEASE_SIGNING_KEY_ENV, key_pem)
    assert upload_release_assets(root, package=pkg, version="0.2.0", files=[wheel])
    assert upload_order == [wheel.name, SSH_SIG_ASSET, RELEASE_MANIFEST_ASSET]

    # Idempotent re-run with identical key walks past artifact, signature, and manifest.
    upload_order.clear()
    assert not upload_release_assets(root, package=pkg, version="0.2.0", files=[wheel])
    assert upload_order == []

    # Re-run with a DIFFERENT signing key refuses loudly (write-once immutable).
    monkeypatch.setenv(RELEASE_SIGNING_KEY_ENV, other_key.read_text(encoding="utf-8"))
    with pytest.raises(_FAILURES, match=r"different bytes|immutable"):
        upload_release_assets(root, package=pkg, version="0.2.0", files=[wheel])

    # Consumer restore verifies the signature via ssh-keygen and returns verified bytes.
    capsys.readouterr()
    restored = restore_release_assets(
        root,
        kind="python",
        package_name="demo-alpha",
        version="0.2.0",
        dest=tmp_path / "out_verified",
    )
    assert [p.name for p in restored] == [wheel.name]
    assert restored[0].read_bytes() == b"signed-roundtrip-wheel"
    captured = capsys.readouterr()
    assert "verified" in captured.out
    assert "release@acme.test" in captured.out
    assert "BEGIN OPENSSH PRIVATE KEY" not in captured.out
    assert "BEGIN OPENSSH PRIVATE KEY" not in captured.err

    # Secret redaction: invalid key NEVER leaks into error messages or repr.
    bogus_secret = Secret("super-secret-private-key-material-do-not-print")
    assert "super-secret" not in repr(bogus_secret)
    with pytest.raises(_FAILURES) as exc_info:
        sign_manifest_ssh(b"{}\n", key=bogus_secret)
    assert "super-secret" not in str(exc_info.value)

    bad_pem = Secret(
        "-----BEGIN OPENSSH PRIVATE KEY-----\n"
        "INVALID-SECRET-BODY\n"
        "-----END OPENSSH PRIVATE KEY-----\n"
    )
    with pytest.raises(_FAILURES) as exc_pem:
        sign_manifest_ssh(b"{}\n", key=bad_pem)
    assert "INVALID-SECRET-BODY" not in str(exc_pem.value)


def test_phase2_contract_keys_and_ci_security_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Registry verify-* keys validate strictly; CI and security wire signing key."""
    from livery.workshop import resolve_registries
    from livery.workshop._ci_generate import generate as render_workflows
    from livery.workshop._release_store import RELEASE_SIGNING_KEY_ENV
    from livery.workshop._security import (
        declared_privileged_secrets,
        secret_environment_map,
        secret_tiers,
    )

    # 1. RegistryTarget table roundtrip preserves verification policy fields.
    policy_target = RegistryTarget(
        kind="python",
        url="https://github.com/acme/demo",
        releases=True,
        verify_scheme="ssh",
        verify_signers="keys/allowed_signers",
        verify_principal="release@acme.test",
    )
    assert RegistryTarget.from_table(policy_target.to_table()) == policy_target

    # 2. Invalid verify-* combinations refuse loudly.
    for label, snippet, expected_msg in (
        (
            "verify-on-http",
            """
[[registries.python]]
url = "https://pypi.org/simple/"
verify-scheme = "ssh"
""",
            'store = "releases"',
        ),
        (
            "signers-without-scheme",
            """
[[registries.python]]
store = "releases"
verify-signers = "allowed_signers"
""",
            "verify-scheme",
        ),
        (
            "principal-without-scheme",
            """
[[registries.python]]
store = "releases"
verify-principal = "release@acme.test"
""",
            "verify-scheme",
        ),
        (
            "unknown-scheme",
            """
[[registries.python]]
store = "releases"
verify-scheme = "pgp"
""",
            "verify-scheme",
        ),
    ):
        ws = _git_repo(tmp_path / label, extra_workshop=snippet)
        _wire_fake(monkeypatch)
        with pytest.raises(_FAILURES, match=expected_msg):
            resolve_registries(ws, "python")

    # 3. Security helpers and Tier 1 classification include RELEASE_SIGNING_KEY.
    ws_sec = _git_repo(tmp_path / "sec-check")
    assert RELEASE_SIGNING_KEY_ENV in declared_privileged_secrets(ws_sec)
    assert secret_environment_map(ws_sec)[RELEASE_SIGNING_KEY_ENV] == "publish"

    # 4. CI emission: RELEASE_SIGNING_KEY appears in release.yml publish job ONLY when
    #    [release] sign includes "ssh", never in build/ci.yml or when sign = "none".
    ws_none = _git_repo(tmp_path / "ws_none")
    rendered_none = render_workflows(ws_none)
    assert RELEASE_SIGNING_KEY_ENV not in rendered_none.get(
        ".github/workflows/release.yml", ""
    )
    assert RELEASE_SIGNING_KEY_ENV not in rendered_none.get(
        ".github/workflows/ci.yml", ""
    )

    ws_ssh = _git_repo(
        tmp_path / "ws_ssh",
        extra_workshop="""
[release]
sign = "ssh"
""",
    )
    rendered_ssh = render_workflows(ws_ssh)
    rel_yml = rendered_ssh[".github/workflows/release.yml"]
    ci_yml = rendered_ssh[".github/workflows/ci.yml"]
    assert (
        f"{RELEASE_SIGNING_KEY_ENV}: ${{{{ secrets.{RELEASE_SIGNING_KEY_ENV} }}}}"
        in rel_yml
    )
    assert RELEASE_SIGNING_KEY_ENV not in ci_yml
    # Ensure RELEASE_SIGNING_KEY is in the publish job, NOT the build job.
    build_section, _, publish_section = rel_yml.partition("\n  publish:\n")
    assert RELEASE_SIGNING_KEY_ENV not in build_section
    assert RELEASE_SIGNING_KEY_ENV in publish_section

    tiers = secret_tiers(ws_ssh)
    tier1_secrets = [entry.secret for entry in tiers if entry.tier == 1]
    assert any(RELEASE_SIGNING_KEY_ENV in label for label in tier1_secrets)


# ---------------------------------------------------------------------------
# Phase 3: Keyless Sigstore OIDC signing and offline verification
# ---------------------------------------------------------------------------

_GITHUB_ISSUER = "https://token.actions.githubusercontent.com"
_RELEASE_WORKFLOW = f"{OWNER}/{REPO}/.github/workflows/release.yml"
_PINNED_ROOT_ID = "sigstore-production-root-v1"


def _install_offline_sigstore_stub(
    monkeypatch: pytest.MonkeyPatch,
    *,
    pinned_root: str = _PINNED_ROOT_ID,
    ambient_token: str = "",
) -> dict[str, list[object]]:
    """Install a self-contained offline ``sigstore`` v3 module stub in ``sys.modules``.

    Models the exact ``sigstore.models.Bundle``, ``sigstore.oidc``,
    ``sigstore.sign.SigningContext``, and ``sigstore.verify`` (``Verifier``,
    ``policy``) surface used by `_release_store.py`, enforcing pinned trust root,
    artifact SHA-256 digest binding, OIDC issuer, SAN identity, repository, and
    tag ref strictly offline (refusing ``offline=False``).
    """
    import hashlib
    import sys
    import types

    calls: dict[str, list[object]] = {"offline": [], "verified": []}

    class VerificationError(Exception):
        pass

    class IdentityToken:
        def __init__(self, raw: str) -> None:
            if not raw:
                raise ValueError("empty OIDC token")
            self.raw = raw
            self.claims: dict[str, str] = json.loads(raw)

    def detect_credential() -> str | None:
        return ambient_token or None

    class Bundle:
        def __init__(self, payload: dict[str, object]) -> None:
            self.payload = payload

        @classmethod
        def from_json(cls, text: str) -> Bundle:
            data = json.loads(text)
            if not isinstance(data, dict) or data.get("mediaType") != (
                "application/vnd.dev.sigstore.bundle.v0.3+json"
            ):
                raise ValueError("invalid Sigstore bundle JSON")
            return cls(data)

        def to_json(self) -> str:
            return json.dumps(self.payload, sort_keys=True, indent=2) + "\n"

    class _Signer:
        def __init__(self, token: IdentityToken) -> None:
            self._token = token

        def sign_artifact(self, data: bytes) -> Bundle:
            digest = hashlib.sha256(data).hexdigest()
            claims = self._token.claims
            payload: dict[str, object] = {
                "mediaType": "application/vnd.dev.sigstore.bundle.v0.3+json",
                "verificationMaterial": {
                    "root": claims.get("root", pinned_root),
                    "certificate": {
                        "issuer": claims["issuer"],
                        "san": claims["san"],
                        "repository": claims.get("repository", ""),
                        "ref": claims.get("ref", ""),
                    },
                },
                "messageSignature": {
                    "messageDigest": {
                        "algorithm": "SHA2_256",
                        "digest": digest,
                    },
                },
            }
            return Bundle(payload)

    class _SignerContext:
        def __init__(self, token: IdentityToken) -> None:
            self._signer = _Signer(token)

        def __enter__(self) -> _Signer:
            return self._signer

        def __exit__(self, *_exc: object) -> None:
            return None

    class SigningContext:
        @classmethod
        def production(cls) -> SigningContext:
            return cls()

        def signer(
            self, identity_token: IdentityToken, *, cache: bool = True
        ) -> _SignerContext:
            del cache
            return _SignerContext(identity_token)

    class _Policy:
        def verify(self, cert: dict[str, str]) -> None:
            raise NotImplementedError

    class OIDCIssuer(_Policy):
        def __init__(self, issuer: str) -> None:
            self.issuer = issuer

        def verify(self, cert: dict[str, str]) -> None:
            if cert.get("issuer") != self.issuer:
                raise VerificationError(
                    f"OIDC issuer mismatch: expected {self.issuer!r},"
                    f" got {cert.get('issuer')!r}"
                )

    class Identity(_Policy):
        def __init__(self, *, identity: str, issuer: str) -> None:
            self.identity = identity
            self.issuer = issuer

        def verify(self, cert: dict[str, str]) -> None:
            if cert.get("issuer") != self.issuer:
                raise VerificationError(
                    f"issuer mismatch: expected {self.issuer!r},"
                    f" got {cert.get('issuer')!r}"
                )
            if cert.get("san") != self.identity:
                raise VerificationError(
                    f"workflow identity mismatch: expected {self.identity!r},"
                    f" got {cert.get('san')!r}"
                )

    class GitHubWorkflowRepository(_Policy):
        def __init__(self, repository: str) -> None:
            self.repository = repository

        def verify(self, cert: dict[str, str]) -> None:
            if cert.get("repository") != self.repository:
                raise VerificationError(
                    f"repository mismatch: expected {self.repository!r},"
                    f" got {cert.get('repository')!r}"
                )

    class GitHubWorkflowRef(_Policy):
        def __init__(self, ref: str) -> None:
            self.ref = ref

        def verify(self, cert: dict[str, str]) -> None:
            if cert.get("ref") != self.ref:
                raise VerificationError(
                    f"ref mismatch: expected {self.ref!r}, got {cert.get('ref')!r}"
                )

    class AllOf(_Policy):
        def __init__(self, children: Sequence[_Policy]) -> None:
            self.children = list(children)

        def verify(self, cert: dict[str, str]) -> None:
            for child in self.children:
                child.verify(cert)

    class Verifier:
        def __init__(self, *, root_id: str, offline: bool) -> None:
            self._root_id = root_id
            self._offline = offline

        @classmethod
        def production(cls, *, offline: bool = False) -> Verifier:
            calls["offline"].append(offline)
            if not offline:
                raise AssertionError("Sigstore verification must run offline")
            return cls(root_id=pinned_root, offline=offline)

        def verify_artifact(
            self,
            input_: bytes,
            bundle: Bundle,
            policy: _Policy,
        ) -> None:
            vm = bundle.payload["verificationMaterial"]
            assert isinstance(vm, dict)
            if vm.get("root") != self._root_id:
                raise VerificationError(
                    f"untrusted Sigstore root {vm.get('root')!r};"
                    f" expected pinned root {self._root_id!r}"
                )
            sig = bundle.payload["messageSignature"]
            assert isinstance(sig, dict)
            md = sig["messageDigest"]
            assert isinstance(md, dict)
            actual = hashlib.sha256(input_).hexdigest()
            if md.get("digest") != actual:
                raise VerificationError(
                    "artifact digest does not match Sigstore bundle"
                )
            cert = vm["certificate"]
            assert isinstance(cert, dict)
            policy.verify(cert)
            calls["verified"].append(cert["san"])

    root_mod = types.ModuleType("sigstore")
    models_mod = types.ModuleType("sigstore.models")
    oidc_mod = types.ModuleType("sigstore.oidc")
    sign_mod = types.ModuleType("sigstore.sign")
    verify_mod = types.ModuleType("sigstore.verify")
    policy_mod = types.ModuleType("sigstore.verify.policy")
    errors_mod = types.ModuleType("sigstore.errors")

    models_mod.Bundle = Bundle  # type: ignore[attr-defined]
    oidc_mod.IdentityToken = IdentityToken  # type: ignore[attr-defined]
    oidc_mod.detect_credential = detect_credential  # type: ignore[attr-defined]
    sign_mod.SigningContext = SigningContext  # type: ignore[attr-defined]
    policy_mod.AllOf = AllOf  # type: ignore[attr-defined]
    policy_mod.OIDCIssuer = OIDCIssuer  # type: ignore[attr-defined]
    policy_mod.Identity = Identity  # type: ignore[attr-defined]
    policy_mod.GitHubWorkflowRepository = GitHubWorkflowRepository  # type: ignore[attr-defined]
    policy_mod.GitHubWorkflowRef = GitHubWorkflowRef  # type: ignore[attr-defined]
    verify_mod.Verifier = Verifier  # type: ignore[attr-defined]
    verify_mod.policy = policy_mod  # type: ignore[attr-defined]
    errors_mod.VerificationError = VerificationError  # type: ignore[attr-defined]

    for mod_name, mod in (
        ("sigstore", root_mod),
        ("sigstore.models", models_mod),
        ("sigstore.oidc", oidc_mod),
        ("sigstore.sign", sign_mod),
        ("sigstore.verify", verify_mod),
        ("sigstore.verify.policy", policy_mod),
        ("sigstore.errors", errors_mod),
    ):
        monkeypatch.setitem(sys.modules, mod_name, mod)
    return calls


def _oidc_token_json(
    *,
    issuer: str = _GITHUB_ISSUER,
    workflow: str = _RELEASE_WORKFLOW,
    repository: str = f"{OWNER}/{REPO}",
    tag: str = "packages/alpha/v0.2.0",
    root_id: str = _PINNED_ROOT_ID,
) -> str:
    return json.dumps(
        {
            "issuer": issuer,
            "san": f"https://github.com/{workflow}@refs/tags/{tag}",
            "repository": repository,
            "ref": f"refs/tags/{tag}",
            "root": root_id,
        }
    )


def test_sigstore_bundle_from_wrong_workflow_or_issuer_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wrong workflow, wrong OIDC issuer, wrong root, or tampered manifest refuses."""
    from livery.workshop import _release_store
    from livery.workshop._release_store import (
        SIGSTORE_BUNDLE_ASSET,
        sign_manifest_sigstore,
        verify_manifest_sigstore,
    )

    _install_offline_sigstore_stub(monkeypatch)
    tag = "packages/alpha/v0.2.0"
    manifest_bytes = b'{"schema": 1}\n'

    # Bundle signed by the legitimate release workflow.
    valid_bundle = sign_manifest_sigstore(
        manifest_bytes,
        identity_token=_oidc_token_json(tag=tag),
    )

    # 1. Wrong expected workflow refuses.
    with pytest.raises(_FAILURES, match=r"workflow|identity|mismatch"):
        verify_manifest_sigstore(
            manifest_bytes,
            valid_bundle,
            issuer=_GITHUB_ISSUER,
            workflow=f"{OWNER}/{REPO}/.github/workflows/other.yml",
            repository=f"{OWNER}/{REPO}",
            ref=tag,
        )

    # 2. Wrong expected OIDC issuer refuses.
    with pytest.raises(_FAILURES, match=r"issuer|mismatch"):
        verify_manifest_sigstore(
            manifest_bytes,
            valid_bundle,
            issuer="https://gitlab.com",
            workflow=_RELEASE_WORKFLOW,
            repository=f"{OWNER}/{REPO}",
            ref=tag,
        )

    # 3. Bundle signed under an untrusted root refuses.
    rogue_bundle = sign_manifest_sigstore(
        manifest_bytes,
        identity_token=_oidc_token_json(tag=tag, root_id="rogue-root"),
    )
    with pytest.raises(_FAILURES, match=r"root|untrusted|sigstore"):
        verify_manifest_sigstore(
            manifest_bytes,
            rogue_bundle,
            issuer=_GITHUB_ISSUER,
            workflow=_RELEASE_WORKFLOW,
            repository=f"{OWNER}/{REPO}",
            ref=tag,
        )

    # 4. Tampered manifest fails Sigstore check BEFORE parse_release_manifest runs.
    root = _git_repo(
        tmp_path,
        extra_workshop=f"""
[release]
sign = "sigstore"

[[registries.python]]
store = "releases"
verify-scheme = "sigstore"
verify-issuer = "{_GITHUB_ISSUER}"
verify-workflow = "{_RELEASE_WORKFLOW}"
""",
    )
    fake, repo = _wire_fake(monkeypatch)
    pkg = _alpha(root)
    fake.create_tag(OWNER, REPO, tag)
    wheel = tmp_path / "demo_alpha-0.2.0-py3-none-any.whl"
    wheel.write_bytes(b"real-wheel")
    monkeypatch.setenv("SIGSTORE_ID_TOKEN", _oidc_token_json(tag=tag))
    upload_release_assets(root, package=pkg, version="0.2.0", files=[wheel])
    assert any(a.name == SIGSTORE_BUNDLE_ASSET for a in repo.release.assets(tag))

    real_download = repo.release.download_asset

    def _tampered_manifest(release_tag: str, name: str) -> bytes:
        if release_tag == tag and name == RELEASE_MANIFEST_ASSET:
            return b'{"tampered": true}\n'
        return real_download(release_tag, name)

    def _must_not_parse(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("parse_release_manifest ran before Sigstore verification")

    monkeypatch.setattr(repo.release, "download_asset", _tampered_manifest)
    monkeypatch.setattr(_release_store, "parse_release_manifest", _must_not_parse)
    with pytest.raises(_FAILURES, match=r"digest|sigstore|verification"):
        restore_release_assets(
            root,
            kind="python",
            package_name="demo-alpha",
            version="0.2.0",
            dest=tmp_path / "out_tampered",
        )


def test_ssh_signature_does_not_satisfy_sigstore_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An SSH-only signed release refuses under verify-scheme = 'sigstore'."""
    from livery.workshop._release_store import SSH_SIG_ASSET

    _install_offline_sigstore_stub(monkeypatch)
    trusted_key, _trusted_pub = _generate_ssh_keypair(tmp_path, "downgrade")
    root = _git_repo(
        tmp_path,
        extra_workshop=f"""
[release]
sign = "ssh"

[[registries.python]]
store = "releases"
verify-scheme = "sigstore"
verify-issuer = "{_GITHUB_ISSUER}"
verify-workflow = "{_RELEASE_WORKFLOW}"
""",
    )
    fake, repo = _wire_fake(monkeypatch)
    pkg = _alpha(root)
    tag = "packages/alpha/v0.2.0"
    fake.create_tag(OWNER, REPO, tag)

    wheel = tmp_path / "demo_alpha-0.2.0-py3-none-any.whl"
    wheel.write_bytes(b"ssh-only-wheel")
    upload_release_assets(
        root,
        package=pkg,
        version="0.2.0",
        files=[wheel],
        signing_key=trusted_key,
    )
    assert any(a.name == SSH_SIG_ASSET for a in repo.release.assets(tag))

    with pytest.raises(_FAILURES, match=r"sigstore.*ssh|downgrade"):
        restore_release_assets(
            root,
            kind="python",
            package_name="demo-alpha",
            version="0.2.0",
            dest=tmp_path / "out_downgrade",
        )


def test_missing_sigstore_extra_refuses_naming_extra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing sigstore extra refuses naming livery-workshop[sigstore]."""
    import importlib

    from livery.workshop import resolve_registries
    from livery.workshop._release_store import (
        sign_manifest_sigstore,
        verify_manifest_sigstore,
    )

    real_import = importlib.import_module

    def _block_sigstore(name: str, package: str | None = None) -> object:
        if name == "sigstore" or name.startswith("sigstore."):
            raise ImportError(f"No module named {name!r}")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _block_sigstore)

    with pytest.raises(_FAILURES, match=r"livery-workshop\[sigstore\]"):
        sign_manifest_sigstore(b'{"schema": 1}\n', identity_token="tok")

    with pytest.raises(_FAILURES, match=r"livery-workshop\[sigstore\]"):
        verify_manifest_sigstore(
            b'{"schema": 1}\n',
            b"{}",
            issuer=_GITHUB_ISSUER,
            workflow=_RELEASE_WORKFLOW,
        )

    # Schema validation: verify-issuer / verify-workflow rules.
    target = RegistryTarget(
        kind="python",
        url="https://github.com/acme/demo",
        releases=True,
        verify_scheme="sigstore",
        verify_issuer=_GITHUB_ISSUER,
        verify_workflow=_RELEASE_WORKFLOW,
    )
    assert RegistryTarget.from_table(target.to_table()) == target

    for label, snippet, expected in (
        (
            "sigstore-missing-issuer",
            f"""
[[registries.python]]
store = "releases"
verify-scheme = "sigstore"
verify-workflow = "{_RELEASE_WORKFLOW}"
""",
            "verify-issuer",
        ),
        (
            "sigstore-missing-workflow",
            f"""
[[registries.python]]
store = "releases"
verify-scheme = "sigstore"
verify-issuer = "{_GITHUB_ISSUER}"
""",
            "verify-workflow",
        ),
        (
            "issuer-under-ssh",
            f"""
[[registries.python]]
store = "releases"
verify-scheme = "ssh"
verify-issuer = "{_GITHUB_ISSUER}"
""",
            "verify-scheme = 'sigstore'",
        ),
    ):
        ws = _git_repo(tmp_path / label, extra_workshop=snippet)
        _wire_fake(monkeypatch)
        with pytest.raises(_FAILURES, match=expected):
            resolve_registries(ws, "python")


def test_sigstore_bundle_verifies_offline_against_pinned_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Keyless Sigstore upload + offline verification against pinned trust root."""
    from livery.workshop._release_store import (
        SIGSTORE_BUNDLE_ASSET,
        SSH_SIG_ASSET,
    )

    calls = _install_offline_sigstore_stub(monkeypatch)
    trusted_key, _trusted_pub = _generate_ssh_keypair(tmp_path, "both")
    tag = "packages/alpha/v0.2.0"

    root = _git_repo(
        tmp_path,
        extra_workshop=f"""
[release]
sign = "both"

[[registries.python]]
store = "releases"
verify-scheme = "sigstore"
verify-issuer = "{_GITHUB_ISSUER}"
verify-workflow = "{_RELEASE_WORKFLOW}"
""",
    )
    fake, repo = _wire_fake(monkeypatch)
    pkg = _alpha(root)
    fake.create_tag(OWNER, REPO, tag)

    wheel = tmp_path / "demo_alpha-0.2.0-py3-none-any.whl"
    wheel.write_bytes(b"sigstore-verified-wheel")

    upload_order: list[str] = []
    real_upload = repo.release.upload_asset

    def _recording_upload(
        release_tag: str,
        name: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> Asset:
        upload_order.append(name)
        return real_upload(release_tag, name, data, content_type=content_type)

    monkeypatch.setattr(repo.release, "upload_asset", _recording_upload)
    monkeypatch.setenv("SIGSTORE_ID_TOKEN", _oidc_token_json(tag=tag))

    # Both SSH and Sigstore sidecars upload after artifacts and BEFORE manifest.
    assert upload_release_assets(
        root,
        package=pkg,
        version="0.2.0",
        files=[wheel],
        signing_key=trusted_key,
    )
    assert upload_order == [
        wheel.name,
        SSH_SIG_ASSET,
        SIGSTORE_BUNDLE_ASSET,
        RELEASE_MANIFEST_ASSET,
    ]

    # Consumer verifies offline against the pinned root.
    capsys.readouterr()
    restored = restore_release_assets(
        root,
        kind="python",
        package_name="demo-alpha",
        version="0.2.0",
        dest=tmp_path / "out_sigstore",
    )
    assert [p.name for p in restored] == [wheel.name]
    assert restored[0].read_bytes() == b"sigstore-verified-wheel"
    assert calls["offline"] == [True]
    assert calls["verified"] == [
        f"https://github.com/{_RELEASE_WORKFLOW}@refs/tags/{tag}"
    ]
    out = capsys.readouterr().out
    assert "sigstore:" in out


def test_ci_emit_adds_id_token_write_only_when_sigstore_sign_enabled(
    tmp_path: Path,
) -> None:
    """CI emits id-token: write / id_tokens & [sigstore] only when sigstore is on."""
    from livery.workshop._ci_generate import generate as render_workflows

    # 1. Releases-only GitHub workspace: sign = none -> no id-token, no [sigstore].
    ws_none = _git_repo(
        tmp_path / "gh_none",
        extra_workshop="""
[[registries.python]]
store = "releases"
""",
    )
    rel_none = render_workflows(ws_none)[".github/workflows/release.yml"]
    assert "id-token: write" not in rel_none
    assert "[sigstore]" not in rel_none

    # 2. Releases-only GitHub workspace: sign = ssh -> signing key, no id-token.
    ws_ssh = _git_repo(
        tmp_path / "gh_ssh",
        extra_workshop="""
[release]
sign = "ssh"

[[registries.python]]
store = "releases"
""",
    )
    rel_ssh = render_workflows(ws_ssh)[".github/workflows/release.yml"]
    assert "id-token: write" not in rel_ssh
    assert "[sigstore]" not in rel_ssh
    assert "RELEASE_SIGNING_KEY: ${{ secrets.RELEASE_SIGNING_KEY }}" in rel_ssh

    # 3. Releases-only GitHub workspace: sign = sigstore -> id-token & [sigstore].
    ws_sigstore = _git_repo(
        tmp_path / "gh_sigstore",
        extra_workshop="""
[release]
sign = "sigstore"

[[registries.python]]
store = "releases"
""",
    )
    rel_sigstore = render_workflows(ws_sigstore)[".github/workflows/release.yml"]
    assert "id-token: write" in rel_sigstore
    assert "[sigstore]" in rel_sigstore
    assert "RELEASE_SIGNING_KEY" not in rel_sigstore

    # 4. GitLab CI workspace: emits SIGSTORE_ID_TOKEN only when sigstore is enabled.
    ws_gl_none = _git_repo(
        tmp_path / "gl_none",
        extra_workshop="""
[[registries.python]]
store = "releases"
""",
    )
    ws_gl_none_toml = (
        (ws_gl_none / "workshop.toml")
        .read_text("utf-8")
        .replace('kind = "github"', 'kind = "gitlab"')
    )
    (ws_gl_none / "workshop.toml").write_text(ws_gl_none_toml, encoding="utf-8")
    gl_none = render_workflows(ws_gl_none)[".gitlab-ci.yml"]
    assert "SIGSTORE_ID_TOKEN" not in gl_none
    assert "[sigstore]" not in gl_none

    ws_gl_sig = _git_repo(
        tmp_path / "gl_sig",
        extra_workshop="""
[release]
sign = "sigstore"

[[registries.python]]
store = "releases"
""",
    )
    ws_gl_sig_toml = (
        (ws_gl_sig / "workshop.toml")
        .read_text("utf-8")
        .replace('kind = "github"', 'kind = "gitlab"')
    )
    (ws_gl_sig / "workshop.toml").write_text(ws_gl_sig_toml, encoding="utf-8")
    gl_sig = render_workflows(ws_gl_sig)[".gitlab-ci.yml"]
    assert "SIGSTORE_ID_TOKEN:" in gl_sig
    assert "aud: sigstore" in gl_sig
    assert "[sigstore]" in gl_sig

    # 5. Gitea Actions workspace: sign = sigstore refuses because Gitea lacks OIDC.
    ws_gitea = _git_repo(
        tmp_path / "gitea_sig",
        extra_workshop="""
[release]
sign = "sigstore"

[[registries.python]]
store = "releases"
""",
    )
    ws_gitea_toml = (
        (ws_gitea / "workshop.toml")
        .read_text("utf-8")
        .replace('kind = "github"', 'kind = "gitea"')
    )
    (ws_gitea / "workshop.toml").write_text(ws_gitea_toml, encoding="utf-8")
    with pytest.raises(_FAILURES, match=r"oidc|OIDC|gitea"):
        render_workflows(ws_gitea)
