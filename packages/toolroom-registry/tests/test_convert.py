"""Tests for bulk mise/aqua conversion, backend refusals, and THIRD-PARTY-LICENSES."""

from __future__ import annotations

import hashlib
import io
import pathlib
import tarfile
import zipfile
from datetime import UTC, datetime

import pytest

from livery.footman import Failed
from livery.toolroom import (
    DEFAULT_HOSTS,
    Catalogue,
    Home,
    Record,
    Requirement,
    Store,
    resolve,
    resolve_lock,
)
from livery.toolroom_registry import _convert, _index, _ingest, _tasks

NOW = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)


def _targz(files: dict[str, tuple[bytes, int]]) -> bytes:
    """Create a deterministic tar.gz archive in memory."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tf:
        for name, (data, mode) in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            info.mtime = 0
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _zip(files: dict[str, bytes]) -> bytes:
    """Create a deterministic zip archive in memory."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in sorted(files.items()):
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            zf.writestr(info, data)
    return buf.getvalue()


# --- Pure-stdlib YAML parser --------------------------------------------------


def test_parse_yaml_handles_aqua_subset_features():
    """Aqua YAML subset: nested maps/lists, quotes, comments, flow, and blocks."""
    doc = _convert.parse_yaml(
        """\
---
# top comment
packages:
  - type: github_release
    repo_owner: astral-sh
    repo_name: ruff
    description: >-
      An extremely fast
      Python linter.
    notes: |
      line 1
      line 2
    enabled: true
    disabled: false
    nothing: null
    count: 42
    tags: [python, "lint,er", 'fast''er']
    inline_map: {os: linux, arch: "amd64"}
    replacements:
      amd64: x86_64 # inline comment
      darwin: 'apple-darwin'
    files:
      - name: ruff
        src: "{{.AssetWithoutExt}}/ruff"
    empty_key:
"""
    )
    assert isinstance(doc, dict)
    pkg = doc["packages"][0]
    assert pkg["type"] == "github_release"
    assert pkg["description"] == "An extremely fast Python linter."
    assert pkg["notes"] == "line 1\nline 2"
    assert pkg["enabled"] is True
    assert pkg["disabled"] is False
    assert pkg["nothing"] is None
    assert pkg["count"] == 42
    assert pkg["tags"] == ["python", "lint,er", "fast'er"]
    assert pkg["inline_map"] == {"os": "linux", "arch": "amd64"}
    assert pkg["replacements"] == {"amd64": "x86_64", "darwin": "apple-darwin"}
    assert pkg["files"] == [{"name": "ruff", "src": "{{.AssetWithoutExt}}/ruff"}]
    assert pkg["empty_key"] is None
    assert _convert.parse_yaml("# only comments\n\n") == {}


# --- Acceptance: refusal of plugin, script, and language-installer backends ---


@pytest.mark.parametrize(
    ("spec", "expected_backend"),
    [
        ("asdf:mise-plugins/mise-foo", "asdf"),
        ("vfox:version-fox/vfox-foo", "vfox"),
        ("script:https://example.com/install.sh", "script"),
        ("sh:install.sh", "sh"),
        ("bash:install.sh", "bash"),
        ("cargo:ripgrep", "cargo"),
        ("pipx:black", "pipx"),
        ("npm:prettier", "npm"),
        ("go:github.com/junegunn/fzf", "go"),
        ("gem:rubocop", "gem"),
        ("ubi:owner/repo", "ubi"),
        ("dotnet:csharpier", "dotnet"),
        ("conda:numpy", "conda"),
        ("core:python", "core"),
        ("bare-no-scheme", "bare-no-scheme"),
    ],
)
def test_converter_refuses_non_download_backends_naming_the_backend(
    spec: str, expected_backend: str
):
    """Refuse plugin, script, and language-installer backends, naming each."""
    with pytest.raises(_convert.UnsupportedBackendError, match=expected_backend):
        _convert.parse_backend(spec, tool="demo")

    toml_text = f'backends = ["{spec}"]\ndescription = "demo"\n'
    with pytest.raises(_convert.UnsupportedBackendError, match=expected_backend):
        _convert.parse_mise_entry("demo", toml_text)


def test_converter_refuses_non_download_aqua_package_type(tmp_path: pathlib.Path):
    """Aqua packages using go_install or cargo are refused naming the type."""
    aqua_dir = tmp_path / "aqua"
    pkg_dir = aqua_dir / "pkgs" / "owner" / "go-tool"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "registry.yaml").write_text(
        """\
packages:
  - type: go_install
    path: github.com/owner/go-tool
""",
        encoding="utf-8",
    )
    with pytest.raises(_convert.UnsupportedBackendError, match="go_install"):
        _convert.load_aqua_package("owner/go-tool", aqua_dir=aqua_dir)


# --- Acceptance: fm toolroom.convert --only=ruff -> verify + lockable ---------


def _build_ruff_fixture(
    tmp_path: pathlib.Path,
) -> tuple[
    pathlib.Path,
    pathlib.Path,
    dict[str, bytes],
    list[tuple[str, str]],
]:
    """Create realistic mise + aqua fixture registries and per-host ruff archives."""
    mise_dir = tmp_path / "mise" / "registry"
    mise_dir.mkdir(parents=True)
    (mise_dir / "ruff.toml").write_text(
        """\
backends = [
  "aqua:astral-sh/ruff",
  "pipx:ruff",
]
description = "An extremely fast Python linter and code formatter"
""",
        encoding="utf-8",
    )

    aqua_dir = tmp_path / "aqua" / "pkgs"
    ruff_aqua = aqua_dir / "astral-sh" / "ruff"
    ruff_aqua.mkdir(parents=True)
    (ruff_aqua / "registry.yaml").write_text(
        """\
packages:
  - type: github_release
    repo_owner: astral-sh
    repo_name: ruff
    description: An extremely fast Python linter and code formatter
    asset: ruff-{{.Arch}}-{{.OS}}.{{.Format}}
    format: tar.gz
    replacements:
      amd64: x86_64
      arm64: aarch64
      darwin: apple-darwin
      linux: unknown-linux-gnu
      windows: pc-windows-msvc
    files:
      - name: ruff
        src: "{{.AssetWithoutExt}}/ruff"
    overrides:
      - goos: windows
        format: zip
        files:
          - name: ruff
            src: ruff.exe
    checksum:
      type: github_release
      asset: "{{.Asset}}.sha256"
      algorithm: sha256
""",
        encoding="utf-8",
    )

    base_url = "https://github.com/astral-sh/ruff/releases/download/0.15.14"
    blobs: dict[str, bytes] = {}
    assets: list[tuple[str, str]] = []
    specs = {
        "ruff-aarch64-apple-darwin.tar.gz": (
            "tar",
            "ruff-aarch64-apple-darwin/ruff",
            b"#!/bin/sh\necho ruff macos-arm64\n",
        ),
        "ruff-x86_64-apple-darwin.tar.gz": (
            "tar",
            "ruff-x86_64-apple-darwin/ruff",
            b"#!/bin/sh\necho ruff macos-x64\n",
        ),
        "ruff-x86_64-unknown-linux-gnu.tar.gz": (
            "tar",
            "ruff-x86_64-unknown-linux-gnu/ruff",
            b"#!/bin/sh\necho ruff linux-x64\n",
        ),
        "ruff-aarch64-unknown-linux-gnu.tar.gz": (
            "tar",
            "ruff-aarch64-unknown-linux-gnu/ruff",
            b"#!/bin/sh\necho ruff linux-arm64\n",
        ),
        "ruff-x86_64-pc-windows-msvc.zip": (
            "zip",
            "ruff.exe",
            b"MZruff-win-x64",
        ),
        "ruff-aarch64-pc-windows-msvc.zip": (
            "zip",
            "ruff.exe",
            b"MZruff-win-arm",
        ),
    }
    for asset_name, (kind, inner_path, payload) in specs.items():
        archive = (
            _targz({inner_path: (payload, 0o755)})
            if kind == "tar"
            else _zip({inner_path: payload})
        )
        url = f"{base_url}/{asset_name}"
        blobs[url] = archive
        assets.append((asset_name, url))
        sha_name = f"{asset_name}.sha256"
        sha_url = f"{base_url}/{sha_name}"
        digest = hashlib.sha256(archive).hexdigest()
        blobs[sha_url] = f"{digest}  {asset_name}\n".encode()
        assets.append((sha_name, sha_url))

    return mise_dir.parent, aqua_dir, blobs, assets


def test_convert_only_ruff_produces_verifiable_and_lockable_record(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    """`fm toolroom.convert --only=ruff` writes a record passing verify and lock."""
    mise_root, aqua_root, blobs, assets = _build_ruff_fixture(tmp_path)
    out_dir = tmp_path / "records"
    store = Store(Home(tmp_path / "home"))

    monkeypatch.setattr(_convert, "fetch_bytes", lambda url, **_kw: blobs[url])
    monkeypatch.setattr(
        _convert,
        "_default_latest_release",
        lambda forge, repo: ("0.15.14", "0.15.14", "2026-05-21"),
    )
    monkeypatch.setattr(
        _convert, "_default_assets_for", lambda forge, repo, tag: list(assets)
    )
    monkeypatch.setattr(_tasks, "_bench_store", lambda: store)

    result = _tasks.tools_convert(
        only="ruff",
        mise=str(mise_root),
        aqua=str(aqua_root),
        out=str(out_dir),
    )
    assert result == {
        "converted": ["ruff"],
        "refused": {},
        "failed": {},
        "skipped": {},
    }

    record = Record.load(out_dir / "ruff.jsonl")
    assert record.kind == "download"
    assert record.hosts == DEFAULT_HOSTS
    assert record.verify == {"method": "checksum", "file": "{asset}.sha256"}
    assert record.allowed_origins == ("https://github.com/astral-sh/ruff/releases/",)
    assert "fast Python linter" in record.description

    delta = record.delta_for("0.15.14")
    assert delta.surface is None  # strictly download-only
    assert delta.published_at
    assert delta.provenance["source"] == "mise/aqua"
    assert delta.provenance["upstream"] == "aqua:astral-sh/ruff"
    assert delta.provenance["method"] == "checksum"

    # Accepted by fm toolroom.verify across all 6 hosts.
    report = _ingest.verify(record, "0.15.14", store=store)
    assert report.passed, [str(f) for f in report.findings]
    assert report.hosts == DEFAULT_HOSTS

    # Lockable across hosts via built index and Catalogue.
    index_dir = tmp_path / "index"
    built = _index.build(out_dir, index_dir)
    assert "ruff" in built.tools
    assert "ruff" not in built.surfaces  # download-only has no surface tree

    catalogue = Catalogue.of_index(str(index_dir), home=Home(tmp_path / "cat-home"))
    lock = resolve_lock(
        catalogue,
        [Requirement.parse("ruff>=0.15.0")],
        hosts=("linux-x64", "macos-arm64", "windows-x64"),
    )
    locked = lock.tools["ruff"]
    assert locked.version == "0.15.14"
    assert set(locked.hosts) == {"linux-x64", "macos-arm64", "windows-x64"}


# --- Rename mapping, all 5 download backends, and verify rules ----------------


def test_aqua_rename_and_pin_on_first_sight_verify_and_install(tmp_path: pathlib.Path):
    """Map aqua files[].src != files[].name to `rename` and pin-on-first-sight."""
    aqua_dir = tmp_path / "aqua"
    pkg_dir = aqua_dir / "owner" / "mytool"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "registry.yaml").write_text(
        """\
packages:
  - type: github_release
    repo_owner: owner
    repo_name: mytool
    description: Tool with renamed binary
    version_overrides:
      - version_constraint: "true"
        asset: mytool-{{.Version}}-{{.OS}}-{{.Arch}}.{{.Format}}
        format: tar.gz
        files:
          - name: mytool
            src: mytool-{{.OS}}-{{.Arch}}
        overrides:
          - goos: windows
            format: zip
            files:
              - name: mytool
                src: mytool-windows-{{.Arch}}.exe
    supported_envs:
      - linux/amd64
      - windows/amd64
""",
        encoding="utf-8",
    )

    base = "https://github.com/owner/mytool/releases/download/v1.2.3"
    linux_tgz = _targz({"mytool-linux-amd64": (b"#!/bin/sh\necho hi\n", 0o755)})
    win_zip = _zip({"mytool-windows-amd64.exe": b"MZhi"})
    blobs = {
        f"{base}/mytool-v1.2.3-linux-amd64.tar.gz": linux_tgz,
        f"{base}/mytool-v1.2.3-windows-amd64.zip": win_zip,
    }
    assets = [
        (
            "mytool-v1.2.3-linux-amd64.tar.gz",
            f"{base}/mytool-v1.2.3-linux-amd64.tar.gz",
        ),
        ("mytool-v1.2.3-windows-amd64.zip", f"{base}/mytool-v1.2.3-windows-amd64.zip"),
    ]
    store = Store(Home(tmp_path / "home"))
    converted = _convert.convert_tool(
        "mytool",
        _convert.parse_backend("aqua:owner/mytool"),
        version="1.2.3",
        tag="v1.2.3",
        aqua_dir=aqua_dir,
        store=store,
        fetch=lambda u: blobs[u],
        assets_for=lambda _f, _r, _t: assets,
        now=NOW,
    )
    assert converted.verify_method == "pin-on-first-sight"
    assert converted.record.verify == {"method": "pin-on-first-sight"}
    assert converted.hosts == ("linux-x64", "windows-x64")
    assert resolve(converted.record, "1.2.3", "linux-x64").rename == {
        "mytool-linux-amd64": "mytool"
    }
    assert resolve(converted.record, "1.2.3", "windows-x64").rename == {
        "mytool-windows-amd64.exe": "mytool.exe"
    }
    report = _ingest.verify(converted.record, "1.2.3", store=store)
    assert report.passed, [str(f) for f in report.findings]


def test_aqua_verify_rule_extraction_for_all_methods():
    """Verify rule mapping for attestation, SLSA, cosign, minisign, checksum, none."""
    assert _convert._aqua_verify_rule(
        {
            "repo_owner": "org",
            "repo_name": "app",
            "github_artifact_attestations": {
                "signer-workflow": "org/app/.github/w.yml"
            },
        }
    ) == {
        "method": "attestation",
        "repo": "org/app",
        "signer_workflow": "org/app/.github/w.yml",
    }
    assert _convert._aqua_verify_rule(
        {
            "repo_owner": "org",
            "repo_name": "app",
            "slsa_provenance": {"asset": "multiple.intoto.jsonl"},
        }
    ) == {
        "method": "attestation",
        "repo": "org/app",
        "file": "multiple.intoto.jsonl",
    }
    assert _convert._aqua_verify_rule(
        {
            "cosign": {
                "opts": [
                    "--certificate-identity-regexp=^https://github\\.com/org/app",
                    "--certificate-oidc-issuer=https://token.actions.githubusercontent.com",
                ]
            }
        }
    ) == {
        "method": "cosign",
        "identity_regexp": "^https://github\\.com/org/app",
        "oidc_issuer": "https://token.actions.githubusercontent.com",
    }
    minisig_pub = "RWQf6LRCGA9i53mlYecO4IzT51TGPpvWucNSCh1CBM0QTaLn73Y7GFO3"
    assert _convert._aqua_verify_rule(
        {
            "minisign": {
                "public_key": minisig_pub,
                "asset": "{{.Asset}}.minisig",
            }
        }
    ) == {
        "method": "minisign",
        "public_key": minisig_pub,
        "file": "{asset}.minisig",
    }
    assert _convert._aqua_verify_rule(
        {"checksum": {"url": "https://x/{{.Asset}}.sha256"}}
    ) == {
        "method": "checksum",
        "url": "https://x/{asset}.sha256",
    }
    assert _convert._aqua_verify_rule({}) == {"method": "pin-on-first-sight"}


def test_github_gitlab_http_packslip_backends(tmp_path: pathlib.Path):
    """All four non-aqua download backends convert cleanly into verifiable records."""
    store = Store(Home(tmp_path / "home"))

    # 1. github backend with platform-suffixed archive binary + SHA256SUMS
    gh_tgz = _targz({"v2.0.0/demo-linux-x86_64": (b"#!/bin/sh\necho gh\n", 0o755)})
    gh_url = (
        "https://github.com/acme/demo/releases/download/v2.0.0/demo-linux-x86_64.tar.gz"
    )
    sums_url = "https://github.com/acme/demo/releases/download/v2.0.0/SHA256SUMS"
    gh_sha = hashlib.sha256(gh_tgz).hexdigest()
    gh_blobs = {
        gh_url: gh_tgz,
        sums_url: f"{gh_sha}  demo-linux-x86_64.tar.gz\n".encode(),
    }
    gh_conv = _convert.convert_tool(
        "demo",
        _convert.parse_backend("github:acme/demo[exe=demo]"),
        store=store,
        fetch=lambda u: gh_blobs[u],
        latest_release=lambda _f, _r: ("2.0.0", "v2.0.0", "2026-06-01"),
        assets_for=lambda _f, _r, _t: [
            ("demo-linux-x86_64.tar.gz", gh_url),
            ("SHA256SUMS", sums_url),
        ],
        now=NOW,
    )
    assert gh_conv.verify_method == "checksum"
    assert gh_conv.record.layout.root == "v{version}"
    assert gh_conv.record.layout.rename == {"demo-linux-x86_64": "demo"}
    assert _ingest.verify(gh_conv.record, "2.0.0", store=store).passed

    # 2. gitlab backend without vendor verification -> pin-on-first-sight
    gl_bin = b"#!/bin/sh\necho gl\n"
    gl_url = (
        "https://gitlab.com/grp/proj/-/releases/v1.0.0/downloads/gltool-linux-x86_64"
    )
    gl_conv = _convert.convert_tool(
        "gltool",
        _convert.parse_backend("gitlab:grp/proj"),
        version="1.0.0",
        store=store,
        fetch=lambda u: gl_bin,
        assets_for=lambda _f, _r, _t: [("gltool-linux-x86_64", gl_url)],
        now=NOW,
    )
    assert gl_conv.verify_method == "pin-on-first-sight"
    assert gl_conv.record.allowed_origins == ("https://gitlab.com/grp/proj/",)
    assert gl_conv.record.layout.file == "gltool"
    assert _ingest.verify(gl_conv.record, "1.0.0", store=store).passed

    # 3. http backend with checksum_url
    http_tgz = _targz({"httptool": (b"#!/bin/sh\necho http\n", 0o755)})
    http_url = "https://dl.example.com/releases/3.1.0/httptool.tar.gz"
    http_sha_url = "https://dl.example.com/releases/3.1.0/httptool.tar.gz.sha256"
    http_blobs = {
        http_url: http_tgz,
        http_sha_url: hashlib.sha256(http_tgz).hexdigest().encode(),
    }
    http_conv = _convert.convert_tool(
        "httptool",
        _convert.parse_backend(
            "http:https://dl.example.com/releases/{version}/httptool.tar.gz"
            "[checksum_url=https://dl.example.com/releases/{version}/httptool.tar.gz.sha256]"
        ),
        version="3.1.0",
        store=store,
        fetch=lambda u: http_blobs[u],
        now=NOW,
    )
    assert http_conv.verify_method == "checksum"
    assert http_conv.record.allowed_origins == ("https://dl.example.com/releases/",)
    assert _ingest.verify(http_conv.record, "3.1.0", store=store).passed

    # 4. packslip backend (GitHub repo form)
    ps_tgz = _targz({"packtool": (b"#!/bin/sh\necho ps\n", 0o755)})
    ps_url = "https://github.com/acme/packtool/releases/download/v0.5.0/packtool-linux-amd64.tar.gz"
    ps_conv = _convert.convert_tool(
        "packtool",
        _convert.parse_backend("packslip:acme/packtool"),
        version="0.5.0",
        store=store,
        fetch=lambda u: ps_tgz,
        assets_for=lambda _f, _r, _t: [("packtool-linux-amd64.tar.gz", ps_url)],
        now=NOW,
    )
    assert ps_conv.source == "mise/packslip"
    assert ps_conv.verify_method == "pin-on-first-sight"
    assert _ingest.verify(ps_conv.record, "0.5.0", store=store).passed


def test_bulk_convert_separates_converted_refused_and_failed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    """Bulk run converts download tools and refuses plugin/installer tools."""
    mise_dir = tmp_path / "mise" / "registry"
    mise_dir.mkdir(parents=True)
    (mise_dir / "good.toml").write_text(
        'backends = [{ full = "http:https://dl.example.com/v1/good.tar.gz" }]\n'
        'description = "A good tool"\n',
        encoding="utf-8",
    )
    (mise_dir / "plug.toml").write_text(
        'backends = ["asdf:mise-plugins/mise-plug"]\n', encoding="utf-8"
    )
    (mise_dir / "badsha.toml").write_text(
        'backends = ["http:https://dl.example.com/v1/bad.tar.gz'
        '[checksum_url=https://dl.example.com/v1/bad.sha256]"]\n',
        encoding="utf-8",
    )

    good_tgz = _targz({"good": (b"#!/bin/sh\necho good\n", 0o755)})
    blobs = {
        "https://dl.example.com/v1/good.tar.gz": good_tgz,
        "https://dl.example.com/v1/bad.tar.gz": good_tgz,
        "https://dl.example.com/v1/bad.sha256": ("0" * 64).encode(),
    }
    out_dir = tmp_path / "out"
    report = _convert.convert_mise_directory(
        mise_dir,
        out_dir=out_dir,
        fetch=lambda u: blobs[u],
        now=NOW,
    )
    assert [c.name for c in report.converted] == ["good"]
    assert (out_dir / "good.jsonl").is_file()
    assert "plug" in report.refused and "asdf" in report.refused["plug"]
    assert "badsha" in report.failed and "verification" in report.failed["badsha"]

    # Requesting a refused tool explicitly via `fm toolroom.convert --only=plug` fails.
    monkeypatch.setattr(_convert, "fetch_bytes", lambda url, **_kw: blobs[url])
    monkeypatch.setattr(_tasks, "_bench_store", lambda: Store(Home(tmp_path / "h")))
    with pytest.raises(Failed, match="asdf"):
        _tasks.tools_convert(only="plug", mise=str(mise_dir), out=str(out_dir))


def test_aqua_http_raw_dry_run_and_remote_only(tmp_path: pathlib.Path):
    """Aqua http+raw, packslip URL, dry_run, and remote --only fetch work cleanly."""
    aqua_dir = tmp_path / "aqua"
    pkg_dir = aqua_dir / "vendor" / "rawtool"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "registry.yaml").write_text(
        """\
packages:
  - type: http
    description: Bare binary over HTTP
    url: https://dl.example.com/rawtool/{{.Version}}/rawtool-{{.OS}}-{{.Arch}}
    format: raw
    supported_envs:
      - linux/amd64
""",
        encoding="utf-8",
    )
    raw_url = "https://dl.example.com/rawtool/1.0.0/rawtool-linux-amd64"
    raw_bin = b"#!/bin/sh\necho raw\n"
    store = Store(Home(tmp_path / "home"))
    conv = _convert.convert_tool(
        "rawtool",
        _convert.parse_backend("aqua:vendor/rawtool"),
        version="1.0.0",
        aqua_dir=aqua_dir,
        store=store,
        fetch=lambda u: raw_bin,
        now=NOW,
    )
    assert conv.record.layout.file == "rawtool"
    assert conv.record.allowed_origins == ("https://dl.example.com/rawtool/",)
    assert _ingest.verify(conv.record, "1.0.0", store=store).passed

    # Packslip with direct HTTPS URL delegates cleanly to HTTP conversion.
    ps_url = "https://dl.example.com/ps/v1/pstool"
    ps = _convert.convert_tool(
        "pstool",
        _convert.parse_backend(f"packslip:{ps_url}"),
        version="1.0.0",
        store=store,
        fetch=lambda u: raw_bin,
        now=NOW,
    )
    assert ps.record.layout.file == "pstool"
    assert _ingest.verify(ps.record, "1.0.0", store=store).passed

    # Remote `--only` fetch without local `--mise`, with `dry_run=True` writes nothing.
    out_dir = tmp_path / "dry-out"
    remote_blobs = {
        f"{_convert.MISE_GITHUB_RAW}/rawtool.toml": (
            b'backends = ["aqua:vendor/rawtool"]\ndescription = "Remote raw"\n'
        ),
        raw_url: raw_bin,
    }
    report = _convert.convert_mise_directory(
        None,
        aqua_dir=aqua_dir,
        only=("rawtool",),
        version="1.0.0",
        out_dir=out_dir,
        dry_run=True,
        store=store,
        fetch=lambda u: remote_blobs[u],
        now=NOW,
    )
    assert [c.name for c in report.converted] == ["rawtool"]
    assert not (out_dir / "rawtool.jsonl").exists()


def test_converter_edge_cases_and_error_paths(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    """Cover template helpers, YAML edge cases, forge discovery, and error paths."""
    # YAML parser edge cases: escapes, nested flow, empty flow, bare dash items.
    parsed = _convert.parse_yaml(
        """\
empty_list: []
empty_map: {}
escaped: "a \\"b\\" \\n c"
nested: [[1, "a,b"], {k: 'v'}]
items:
  -
    name: one
  - two
"""
    )
    assert parsed["empty_list"] == []
    assert parsed["empty_map"] == {}
    assert parsed["escaped"] == 'a "b" \n c'
    assert parsed["nested"] == [[1, "a,b"], {"k": "v"}]
    assert parsed["items"] == [{"name": "one"}, "two"]
    with pytest.raises(_convert.ConversionError, match="malformed YAML"):
        _convert.parse_yaml("bad: {not_a_pair}\n")

    # Aqua template functions: trimV and trimPrefix.
    assert (
        _convert._render_aqua_template(
            "{{trimV .Version}}-{{trimPrefix 'rel-' .Tag}}",
            {"Version": "v1.2.3", "Tag": "rel-4.5.6"},
        )
        == "1.2.3-4.5.6"
    )

    # Backend and mise TOML error paths.
    with pytest.raises(_convert.ConversionError, match="names no target"):
        _convert.parse_backend("github:   ", tool="x")
    with pytest.raises(_convert.ConversionError, match="invalid mise TOML"):
        _convert.parse_mise_entry("x", "not = [valid")
    with pytest.raises(_convert.UnsupportedBackendError, match="no backends"):
        _convert.parse_mise_entry("x", "backends = []\n")

    # Aqua load errors.
    aqua_dir = tmp_path / "aqua"
    aqua_dir.mkdir()
    with pytest.raises(_convert.ConversionError, match="not found"):
        _convert.load_aqua_package("missing/pkg", aqua_dir=aqua_dir)
    empty_pkg = aqua_dir / "empty" / "pkg"
    empty_pkg.mkdir(parents=True)
    (empty_pkg / "registry.yaml").write_text("packages: []\n", encoding="utf-8")
    with pytest.raises(_convert.ConversionError, match="no packages"):
        _convert.load_aqua_package("empty/pkg", aqua_dir=aqua_dir)

    # HTTP invalid URL and aqua HTTP missing version.
    with pytest.raises(_convert.ConversionError, match="https://"):
        _convert.convert_tool("x", _convert.parse_backend("http:ftp://bad.example/x"))

    # Default latest release discovery for GitHub, GitLab, and unsupported forge.
    monkeypatch.setattr(
        _convert,
        "fetch_json",
        lambda url: (
            {"tag_name": "v1.2.3", "published_at": "2026-01-02T00:00:00Z"}
            if "github.com" in url
            else [{"tag_name": "v3.4.5", "released_at": "2026-03-04T00:00:00Z"}]
        ),
    )
    assert _convert._default_latest_release("github", "a/b") == (
        "1.2.3",
        "v1.2.3",
        "2026-01-02",
    )
    assert _convert._default_latest_release("gitlab", "g/p") == (
        "3.4.5",
        "v3.4.5",
        "2026-03-04",
    )
    with pytest.raises(_convert.ConversionError, match="cannot discover"):
        _convert._default_latest_release("other", "a/b")

    # convert_mise_directory validation errors.
    with pytest.raises(_convert.ConversionError, match="provide --mise"):
        _convert.convert_mise_directory(None)
    with pytest.raises(_convert.ConversionError, match="no mise registry entry"):
        _convert.convert_mise_directory(tmp_path, only=("missing",))

    # _admit_hosts refusals: empty candidates and outside allowed-origins.
    with pytest.raises(_convert.ConversionError, match="no matching host"):
        _convert._admit_hosts(
            name="x",
            description="",
            source="test",
            upstream="test",
            version="1.0.0",
            release_date="2026-01-01",
            verify_rule={"method": "pin-on-first-sight"},
            allowed_origins=("https://good.example/",),
            host_candidates={},
            release_assets=(),
            store=None,
            do_fetch=lambda _u: b"",
            runner=None,
            now=NOW,
            stamp="2026-12-06T12:00:00Z",
        )
    with pytest.raises(_convert.ConversionError, match="outside allowed-origins"):
        _convert._admit_hosts(
            name="x",
            description="",
            source="test",
            upstream="test",
            version="1.0.0",
            release_date="2026-01-01",
            verify_rule={"method": "pin-on-first-sight"},
            allowed_origins=("https://good.example/",),
            host_candidates={
                "linux-x64": ("x", "https://evil.example/x", {}),
            },
            release_assets=(),
            store=None,
            do_fetch=lambda _u: b"",
            runner=None,
            now=NOW,
            stamp="2026-12-06T12:00:00Z",
        )


# --- Acceptance: THIRD-PARTY-LICENSES contains both MIT texts -----------------


def test_index_build_writes_third_party_licenses_with_mise_and_aqua_mit(
    tmp_path: pathlib.Path,
):
    """`fm toolroom.index.build` writes THIRD-PARTY-LICENSES with both MIT texts."""
    records_dir = tmp_path / "records"
    records_dir.mkdir()
    into = tmp_path / "index"
    _index.build(records_dir, into)

    licenses_path = into / _index.LICENSES_FILE
    assert licenses_path.is_file()
    text = licenses_path.read_text(encoding="utf-8")

    # Both upstream registries are attributed with full MIT license text.
    assert "mise (https://github.com/jdx/mise)" in text
    assert "Copyright (c) 2022 Jeff Dickey" in text
    assert "aqua-registry (https://github.com/aquaproj/aqua-registry)" in text
    assert "Copyright (c) 2021 Shunsuke Suzuki" in text
    assert text.count("Permission is hereby granted, free of charge") >= 2
    assert text.count('THE SOFTWARE IS PROVIDED "AS IS"') >= 2


def test_convert_skips_existing_records_unless_overwrite(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    """Existing curated records (exact or underscore form) are skipped by default."""
    mise_root, aqua_root, blobs, assets = _build_ruff_fixture(tmp_path)
    (mise_root / "registry" / "git-cliff.toml").write_text(
        'description = "Changelog generator"\nbackends = ["aqua:orhun/git-cliff"]\n',
        encoding="utf-8",
    )
    out_dir = tmp_path / "records"
    out_dir.mkdir()
    curated_ruff = out_dir / "ruff.jsonl"
    curated_ruff.write_text('{"curated": "ruff"}\n', encoding="utf-8")
    curated_cliff = out_dir / "git_cliff.jsonl"
    curated_cliff.write_text('{"curated": "git_cliff"}\n', encoding="utf-8")

    store = Store(Home(tmp_path / "home"))
    monkeypatch.setattr(_convert, "fetch_bytes", lambda url, **_kw: blobs[url])
    monkeypatch.setattr(
        _convert,
        "_default_latest_release",
        lambda forge, repo: ("0.15.14", "0.15.14", "2026-05-21"),
    )
    monkeypatch.setattr(
        _convert, "_default_assets_for", lambda forge, repo, tag: list(assets)
    )
    monkeypatch.setattr(_tasks, "_bench_store", lambda: store)

    skipped = _tasks.tools_convert(
        only="ruff,git-cliff",
        mise=str(mise_root),
        aqua=str(aqua_root),
        out=str(out_dir),
    )
    assert skipped["converted"] == []
    assert skipped["refused"] == {}
    assert skipped["failed"] == {}
    skipped_map = skipped["skipped"]
    assert isinstance(skipped_map, dict)
    assert set(skipped_map) == {"ruff", "git-cliff"}
    assert "ruff.jsonl" in skipped_map["ruff"]
    assert "git_cliff.jsonl" in skipped_map["git-cliff"]
    assert curated_ruff.read_text(encoding="utf-8") == '{"curated": "ruff"}\n'
    assert curated_cliff.read_text(encoding="utf-8") == '{"curated": "git_cliff"}\n'

    replaced = _tasks.tools_convert(
        only="ruff",
        mise=str(mise_root),
        aqua=str(aqua_root),
        out=str(out_dir),
        overwrite=True,
    )
    assert replaced == {
        "converted": ["ruff"],
        "refused": {},
        "failed": {},
        "skipped": {},
    }
    assert Record.load(curated_ruff).delta_for("0.15.14").version == "0.15.14"


def test_aqua_link_shims_version_prefix_sibling_execs_and_http_repo_discovery(
    tmp_path: pathlib.Path,
):
    """Pin real-world aqua patterns: shims, version_prefix, sibling exes, http+repo."""
    aqua_dir = tmp_path / "aqua"
    store = Store(Home(tmp_path / "home"))

    # 1. Multi-alias files[].link -> shims (pnpm pattern) + sibling executable (codex).
    pkg_dir = aqua_dir / "pkgs" / "acme" / "multi"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "registry.yaml").write_text(
        """\
packages:
  - type: github_release
    repo_owner: acme
    repo_name: multi
    description: Multi-alias tool with helper
    version_prefix: rust-
    version_constraint: "false"
    version_overrides:
      - version_constraint: "true"
        asset: multi-{{.OS}}-{{.Arch}}.{{.Format}}
        format: tar.gz
        files:
          - name: multi
          - name: mt
            src: multi
            link: mt
        overrides:
          - goos: windows
            format: zip
        supported_envs:
          - linux/amd64
          - windows/amd64
""",
        encoding="utf-8",
    )
    linux_tar = _targz(
        {
            "multi": (b"#!/bin/sh\necho ok\n", 0o755),
            "multi-helper": (b"#!/bin/sh\necho h\n", 0o755),
        }
    )
    win_zip = _zip({"multi.exe": b"MZ", "multi-helper.exe": b"MZ"})
    linux_url = (
        "https://github.com/acme/multi/releases/download/"
        "rust-v1.2.3/multi-linux-amd64.tar.gz"
    )
    win_url = (
        "https://github.com/acme/multi/releases/download/"
        "rust-v1.2.3/multi-windows-amd64.zip"
    )
    blobs = {linux_url: linux_tar, win_url: win_zip}
    converted = _convert.convert_tool(
        "multi",
        _convert.parse_backend("aqua:acme/multi", tool="multi"),
        aqua_dir=aqua_dir,
        store=store,
        fetch=lambda u: blobs[u],
        latest_release=lambda forge, repo: ("rust-v1.2.3", "rust-v1.2.3", "2026-12-01"),
        assets_for=lambda forge, repo, tag: [
            ("multi-linux-amd64.tar.gz", linux_url),
            ("multi-windows-amd64.zip", win_url),
        ],
        now=NOW,
    )
    assert converted.version == "1.2.3"
    assert converted.record.layout.shims == {"mt": "multi"}
    assert converted.record.layout.rename is None
    assert converted.record.layout.entry_points == ("multi", "multi-helper")
    report = _ingest.verify(converted.record, "1.2.3", store=store)
    assert report.passed, [str(f) for f in report.findings]

    # 2. Aqua type: http with repo_owner/repo_name auto-discovers version & checksum.
    http_dir = aqua_dir / "pkgs" / "acme" / "htool"
    http_dir.mkdir(parents=True)
    h_base = "https://dl.acme.test/htool/{{trimV .Version}}"
    (http_dir / "registry.yaml").write_text(
        f"""\
packages:
  - type: http
    repo_owner: acme
    repo_name: htool
    description: HTTP tool discovered from GitHub tag
    url: {h_base}/htool_{{{{trimV .Version}}}}_{{{{.OS}}}}_{{{{.Arch}}}}.zip
    supported_envs:
      - linux/amd64
    checksum:
      type: http
      url: {h_base}/htool_{{{{trimV .Version}}}}_SHA256SUMS
      algorithm: sha256
""",
        encoding="utf-8",
    )
    h_zip = _zip({"htool": b"#!/bin/sh\necho htool\n"})
    h_sha = hashlib.sha256(h_zip).hexdigest()
    h_url = "https://dl.acme.test/htool/2.5.0/htool_2.5.0_linux_amd64.zip"
    h_sums = "https://dl.acme.test/htool/2.5.0/htool_2.5.0_SHA256SUMS"
    h_blobs = {
        h_url: h_zip,
        h_sums: f"{h_sha}  htool_2.5.0_linux_amd64.zip\n".encode(),
    }
    h_conv = _convert.convert_tool(
        "htool",
        _convert.parse_backend("aqua:acme/htool", tool="htool"),
        aqua_dir=aqua_dir,
        store=store,
        fetch=lambda u: h_blobs[u],
        latest_release=lambda forge, repo: ("2.5.0", "v2.5.0", "2026-12-02"),
        now=NOW,
    )
    assert h_conv.version == "2.5.0"
    assert h_conv.verify_method == "checksum"
    assert (
        h_conv.record.verify["url"]
        == "https://dl.acme.test/htool/{version}/htool_{version}_SHA256SUMS"
    )

    # 3. Top-level version_constraint: "false" with asset folds catch-all override,
    #    and SHA-512 BSD checksum manifests verify upstream SHA-512 while publishing
    #    the verified SHA-256 digest for clients (yq pattern).
    sha512_dir = aqua_dir / "pkgs" / "acme" / "sha512tool"
    sha512_dir.mkdir(parents=True)
    (sha512_dir / "registry.yaml").write_text(
        """\
packages:
  - type: github_release
    repo_owner: acme
    repo_name: sha512tool
    description: SHA-512 verified tool
    asset: sha512tool_{{.OS}}_{{.Arch}}
    format: raw
    supported_envs:
      - linux/amd64
    version_constraint: "false"
    version_overrides:
      - version_constraint: "true"
        checksum:
          type: github_release
          asset: checksums-bsd
          algorithm: sha512
""",
        encoding="utf-8",
    )
    loaded = _convert.load_aqua_package("acme/sha512tool", aqua_dir=aqua_dir)
    assert _convert._aqua_verify_rule(loaded) == {
        "method": "checksum",
        "algorithm": "sha512",
        "file": "checksums-bsd",
    }
    raw_bin = b"#!/bin/sh\necho yq\n"
    raw_sha256 = hashlib.sha256(raw_bin).hexdigest()
    raw_sha512 = hashlib.sha512(raw_bin).hexdigest()
    bin_url = (
        "https://github.com/acme/sha512tool/releases/download/"
        "v1.0.0/sha512tool_linux_amd64"
    )
    bsd_url = (
        "https://github.com/acme/sha512tool/releases/download/v1.0.0/checksums-bsd"
    )
    s_blobs = {
        bin_url: raw_bin,
        bsd_url: f"SHA512 (sha512tool_linux_amd64) = {raw_sha512}\n".encode(),
    }
    s_conv = _convert.convert_tool(
        "sha512tool",
        _convert.parse_backend("aqua:acme/sha512tool", tool="sha512tool"),
        aqua_dir=aqua_dir,
        store=store,
        fetch=lambda u: s_blobs[u],
        latest_release=lambda forge, repo: ("1.0.0", "v1.0.0", "2026-12-03"),
        assets_for=lambda forge, repo, tag: [
            ("sha512tool_linux_amd64", bin_url),
            ("checksums-bsd", bsd_url),
        ],
        now=NOW,
    )
    assert s_conv.verify_method == "checksum"
    assert s_conv.record.verify["algorithm"] == "sha512"
    delta = s_conv.record.delta_for("1.0.0")
    assert delta.artifacts["linux-x64"].sha256 == raw_sha256
    assert delta.provenance["hosts"]["linux-x64"]["algorithm"] == "sha512"
    assert delta.provenance["hosts"]["linux-x64"]["sha512"] == raw_sha512
    assert delta.provenance["hosts"]["linux-x64"]["sha256"] == raw_sha256


def test_archive_members_preserve_dotfiles_and_strip_dot_slash() -> None:
    """Archive member normalisation keeps leading `.` while stripping leading `./`."""
    zip_blob = _zip(
        {
            ".coveragerc": b"[run]\n",
            "./.gitignore": b"*.pyc\n",
            ".github/workflows/ci.yml": b"name: ci\n",
            "./packages/foo": b"bin",
            "././packages/bar": b"bin",
        }
    )
    zip_res = _convert._archive_members(zip_blob, "demo.zip", "zip")
    assert zip_res is not None
    zip_members, _ = zip_res
    expected = [
        ".coveragerc",
        ".github/workflows/ci.yml",
        ".gitignore",
        "packages/bar",
        "packages/foo",
    ]
    assert sorted(zip_members) == expected

    tar_blob = _targz(
        {
            ".coveragerc": (b"[run]\n", 0o644),
            "./.gitignore": (b"*.pyc\n", 0o644),
            ".github/workflows/ci.yml": (b"name: ci\n", 0o644),
            "./packages/foo": (b"#!/bin/sh\n", 0o755),
            "././packages/bar": (b"#!/bin/sh\n", 0o755),
        }
    )
    tar_res = _convert._archive_members(tar_blob, "demo.tar.gz", "tar")
    assert tar_res is not None
    tar_members, _ = tar_res
    assert sorted(tar_members) == expected
    assert _convert._normalize_relpath("/.coveragerc") == ".coveragerc"
    assert _convert._normalize_relpath(".\\packages\\foo") == "packages/foo"
    assert _convert._normalize_relpath(".") == ""
