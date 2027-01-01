"""The conan releases route: a member's caches ride its own release.

Refusals first: a wave with no saved cache, a restore with nothing to
restore, and a digest that does not match the bytes. Then the round
trip through the fake forge.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from extensions_conan_host import _bind_conan_sdk_host as _bind_conan_sdk_host
from livery.extensions.conan import _package as _conan
from livery.footman import Failed
from livery.forge import RegistryKind, Repository, Unsupported
from livery.forge.testing import FakeForge
from livery.workshop._packages import Package
from livery.workshop._registries import RegistryTarget, resolve_registry

_FAILURES = (SystemExit, Failed)

OWNER = "acme"
REPO = "acme-workspace"


def _workspace(tmp_path: Path) -> Path:
    """A workspace with one conan member, acme-geometry under packages/."""
    root = tmp_path / "ws"
    (root / "packages" / "geometry").mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["cmake", "conan"]\n'
        '[forge]\nkind = "gitea"\nowner = "acme"\n'
    )
    (root / "packages" / "geometry" / "workshop.toml").write_text(
        'name = "acme-geometry"\n'
    )
    (root / "packages" / "geometry" / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [0.3.0]\n\n- the area function\n\n## [0.2.0]\n\n- older\n"
    )
    return root


def _member(root: Path) -> Package:
    return Package(
        directory=root / "packages" / "geometry",
        path="packages/geometry",
        name="acme-geometry",
        depends=(),
        extensions=("cmake", "conan"),
    )


class _NoConanRegistry(FakeForge):
    """A forge that hosts no conan registry, GitHub's shape.

    The route under test exists for exactly this forge: a conan
    registry of its own would win the ladder's rung above.
    """

    def registry_url(self, kind: RegistryKind, owner: str) -> str:
        """Every kind but conan, which this forge does not host."""
        if kind == "conan":
            raise Unsupported("this forge hosts no conan registry")
        return super().registry_url(kind, owner)


def _forge(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeForge, Repository]:
    """A fake forge with this workspace's repository, wired into the lane."""
    fake: FakeForge = _NoConanRegistry()
    fake.create_repo(OWNER, REPO)
    repository = fake.repository(OWNER, REPO)
    # Each name is patched where it is read: the conan extension reads the
    # public name, the registry ladder the private one.
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _root: repository
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _root: repository
    )
    monkeypatch.setattr("livery.workshop._forge_lane.this_forge", lambda _root: fake)
    return fake, repository


def _released(fake: FakeForge, repository: Repository, version: str) -> str:
    """A pushed tag with its release, as the wave leaves them; the tag."""
    tag = f"packages/geometry/v{version}"
    fake.create_tag(OWNER, REPO, tag)
    repository.release.create(tag, name=f"acme-geometry {version}")
    return tag


def _seal(
    repository: Repository, tag: str, version: str, assets: dict[str, bytes]
) -> None:
    """Upload *assets* and seal *tag* with a bound release manifest."""
    from livery.workshop._release_store import (
        RELEASE_MANIFEST_ASSET,
        build_release_manifest,
    )

    for name, data in assets.items():
        repository.release.upload_asset(tag, name, data)
    _manifest, encoded = build_release_manifest(
        repository=f"{OWNER}/{REPO}",
        tag=tag,
        package="acme-geometry",
        version=version,
        commit="a" * 40,
        assets=assets,
    )
    repository.release.upload_asset(
        tag, RELEASE_MANIFEST_ASSET, encoded, content_type="application/json"
    )


def _saved(root: Path, version: str, host: str = "") -> Path:
    """One leg's saved cache in the member's dist/; the file."""
    dist = root / "packages" / "geometry" / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    archive = dist / _conan.cache_name("acme-geometry", version, host)
    archive.write_bytes(f"cache of {version} for {host or 'this host'}".encode())
    return archive


def _another_host() -> str:
    """A host key that is not this machine's."""
    mine = _conan.cache_name("acme-geometry", "0.0.0")
    for host in ("linux-arm64", "windows-x64", "macos-x64"):
        if _conan.cache_name("acme-geometry", "0.0.0", host) != mine:
            return host
    raise AssertionError("every host key matched this machine's")


# The refusals.


def test_the_publish_refuses_when_no_leg_saved_a_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    _forge(monkeypatch)
    with pytest.raises(_FAILURES, match="no saved conan cache"):
        _conan.publish_to_releases(_member(root), root, version="0.3.0")


def test_the_publish_refuses_when_the_forge_refuses_the_release_naming_the_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.forge import ForgeError

    root = _workspace(tmp_path)
    fake, repository = _forge(monkeypatch)
    fake.create_tag(OWNER, REPO, "packages/geometry/v0.3.0")
    _saved(root, "0.3.0")

    def _refused(*_args: object, **_kwargs: object) -> None:
        raise ForgeError("413 the asset is too large", status=413)

    monkeypatch.setattr(repository.release, "upload_asset", _refused)
    with pytest.raises(_FAILURES) as refused:
        _conan.publish_to_releases(_member(root), root, version="0.3.0")
    assert str(refused.value) == (
        "acme-geometry: the forge refused the release packages/geometry/v0.3.0:"
        " 413 the asset is too large. Re-run the publish: the tag is cut, the"
        " release is reused, and each matching asset already attached is walked past."
    )


def test_the_restore_refuses_a_name_no_member_carries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    _forge(monkeypatch)
    with pytest.raises(_FAILURES, match="no release store serves a sealed release"):
        _conan.restore_from_releases(root, "acme-ghost", "0.3.0", cwd=root)


def test_the_restore_refuses_when_the_release_carries_no_cache_for_this_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    fake, repository = _forge(monkeypatch)
    tag = _released(fake, repository, "0.3.0")
    other = _conan.cache_name("acme-geometry", "0.3.0", _another_host())
    _seal(repository, tag, "0.3.0", {other: b"another host's cache"})
    with pytest.raises(_FAILURES, match="carries no asset") as bad:
        _conan.restore_from_releases(root, "acme-geometry", "0.3.0", cwd=root)
    assert other in str(bad.value)


def test_a_digest_that_does_not_match_the_bytes_refuses() -> None:
    with pytest.raises(_FAILURES, match="does not match the release's digest"):
        _conan.verify_digest("c.tgz", b"bytes", "sha256:" + "0" * 64)


def test_a_digest_algorithm_the_restore_cannot_check_refuses() -> None:
    with pytest.raises(_FAILURES, match="verifies sha256"):
        _conan.verify_digest("c.tgz", b"bytes", "md5:abc")


def test_no_digest_is_used_and_said(capsys: pytest.CaptureFixture[str]) -> None:
    _conan.verify_digest("c.tgz", b"bytes", "")
    assert "not verified" in capsys.readouterr().out


def test_a_matching_digest_passes() -> None:
    data = b"the cache"
    _conan.verify_digest("c.tgz", data, f"sha256:{hashlib.sha256(data).hexdigest()}")


def test_a_cache_whose_bytes_changed_under_the_tag_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._release_store import RELEASE_MANIFEST_ASSET

    root = _workspace(tmp_path)
    fake, repository = _forge(monkeypatch)
    tag = _released(fake, repository, "0.2.0")
    name = _conan.cache_name("acme-geometry", "0.2.0")
    _seal(repository, tag, "0.2.0", {name: b"the saved cache"})
    real_download = type(repository.release).download_asset

    def _tampered(self: object, dl_tag: str, dl_name: str) -> bytes:
        if dl_name == RELEASE_MANIFEST_ASSET:
            return real_download(self, dl_tag, dl_name)  # type: ignore[arg-type]
        return b"something else"

    monkeypatch.setattr(type(repository.release), "download_asset", _tampered)
    with pytest.raises(_FAILURES, match="do not match the release manifest digest"):
        _conan.restore_from_releases(root, "acme-geometry", "0.2.0", cwd=root)


# The round trip.


def test_the_publish_creates_the_release_and_attaches_every_host_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _workspace(tmp_path)
    fake, repository = _forge(monkeypatch)
    tag = "packages/geometry/v0.3.0"
    fake.create_tag(OWNER, REPO, tag)
    _saved(root, "0.3.0")
    _saved(root, "0.3.0", _another_host())
    _saved(root, "0.2.0")  # another version's cache stays where it is
    assert _conan.publish_to_releases(_member(root), root, version="0.3.0")
    release = repository.release.get(tag)
    assert release is not None
    assert release.body == "- the area function"
    assets = repository.release.assets(tag)
    from livery.workshop._release_store import RELEASE_MANIFEST_ASSET

    assert sorted(asset.name for asset in assets) == sorted(
        [
            _conan.cache_name("acme-geometry", "0.3.0"),
            _conan.cache_name("acme-geometry", "0.3.0", _another_host()),
            RELEASE_MANIFEST_ASSET,
        ]
    )
    assert assets[-1].name == RELEASE_MANIFEST_ASSET
    assert all(asset.digest.startswith("sha256:") for asset in assets)
    # Idempotent: a re-run attaches nothing and says so.
    capsys.readouterr()
    assert not _conan.publish_to_releases(_member(root), root, version="0.3.0")
    assert "already attached" in capsys.readouterr().out


def test_the_probe_answers_only_versions_whose_release_carries_a_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    fake, repository = _forge(monkeypatch)
    # A tag with no release at all.
    fake.create_tag(OWNER, REPO, "packages/geometry/v0.1.0")
    # A release the wave cut before the upload landed (even with an unsealed asset).
    _released(fake, repository, "0.2.0")
    # A release sealed with this host's cache and manifest.
    tag = _released(fake, repository, "0.3.0")
    _seal(
        repository,
        tag,
        "0.3.0",
        {_conan.cache_name("acme-geometry", "0.3.0"): b"cache"},
    )
    target = RegistryTarget(kind="conan", url="fake://acme", releases=True)
    registry = _conan.ConanRegistry(target, root=root)
    assert registry.versions("acme-geometry") == ("0.3.0",)
    assert registry.versions("acme-ghost") == ()
    # The wave polls the probe: each later answer reads the same
    # repository, and sees what was sealed since.
    _seal(
        repository,
        "packages/geometry/v0.2.0",
        "0.2.0",
        {_conan.cache_name("acme-geometry", "0.2.0"): b"c"},
    )
    assert registry.versions("acme-geometry") == ("0.2.0", "0.3.0")


def test_the_restore_verifies_the_digest_and_hands_the_file_to_conan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _workspace(tmp_path)
    fake, repository = _forge(monkeypatch)
    tag = _released(fake, repository, "0.2.0")
    name = _conan.cache_name("acme-geometry", "0.2.0")
    _seal(repository, tag, "0.2.0", {name: b"the saved cache"})
    seen: list[tuple[str, bytes]] = []

    class _Done:
        code = 0
        stdout = ""
        stderr = ""

    def _fake_conan(cwd: Path, *args: str, env: object = None) -> _Done:
        del cwd, env
        assert args[:2] == ("cache", "restore")
        seen.append((args[-1], Path(args[-1]).read_bytes()))
        return _Done()

    monkeypatch.setattr(_conan, "_conan", _fake_conan)
    _conan.restore_from_releases(root, "acme-geometry", "0.2.0", cwd=root)
    assert [payload for _path, payload in seen] == [b"the saved cache"]
    assert Path(seen[0][0]).name == name
    out = capsys.readouterr().out
    assert "verified" in out and "restored from releases" in out


def test_the_ladder_answers_the_forge_releases_when_it_hosts_no_conan_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    _forge(monkeypatch)
    monkeypatch.delenv("CONAN_REMOTE_URL", raising=False)
    target = resolve_registry(root, "conan")
    assert target.releases and not target.local
    assert target.url == f"fake://{OWNER}/{REPO}"


def test_the_changelog_entry_is_the_release_body(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    package = _member(root)
    assert _conan.changelog_entry(package, "0.3.0") == "- the area function"
    assert _conan.changelog_entry(package, "0.2.0") == "- older"
    assert _conan.changelog_entry(package, "9.9.9") == ""


def test_the_waves_floor_check_reads_the_attached_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A floor no release carries stops the wave before anything uploads."""
    from livery.workshop._packages import Edge
    from livery.workshop._publish import floor_probe

    root = _workspace(tmp_path)
    fake, repository = _forge(monkeypatch)
    library = _member(root)
    extension = Package(
        directory=root / "packages" / "ext",
        path="packages/ext",
        name="acme-ext",
        depends=(Edge(path="packages/geometry", kind="build", floor="0.1.0"),),
        extensions=("nanobind",),
    )
    target = RegistryTarget(kind="conan", url="fake://acme", releases=True)
    by_path = {library.path: library}

    def registry_for(_package: Package) -> _conan.ConanRegistry:
        return _conan.ConanRegistry(target, root=root)

    with pytest.raises(_FAILURES, match=r"floors acme-geometry at 0\.1\.0"):
        floor_probe(extension, by_path, registry_for)
    tag = _released(fake, repository, "0.1.0")
    _seal(
        repository,
        tag,
        "0.1.0",
        {_conan.cache_name("acme-geometry", "0.1.0"): b"cache"},
    )
    floor_probe(extension, by_path, registry_for)


def test_restore_from_foreign_conan_release_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """restore_from_releases resolves foreign repository entries cleanly."""
    from livery.workshop._release_store import (
        RELEASE_MANIFEST_ASSET,
        build_release_manifest,
    )

    root = _workspace(tmp_path)
    (root / "workshop.toml").write_text(
        (root / "workshop.toml").read_text("utf-8")
        + '\n[[registries.conan]]\nstore = "releases"\nrepository = "vendor/lib"\n',
        encoding="utf-8",
    )
    fake, _repo = _forge(monkeypatch)
    fake.create_repo("vendor", "lib")
    foreign = fake.repository("vendor", "lib")
    tag = "packages/widget/v1.0.0"
    fake.create_tag("vendor", "lib", tag)
    cache_file = _conan.cache_name("vendor-widget", "1.0.0")
    foreign.release.create(tag, name="vendor-widget 1.0.0")
    foreign.release.upload_asset(tag, cache_file, b"foreign-bytes")
    _m, encoded = build_release_manifest(
        repository="vendor/lib",
        tag=tag,
        package="vendor-widget",
        version="1.0.0",
        commit="c" * 40,
        assets={cache_file: b"foreign-bytes"},
    )
    foreign.release.upload_asset(tag, RELEASE_MANIFEST_ASSET, encoded)
    monkeypatch.setattr("livery.workshop._forge_lane.this_forge", lambda _root: fake)

    seen: list[bytes] = []

    class _Done:
        code = 0
        stdout = ""
        stderr = ""

    def _fake_conan(_cwd: Path, *args: str, env: object = None) -> _Done:
        del env
        seen.append(Path(args[-1]).read_bytes())
        return _Done()

    monkeypatch.setattr(_conan, "_conan", _fake_conan)
    _conan.restore_from_releases(root, "vendor-widget", "1.0.0", cwd=root)
    assert seen == [b"foreign-bytes"]
