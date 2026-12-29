"""Fail-closed mirror policy: strict-sources and PolicyDenied refusal."""

from __future__ import annotations

import io
import sys
from pathlib import Path

import pytest

from livery.strongroom import Digest, FolderSource
from livery.strongroom import PolicyDenied as StrongroomPolicyDenied
from livery.toolroom import (
    Artifact,
    Home,
    Layout,
    Record,
    RecordDelta,
    Store,
    StoreError,
    TableError,
    _engine,
    read_table,
    validate_table,
)
from toolroom_archives import make_zip, sha

HOST = "linux-x64"
EXE = ".exe" if sys.platform == "win32" else ""


def _record(name: str, data: bytes, version: str = "1.0.0") -> Record:
    return Record(
        name,
        kind="download",
        hosts=(HOST,),
        layout=Layout(
            entry_points=(f"{name}-{version}/bin/{name}{EXE}",),
            paths=("bin",),
        ),
        deltas=(
            RecordDelta(
                1,
                version,
                "",
                {
                    HOST: Artifact(
                        f"https://origin.test/{name}/{version}/{HOST}.zip",
                        sha(data),
                    )
                },
            ),
        ),
    )


def _artifact_bytes(name: str = "tool", version: str = "1.0.0") -> bytes:
    entry = f"{name}-{version}/bin/{name}{EXE}"
    return make_zip({entry: b"bin"}, executable=(entry,))


def test_strict_sources_table_validation(tmp_path: Path) -> None:
    assert validate_table({"strict-sources": True}) == {"strict-sources": True}
    assert validate_table({"strict-sources": False}) == {"strict-sources": False}

    for bad in ("yes", 1):
        with pytest.raises(TableError, match="expected a boolean") as caught:
            validate_table({"strict-sources": bad})
        assert caught.value.code == "invalid_type"

    cfg = tmp_path / "toolroom.toml"
    cfg.write_text("[toolroom]\nstrict-sources = true\n", encoding="utf-8")
    assert read_table(tmp_path) == {"strict-sources": True}


def test_store_refuses_strict_sources_with_empty_sources(tmp_path: Path) -> None:
    with pytest.raises(StoreError, match="strict-sources is enabled") as caught:
        Store(Home(tmp_path / "home"), host=HOST, sources=(), strict_sources=True)
    assert caught.value.code == "strict_sources_empty"


def test_store_strict_sources_miss_refuses_origin_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror_dir = tmp_path / "mirror"
    mirror_store = Home(mirror_dir).open_store()
    data = _artifact_bytes()
    spec = _record("tool", data)
    download_calls: list[str] = []

    def forbid_download(url: str) -> bytes:
        download_calls.append(url)
        raise AssertionError(f"origin download must not be called for {url}")

    monkeypatch.setattr(_engine, "download", forbid_download)
    store = Store(
        Home(tmp_path / "home"),
        host=HOST,
        sources=(FolderSource(mirror_store.root),),
        strict_sources=True,
    )
    with pytest.raises(StoreError, match="strict-sources is enabled") as caught:
        store.ensure(spec, "1.0.0")
    assert caught.value.code == "strict_sources_miss"
    assert download_calls == []


def test_store_strict_sources_hit_serves_from_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror_dir = tmp_path / "mirror"
    data = _artifact_bytes()
    mirror_store = Home(mirror_dir).open_store()
    mirror_store.land(io.BytesIO(data), expected=Digest("sha256", sha(data)))
    spec = _record("tool", data)
    download_calls: list[str] = []

    def forbid_download(url: str) -> bytes:
        download_calls.append(url)
        raise AssertionError(f"origin download must not be called for {url}")

    monkeypatch.setattr(_engine, "download", forbid_download)
    store = Store(
        Home(tmp_path / "home"),
        host=HOST,
        sources=(FolderSource(mirror_store.root),),
        strict_sources=True,
    )
    ensured = store.ensure(spec, "1.0.0")
    assert ensured.installed is True
    assert download_calls == []


@pytest.mark.parametrize("status", [401, 403, 451])
def test_store_mirror_policy_denied_refuses_origin_fallback_even_when_not_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    mirror_dir = tmp_path / "mirror"
    mirror_store = Home(mirror_dir).open_store()
    data = _artifact_bytes()
    spec = _record("tool", data)
    download_calls: list[str] = []

    def forbid_download(url: str) -> bytes:
        download_calls.append(url)
        raise AssertionError(f"origin download must not be called for {url}")

    def deny_fetch(_digest: Digest) -> Path:
        raise StrongroomPolicyDenied(f"HTTP {status} denied access", status=status)

    monkeypatch.setattr(_engine, "download", forbid_download)
    store = Store(
        Home(tmp_path / "home"),
        host=HOST,
        sources=(FolderSource(mirror_store.root),),
        strict_sources=False,
    )
    monkeypatch.setattr(store.objects, "fetch", deny_fetch)

    with pytest.raises(StoreError, match="mirror denied access") as caught:
        store.ensure(spec, "1.0.0")
    assert caught.value.code == "policy_denied"
    assert str(status) in str(caught.value)
    assert download_calls == []
