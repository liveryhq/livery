"""Registry-side vendor verification, upstream polling, surface parsers, and audit."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from livery.toolroom import (
    KEYS_FILE,
    POINTER,
    Artifact,
    Catalogue,
    DelegatedKey,
    Home,
    Layout,
    Record,
    RecordDelta,
    RecordError,
    Store,
    Surface,
    ed25519_public_key,
    ed25519_sign,
    generate_keypair,
    sign_document,
    sign_keys_document,
    verify_pointer,
)
from livery.toolroom_registry import (
    _artifacts,
    _drivers,
    _ingest,
    _tasks,
    _verify,
)
from toolroom_registry_readings import reading, tools_run

NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)


def _zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _minisign_pack(
    seed: bytes, data: bytes, *, prehashed: bool = True
) -> tuple[str, str]:
    """Create a real minisign public key (`RW...`) and `.minisig` signature."""
    keyid = b"\x01\x02\x03\x04\x05\x06\x07\x08"
    pub32 = ed25519_public_key(seed)
    pub_b64 = base64.b64encode(b"Ed" + keyid + pub32).decode("ascii")
    if prehashed:
        alg = b"ED"
        payload = hashlib.blake2b(data, digest_size=64).digest()
    else:
        alg = b"Ed"
        payload = data
    sig64 = ed25519_sign(seed, payload)
    sig_b64 = base64.b64encode(alg + keyid + sig64).decode("ascii")
    sig_text = (
        "untrusted comment: signature from test\n"
        f"{sig_b64}\n"
        "trusted comment: timestamp:1700000000\n"
        + base64.b64encode(b"\x00" * 64).decode("ascii")
        + "\n"
    )
    return pub_b64, sig_text


# --- _verify.py unit tests -----------------------------------------------------


def test_verify_checksum_minisign_attestation_cosign_and_pin_on_first_sight() -> None:
    payload = b"hello release artifact"
    sha = hashlib.sha256(payload).hexdigest()
    url = "https://vendor.example/releases/v1.0.0/demo-linux-x64.zip"
    asset = "demo-linux-x64.zip"

    # 1. pin-on-first-sight (explicit and empty rule default)
    res_tofu = _verify.verify_artifact(
        payload, url=url, asset_name=asset, rule={}, now=NOW
    )
    assert res_tofu.passed and res_tofu.method == "pin-on-first-sight"
    assert res_tofu.provenance["verified-at"] == "2026-06-15T12:00:00Z"

    # 2. checksum (GNU format, BSD format, bare hex, mismatch, missing)
    manifest = f"{sha}  {asset}\n".encode()
    res_chk = _verify.verify_artifact(
        payload,
        url=url,
        asset_name=asset,
        rule={"method": "checksum", "file": "SHA256SUMS"},
        release_assets=[("SHA256SUMS", "https://vendor.example/SHA256SUMS")],
        fetch=lambda u: manifest,
        now=NOW,
    )
    assert res_chk.passed and res_chk.provenance["method"] == "checksum"
    assert _verify.parse_checksum_manifest(f"SHA256 ({asset}) = {sha}\n", asset) == sha
    assert _verify.parse_checksum_manifest(f"{sha}\n", asset) == sha

    bad_chk = _verify.verify_artifact(
        payload,
        url=url,
        asset_name=asset,
        rule={"method": "checksum", "url": "{url}.sha256"},
        fetch=lambda u: ("0" * 64 + f"  {asset}\n").encode(),
        now=NOW,
    )
    assert not bad_chk.passed and "checksum mismatch" in bad_chk.detail

    # 3. minisign (prehashed ED + legacy Ed + tampered + wrong key)
    seed, pub_ed25519 = generate_keypair()
    ms_pub, ms_sig_ed = _minisign_pack(seed, payload, prehashed=True)
    res_ms = _verify.verify_artifact(
        payload,
        url=url,
        asset_name=asset,
        rule={"method": "minisign", "public_key": ms_pub},
        release_assets=[(asset + ".minisig", url + ".minisig")],
        fetch=lambda u: ms_sig_ed.encode("utf-8"),
        now=NOW,
    )
    assert res_ms.passed and res_ms.provenance["method"] == "minisign"

    _, ms_sig_legacy = _minisign_pack(seed, payload, prehashed=False)
    ok_legacy, _ = _verify.verify_minisign_bytes(payload, ms_sig_legacy, pub_ed25519)
    assert ok_legacy
    bad_ms, detail = _verify.verify_minisign_bytes(b"tampered", ms_sig_ed, ms_pub)
    assert not bad_ms and "verification failed" in detail

    # 4. attestation always runs gh attestation verify (never accepts unsigned DSSE)
    unsigned_statement = {
        "subject": [{"name": asset, "digest": {"sha256": sha}}],
        "predicate": {"buildDefinition": {"repo": "acme/demo"}},
    }
    unsigned_bundle = json.dumps(
        {
            "dsseEnvelope": {
                "payload": base64.b64encode(
                    json.dumps(unsigned_statement).encode()
                ).decode(),
                "signatures": [],
            }
        }
    ).encode()
    seen_cmd: list[list[str]] = []

    def fail_unsigned_runner(argv: Any, cwd: Path) -> tuple[int, str]:
        seen_cmd.append(list(argv))
        return 1, "failed to verify attestation: no valid signatures in bundle"

    refused_att = _verify.verify_artifact(
        payload,
        url=url,
        asset_name=asset,
        rule={"method": "attestation", "repo": "acme/demo"},
        release_assets=[(asset + ".sigstore.json", url + ".sigstore.json")],
        fetch=lambda u: unsigned_bundle,
        runner=fail_unsigned_runner,
        now=NOW,
    )
    assert not refused_att.passed
    assert "gh attestation verify failed" in refused_att.detail
    assert seen_cmd[-1][:3] == ["gh", "attestation", "verify"]
    assert "--repo" in seen_cmd[-1] and "acme/demo" in seen_cmd[-1]
    assert "--bundle" in seen_cmd[-1]

    # Passing gh attestation verify with --bundle and --signer-workflow
    seen_cmd.clear()

    def ok_runner(argv: Any, cwd: Path) -> tuple[int, str]:
        seen_cmd.append(list(argv))
        return 0, "Verified"

    res_gh_bundle = _verify.verify_artifact(
        payload,
        url=url,
        asset_name=asset,
        rule={
            "method": "attestation",
            "repo": "acme/demo",
            "signer_workflow": "acme/demo/.github/workflows/release.yml",
        },
        release_assets=[(asset + ".sigstore.json", url + ".sigstore.json")],
        fetch=lambda u: unsigned_bundle,
        runner=ok_runner,
        now=NOW,
    )
    assert res_gh_bundle.passed
    assert res_gh_bundle.provenance["repo"] == "acme/demo"
    assert res_gh_bundle.provenance["bundle-url"] == url + ".sigstore.json"
    assert (
        res_gh_bundle.provenance["signer-workflow"]
        == "acme/demo/.github/workflows/release.yml"
    )
    assert "--bundle" in seen_cmd[0]
    wf_idx = seen_cmd[0].index("--signer-workflow")
    assert seen_cmd[0][wf_idx + 1] == "acme/demo/.github/workflows/release.yml"

    # Without companion bundle, gh attestation verify still runs with --signer-workflow
    seen_cmd.clear()
    res_gh = _verify.verify_artifact(
        payload,
        url=url,
        asset_name=asset,
        rule={
            "method": "attestation",
            "repo": "acme/demo",
            "signer-workflow": "acme/demo/.github/workflows/build.yml",
        },
        runner=ok_runner,
        now=NOW,
    )
    assert res_gh.passed and seen_cmd[0][:3] == ["gh", "attestation", "verify"]
    assert "--bundle" not in seen_cmd[0]
    wf_idx2 = seen_cmd[0].index("--signer-workflow")
    assert seen_cmd[0][wf_idx2 + 1] == "acme/demo/.github/workflows/build.yml"

    # 5. cosign (subprocess runner seam: pass + fail)
    res_cos = _verify.verify_artifact(
        payload,
        url=url,
        asset_name=asset,
        rule={
            "method": "cosign",
            "identity": "https://github.com/acme/demo/.github/workflows/release.yml@refs/tags/v1.0.0",
            "oidc_issuer": "https://token.actions.githubusercontent.com",
        },
        release_assets=[(asset + ".bundle", url + ".bundle")],
        fetch=lambda u: b"{}",
        runner=ok_runner,
        now=NOW,
    )
    assert res_cos.passed and res_cos.provenance["method"] == "cosign"

    fail_cos = _verify.verify_artifact(
        payload,
        url=url,
        asset_name=asset,
        rule={
            "method": "cosign",
            "identity_regexp": "https://github.com/acme/demo/.*",
            "oidc_issuer": "https://token.actions.githubusercontent.com",
        },
        release_assets=[(asset + ".bundle", url + ".bundle")],
        fetch=lambda u: b"{}",
        runner=lambda argv, cwd: (1, "certificate mismatch"),
        now=NOW,
    )
    assert not fail_cos.passed and "certificate mismatch" in fail_cos.detail


# --- _ingest.py declarative ingestion, upstream polling, parsers, escape hatch -


def test_ingest_release_and_poll_upstream_enforce_pinned_trust_anchors(
    tmp_path: Path,
) -> None:
    """Registry trust pins cannot be weakened; failing releases are omitted."""
    v1_bytes = _zip_bytes({"demo": b"v1"})
    v2_bytes = _zip_bytes({"demo": b"v2"})
    v1_sha = hashlib.sha256(v1_bytes).hexdigest()
    v2_sha = hashlib.sha256(v2_bytes).hexdigest()
    origin = "https://github.com/acme/demo/releases/"
    v1_url = origin + "download/v1.0.0/demo-linux-x64.zip"
    v2_url = origin + "download/v2.0.0/demo-linux-x64.zip"

    pinned = Record(
        "demo",
        description="Demo tool.",
        kind="download",
        hosts=("linux-x64",),
        verify={"method": "checksum", "url": "{url}.sha256"},
        allowed_origins=(origin,),
        layout=Layout(entry_points=("demo",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {"linux-x64": Artifact(v1_url, v1_sha)},
                published_at="2026-01-01T00:00:00Z",
                provenance={"method": "checksum"},
            ),
        ),
    )

    served = {
        v2_url: v2_bytes,
        v2_url + ".sha256": f"{v2_sha}  demo-linux-x64.zip\n".encode(),
    }

    # 1. Declarative download-only release ingestion records published-at & provenance.
    report = _ingest.ingest_release(
        pinned,
        "2.0.0",
        {"linux-x64": ("demo-linux-x64.zip", v2_url)},
        fetch=lambda u: served[u],
        now=NOW,
    )
    assert report.passed and report.admitted == ("2.0.0",)
    d2 = report.record.delta_for("2.0.0")
    assert d2.surface is None  # download-only
    assert d2.published_at == "2026-06-15T12:00:00Z"
    assert d2.provenance["method"] == "checksum"

    # 2. Outside allowed-origins is refused before any download.
    bad_origin = _ingest.ingest_release(
        pinned,
        "2.0.0",
        {"linux-x64": ("demo.zip", "https://evil.example/demo.zip")},
        fetch=lambda u: (_ for _ in ()).throw(AssertionError("should not download")),
        now=NOW,
    )
    assert (
        not bad_origin.passed
        and "outside pinned allowed-origins" in bad_origin.rejected[0].reason
    )
    assert "2.0.0" not in bad_origin.record.versions

    # 3. Upstream-maintained record polling enforces pinned verify & allowed-origins
    #    even if upstream tries to weaken verify or mutate 1.0.0's digest.
    upstream_lines = [
        {
            "name": "demo",
            "description": "Demo tool.",
            "kind": "download",
            "hosts": ["linux-x64"],
            # Upstream attempts to weaken verify and widen origins — ignored!
            "verify": {"method": "pin-on-first-sight"},
            "allowed-origins": [origin, "https://evil.example/"],
            "layout": {"entry_points": ["demo"], "paths": ["."]},
        },
        # Attempt to mutate published 1.0.0 digest -> refused.
        {
            "version": "1.0.0",
            "date": "2026-01-01",
            "artifacts": {"linux-x64": {"url": v1_url, "sha256": "f" * 64}},
        },
        # Valid 2.0.0 matching pinned checksum & origin -> admitted.
        {
            "version": "2.0.0",
            "date": "2026-06-15",
            "artifacts": {"linux-x64": {"url": v2_url, "sha256": v2_sha}},
        },
        # 3.0.0 pointing to evil origin -> refused.
        {
            "version": "3.0.0",
            "date": "2026-06-16",
            "artifacts": {
                "linux-x64": {"url": "https://evil.example/v3.zip", "sha256": v2_sha}
            },
        },
    ]
    raw_upstream = (
        "\n".join(json.dumps(line) for line in upstream_lines) + "\n"
    ).encode()
    polled = _ingest.poll_upstream(
        pinned, raw_upstream, fetch=lambda u: served[u], now=NOW
    )
    assert polled.admitted == ("2.0.0",)
    assert len(polled.rejected) == 2
    assert any(
        r.version == "1.0.0" and "mutation refused" in r.reason for r in polled.rejected
    )
    assert any(
        r.version == "3.0.0" and "allowed-origins" in r.reason for r in polled.rejected
    )
    assert polled.record.versions == ("1.0.0", "2.0.0")
    assert polled.record.verify == pinned.verify
    assert polled.record.allowed_origins == pinned.allowed_origins

    # 4. Strict size limit rejects oversized untrusted upstream records before parsing.
    with pytest.raises(_ingest.UpstreamRecordError, match="exceeding limit"):
        _ingest.parse_upstream_record(
            b"x" * (_ingest.MAX_UPSTREAM_RECORD_BYTES + 1), name="demo"
        )


def test_extensible_surface_parsers_and_declarative_surface_escape_hatch(
    tmp_path: Path,
) -> None:
    """Contributors can register custom parsers or supply declarative surface JSON."""
    assert "standard" in _ingest.registered_surface_parsers()
    std_surf = _ingest.get_surface_parser("standard")(
        "demo", "1.0.0", "Demo CLI.\n\nOptions:\n  --verbose  Verbose output\n"
    )
    std_root = std_surf.verbs[""]
    assert std_root is not None and "verbose" in std_root["options"]

    # Register a custom non-standard option grammar parser (e.g. slash flags `/quiet`).
    def slash_parser(tool: str, version: str, help_text: str) -> Surface:
        _ = (tool, version)
        opts = {}
        for line in help_text.splitlines():
            if line.strip().startswith("/"):
                flag = line.strip().split()[0]
                opts[flag.lstrip("/")] = {
                    "flags": [flag],
                    "negation": "",
                    "help": line.strip(),
                    "type": "bool",
                    "default": False,
                    "choices": [],
                }
        return Surface(
            platforms=("Windows",),
            extractor=1,
            help="Slash tool.",
            verbs={
                "": {
                    "help": "",
                    "wraps": False,
                    "positional": "any",
                    "lead": "",
                    "options": opts,
                }
            },
        )

    _ingest.register_surface_parser("slash-test", slash_parser)
    parsed = _ingest.get_surface_parser("slash-test")(
        "slash", "1.0", "/quiet  Be quiet\n"
    )
    parsed_root = parsed.verbs[""]
    assert parsed_root is not None and "quiet" in parsed_root["options"]

    # Declarative hand-authored surface JSON file (escape hatch: zero parser code).
    surface_file = tmp_path / "demo.surface.json"
    surface_file.write_text(
        json.dumps(
            {
                "platforms": ["Linux", "macOS"],
                "extractor": 1,
                "help": "Hand-authored surface.",
                "verbs": {
                    "": {
                        "help": "",
                        "wraps": False,
                        "positional": "any",
                        "lead": "",
                        "options": {
                            "json": {
                                "flags": ["--json"],
                                "negation": "",
                                "help": "Emit JSON.",
                                "type": "bool",
                                "default": False,
                                "choices": [],
                            }
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    decl = _ingest.load_declarative_surface(surface_file)
    sha = hashlib.sha256(b"demo").hexdigest()
    rec = Record(
        "demo",
        kind="download",
        hosts=("linux-x64",),
        layout=Layout(entry_points=("demo",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {"linux-x64": Artifact("https://x/demo.zip", sha)},
            ),
        ),
    )
    attached = _ingest.attach_declarative_surface(rec, "1.0.0", decl)
    assert attached.delta_for("1.0.0").surface is not None
    with pytest.raises(RecordError, match="invalid declarative surface"):
        _ingest.load_declarative_surface(tmp_path / "missing.json")


# --- End-to-end fixture acceptance tests (gather -> assemble -> index.build) ---


def test_fake_vendor_gather_verify_assemble_and_index_build_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fake vendor: valid release publishes; tampered release is omitted."""
    from livery.toolroom_registry import _provision, _toolfetch

    records_dir = tmp_path / "records"
    index_dir = tmp_path / "index"
    home_dir = tmp_path / "bench-home"
    origin = "https://vendor.example/demo/"

    v1_zip = _zip_bytes({"demo": b"#!/bin/sh\necho 1.0.0\n"})
    v2_zip = _zip_bytes({"demo": b"#!/bin/sh\necho 2.0.0\n"})
    v3_zip = _zip_bytes({"demo": b"#!/bin/sh\necho 3.0.0-tampered\n"})
    v1_sha = hashlib.sha256(v1_zip).hexdigest()
    v2_sha = hashlib.sha256(v2_zip).hexdigest()

    seed_surface = Surface(
        ("Linux",),
        1,
        "Demo vendor tool.",
        reading("quiet")["verbs"],
    )
    base_record = Record(
        "demo",
        description="Demo vendor tool.",
        kind="download",
        hosts=("linux-x64",),
        verify={"method": "checksum", "url": "{url}.sha256"},
        allowed_origins=(origin,),
        layout=Layout(entry_points=("demo",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {"linux-x64": Artifact(origin + "v1.0.0/demo-linux-x64.zip", v1_sha)},
                surface=seed_surface,
                published_at="2026-01-01T00:00:00Z",
                provenance={"method": "checksum"},
            ),
        ),
    )
    base_record.save(records_dir)

    fake_driver = _drivers.Driver(
        name="demo",
        provision=_drivers.Provision(kind="github", repo="acme/demo"),
    )
    monkeypatch.setattr(_tasks, "_RECORDS", records_dir)
    monkeypatch.setattr(
        _tasks, "_bench_store", lambda: Store(Home(home_dir), host="linux-x64")
    )
    monkeypatch.setattr(_drivers, "DRIVERS", (fake_driver,))
    monkeypatch.setattr(
        _drivers, "find", lambda key: fake_driver if key == "demo" else None
    )

    v2_url = origin + "v2.0.0/demo-linux-x86_64.zip"
    v3_url = origin + "v3.0.0/demo-linux-x86_64.zip"
    vendor_files = {
        v2_url: v2_zip,
        v2_url + ".sha256": f"{v2_sha}  demo-linux-x86_64.zip\n".encode(),
        v3_url: v3_zip,
        # Tampered / mismatched vendor checksum for v3.0.0:
        v3_url + ".sha256": ("0" * 64 + "  demo-linux-x86_64.zip\n").encode(),
    }

    def fake_assets_for(forge: str, repo: str, tag: str) -> list[tuple[str, str]]:
        _ = (forge, repo)
        if tag in ("v2.0.0", "2.0.0"):
            return [("demo-linux-x86_64.zip", v2_url)]
        if tag in ("v3.0.0", "3.0.0"):
            return [("demo-linux-x86_64.zip", v3_url)]
        raise _provision.ProvisionError(f"no release {tag}")

    monkeypatch.setattr(_provision, "assets_for", fake_assets_for)
    monkeypatch.setattr(_artifacts, "_fetch", lambda u: vendor_files[u])

    # 1. Fake gather discovers 2.0.0 (valid) and 3.0.0 (fails checksum).
    monkeypatch.setattr(
        _tasks,
        "_work_to_do",
        lambda only, count, fetch: (
            [
                (fake_driver, _toolfetch.Release("2.0.0", "2026-06-15", "v2.0.0")),
                (fake_driver, _toolfetch.Release("3.0.0", "2026-06-16", "v3.0.0")),
            ],
            [],
            {},
        ),
    )
    monkeypatch.setattr(
        _tasks,
        "_gather",
        lambda work, scratch: {
            "demo": {
                "2.0.0": reading("quiet", "verbose"),
                "3.0.0": reading("quiet", "verbose", "evil"),
            }
        },
    )
    obs_file = tmp_path / "obs.json"
    g_res = tools_run(["gather", f"--out={obs_file}"])
    assert g_res.ok, g_res.stderr
    assert obs_file.is_file()

    # 2. Assemble verifies 2.0.0 (admits it) and refuses 3.0.0 (drops & omits it!).
    a_res = tools_run(["assemble", str(obs_file), "--no-changelog"])
    assert a_res.ok, a_res.stderr
    refreshed = a_res.results[0].returned
    assert refreshed.read == {"demo": ["2.0.0"]}
    assert "demo" in refreshed.rejected
    assert any(
        "3.0.0" in line and "checksum mismatch" in line
        for line in refreshed.rejected["demo"]
    )
    assert refreshed.ingest_ok is False

    # 3. Index build publishes 2.0.0 with provenance and omits 3.0.0 completely!
    b_res = tools_run(["index.build", f"--into={index_dir}"])
    assert b_res.ok, b_res.stderr
    cat = Catalogue.of_index(str(index_dir), home=Home(tmp_path / "consumer-home"))
    listed = cat.listed("demo")
    assert listed.versions == ("1.0.0", "2.0.0")
    assert "3.0.0" not in listed.versions
    assert listed.provenance["2.0.0"]["method"] == "checksum"
    assert listed.published_at["2.0.0"].endswith("Z")

    # 4. fm toolroom.audit --supply-chain reports verification methods.
    audit_res = tools_run(["audit", "--supply-chain"])
    assert audit_res.ok, audit_res.stderr
    assert audit_res.results[0].returned["tools"]["demo"]["verify"] == "checksum"

    # 5. Retired `toolroom.index.sign` verb is gone; Tier 1 signing verifies cleanly.
    assert not tools_run(["index.sign", str(index_dir)]).ok
    root_seed, root_pub = generate_keypair()
    ci_seed, ci_pub = generate_keypair()
    from livery.toolroom import (
        SSHSIG_POINTER_NAMESPACE,
        decode_envelope,
        decode_pointer_payload,
        encode_pointer_payload,
    )

    keys_doc = sign_keys_document(
        root_seed, [DelegatedKey(ci_pub, expires="2099-01-01T00:00:00Z")]
    )
    (index_dir / KEYS_FILE).write_bytes(keys_doc)
    raw_ptr = (index_dir / POINTER).read_bytes()
    payload_bytes, _sigs = decode_envelope(raw_ptr, where=POINTER)
    pointer = decode_pointer_payload(payload_bytes, where=POINTER)
    unsigned_payload = encode_pointer_payload(
        tools=pointer["tools"],
        version=int(pointer.get("version") or 1),
        expires="2099-01-01T00:00:00Z",
    )
    signed = sign_document(
        unsigned_payload, ci_seed, namespace=SSHSIG_POINTER_NAMESPACE
    )
    verify_pointer(signed, root_pub, keys_doc=keys_doc)
    (index_dir / POINTER).write_bytes(signed)
    verified_cat = Catalogue.of_index(
        str(index_dir), home=Home(tmp_path / "verified-home"), index_key=root_pub
    )
    assert verified_cat.listed("demo").versions == ("1.0.0", "2.0.0")


def test_verify_and_ingest_refusal_branches(tmp_path: Path) -> None:
    """Refusal paths across _verify and _ingest name the exact fault."""
    payload = b"artifact"
    sha = hashlib.sha256(payload).hexdigest()
    url = "https://vendor.example/a.zip"

    # _verify refusal branches
    assert not _verify.verify_artifact(
        payload, url=url, asset_name="a.zip", rule={"method": "pgp"}
    ).passed
    assert not _verify.verify_artifact(
        payload, url=url, asset_name="a.zip", rule={"method": "checksum"}
    ).passed
    assert not _verify.verify_artifact(
        payload,
        url=url,
        asset_name="a.zip",
        rule={"method": "checksum", "url": "{url}.sha"},
        fetch=lambda u: (_ for _ in ()).throw(OSError("down")),
    ).passed
    assert not _verify.verify_artifact(
        payload,
        url=url,
        asset_name="a.zip",
        rule={"method": "checksum", "url": "{url}.sha"},
        fetch=lambda u: b"# comment\n" + b"0" * 64 + b"  other.zip\n",
    ).passed
    assert _verify.parse_checksum_manifest("# header\nbadline\n", "a.zip") is None

    # minisign refusal branches
    assert not _verify.verify_artifact(
        payload, url=url, asset_name="a.zip", rule={"method": "minisign"}
    ).passed
    assert not _verify.verify_artifact(
        payload,
        url=url,
        asset_name="a.zip",
        rule={"method": "minisign", "public_key": "x"},
    ).passed
    assert not _verify.verify_artifact(
        payload,
        url=url,
        asset_name="a.zip",
        rule={"method": "minisign", "public_key": "x", "sig_url": "{url}.minisig"},
        fetch=lambda u: (_ for _ in ()).throw(OSError("down")),
    ).passed
    assert not _verify.verify_minisign_bytes(payload, "bad", "!!!")[0]
    assert not _verify.verify_minisign_bytes(
        payload, "bad", base64.b64encode(b"short").decode()
    )[0]
    seed, _ = generate_keypair()
    ms_pub, _ = _minisign_pack(seed, payload)
    assert not _verify.verify_minisign_bytes(payload, "no-header\n", ms_pub)[0]
    assert not _verify.verify_minisign_bytes(
        payload, "untrusted comment: x\n!!!\n", ms_pub
    )[0]
    assert not _verify.verify_minisign_bytes(
        payload,
        "untrusted comment: x\n" + base64.b64encode(b"short").decode() + "\n",
        ms_pub,
    )[0]
    wrong_kid = base64.b64encode(b"ED" + b"\xff" * 8 + b"\x00" * 64).decode()
    assert not _verify.verify_minisign_bytes(
        payload, f"untrusted comment: x\n{wrong_kid}\n", ms_pub
    )[0]
    bad_alg = base64.b64encode(
        b"XX" + b"\x01\x02\x03\x04\x05\x06\x07\x08" + b"\x00" * 64
    ).decode()
    assert not _verify.verify_minisign_bytes(
        payload, f"untrusted comment: x\n{bad_alg}\n", ms_pub
    )[0]

    # attestation & cosign refusal branches
    assert not _verify.verify_artifact(
        payload, url=url, asset_name="a.zip", rule={"method": "attestation"}
    ).passed
    assert not _verify.verify_artifact(
        payload,
        url=url,
        asset_name="a.zip",
        rule={"method": "attestation", "repo": "acme/a", "bundle_url": "{url}.json"},
        fetch=lambda u: (_ for _ in ()).throw(OSError("down")),
    ).passed

    def _bundle_fetcher(blob: bytes) -> Any:
        return lambda u: blob

    # Malformed or unsigned companion bundle is still passed to gh and refused.
    assert not _verify.verify_artifact(
        payload,
        url=url,
        asset_name="a.zip",
        rule={
            "method": "attestation",
            "repo": "acme/a",
            "bundle_url": "{url}.json",
        },
        fetch=_bundle_fetcher(b"{bad"),
        runner=lambda argv, cwd: (1, "invalid bundle"),
    ).passed
    assert not _verify.verify_artifact(
        payload,
        url=url,
        asset_name="a.zip",
        rule={"method": "attestation", "repo": "acme/a"},
        runner=lambda argv, cwd: (1, "not found"),
    ).passed
    assert not _verify.verify_artifact(
        payload, url=url, asset_name="a.zip", rule={"method": "cosign"}
    ).passed
    assert not _verify.verify_artifact(
        payload,
        url=url,
        asset_name="a.zip",
        rule={"method": "cosign", "identity": "id", "oidc_issuer": "iss"},
    ).passed
    assert not _verify.verify_artifact(
        payload,
        url=url,
        asset_name="a.zip",
        rule={
            "method": "cosign",
            "identity": "id",
            "oidc_issuer": "iss",
            "bundle_url": "{url}.b",
        },
        fetch=lambda u: (_ for _ in ()).throw(OSError("down")),
    ).passed

    # _ingest upstream parser & declarative surface refusals
    with pytest.raises(_ingest.UpstreamRecordError, match="not UTF-8"):
        _ingest.parse_upstream_record(b"\xff\xfe", name="demo")
    with pytest.raises(_ingest.UpstreamRecordError, match="exceeding limit"):
        _ingest.parse_upstream_record(
            b"{}\n" * (_ingest.MAX_UPSTREAM_LINES + 1), name="demo"
        )
    with pytest.raises(_ingest.UpstreamRecordError, match="expected 'demo'"):
        _ingest.parse_upstream_record(b'{"name": "other", "hosts": []}\n', name="demo")

    pinned = Record(
        "demo",
        kind="download",
        hosts=("linux-x64",),
        verify={"method": "checksum", "url": "{url}.sha256"},
        layout=Layout(entry_points=("demo",), paths=(".",)),
        deltas=(
            RecordDelta(1, "1.0.0", "2026-01-01", {"linux-x64": Artifact(url, sha)}),
        ),
    )
    assert not _ingest.ingest_release(
        pinned, "1.0.0", {"linux-x64": ("a.zip", url)}
    ).passed
    assert not _ingest.ingest_release(pinned, "2.0.0", {}).passed
    assert not _ingest.ingest_release(
        pinned,
        "2.0.0",
        {"linux-x64": ("a.zip", url)},
        fetch=lambda u: (_ for _ in ()).throw(OSError("net")),
    ).passed
    assert not _ingest.ingest_release(
        pinned,
        "2.0.0",
        {"linux-x64": ("a.zip", url)},
        fetch=lambda u: payload if u == url else b"0" * 64,
    ).passed

    # poll_upstream SHA mismatch and verify failure
    up_bad = (
        json.dumps(
            {
                "name": "demo",
                "kind": "download",
                "hosts": ["linux-x64"],
                "layout": {"entry_points": ["demo"], "paths": ["."]},
            }
        )
        + "\n"
        + json.dumps(
            {
                "version": "2.0.0",
                "date": "2026-02-01",
                "artifacts": {"linux-x64": {"url": url, "sha256": "1" * 64}},
            }
        )
        + "\n"
        + json.dumps(
            {
                "version": "3.0.0",
                "date": "2026-03-01",
                "artifacts": {"linux-x64": {"url": url, "sha256": sha}},
            }
        )
        + "\n"
    ).encode()
    res_up = _ingest.poll_upstream(
        pinned, up_bad, fetch=lambda u: payload if u == url else b"0" * 64, now=NOW
    )
    assert len(res_up.rejected) == 2

    # Parser registry & declarative surface validation errors
    with pytest.raises(ValueError, match="non-empty"):
        _ingest.register_surface_parser(
            "", lambda t, v, h: Surface(("Linux",), 1, "", {})
        )
    with pytest.raises(KeyError, match="unknown surface parser"):
        _ingest.get_surface_parser("nope-parser")
    for bad_surf in (
        {"platforms": "Linux"},
        {"platforms": ["Linux"], "extractor": 0},
        {"platforms": ["Linux"], "extractor": 1, "help": 123},
        {"platforms": ["Linux"], "extractor": 1, "verbs": []},
        {"platforms": ["Linux"], "extractor": 1, "absent": []},
    ):
        with pytest.raises(RecordError):
            _ingest.load_declarative_surface(bad_surf)


def test_version_placeholder_renders_across_verify_artifacts_and_ingest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rules containing `{version}` render properly in verify, artifacts, and ingest."""
    from livery.toolroom_registry import _provision

    payload = _zip_bytes({"demo": b"#!/bin/sh\necho 2.3.4\n"})
    sha = hashlib.sha256(payload).hexdigest()
    origin = "https://vendor.example/demo/"
    art_url = f"{origin}2.3.4/demo_linux_x86_64.zip"
    sums_url = f"{origin}2.3.4/demo_2.3.4_SHA256SUMS"
    manifest = f"{sha}  demo_linux_x86_64.zip\n".encode()
    served = {art_url: payload, sums_url: manifest}

    # 1. verify_artifact renders {version} for minisign, attestation, cosign too.
    seed, _ = generate_keypair()
    ms_pub, ms_sig = _minisign_pack(seed, payload, prehashed=True)
    ms_url = f"{origin}2.3.4/demo_2.3.4.minisig"
    res_ms = _verify.verify_artifact(
        payload,
        url=art_url,
        asset_name="demo_linux_x86_64.zip",
        rule={
            "method": "minisign",
            "public_key": ms_pub,
            "sig_url": f"{origin}{{version}}/demo_{{version}}.minisig",
        },
        fetch=lambda u: (
            ms_sig.encode() if u == ms_url else (_ for _ in ()).throw(AssertionError(u))
        ),
        version="2.3.4",
        now=NOW,
    )
    assert res_ms.passed and res_ms.provenance["signature-url"] == ms_url

    # 2. _ingest.ingest_release threads version= into verify_artifact.
    pinned = Record(
        "demo",
        kind="download",
        hosts=("linux-x64",),
        verify={
            "method": "checksum",
            "url": f"{origin}{{version}}/demo_{{version}}_SHA256SUMS",
        },
        allowed_origins=(origin,),
        layout=Layout(entry_points=("demo",), paths=(".",)),
    )
    ingested = _ingest.ingest_release(
        pinned,
        "2.3.4",
        {"linux-x64": ("demo_linux_x86_64.zip", art_url)},
        fetch=lambda u: served[u],
        now=NOW,
    )
    assert ingested.passed and ingested.admitted == ("2.3.4",)

    # 3. _ingest.poll_upstream threads delta.version into verify_artifact.
    raw_up = (
        json.dumps(
            {
                "name": "demo",
                "kind": "download",
                "hosts": ["linux-x64"],
                "layout": {"entry_points": ["demo"], "paths": ["."]},
            }
        )
        + "\n"
        + json.dumps(
            {
                "version": "2.3.4",
                "date": "2026-06-15",
                "artifacts": {"linux-x64": {"url": art_url, "sha256": sha}},
            }
        )
        + "\n"
    ).encode()
    polled = _ingest.poll_upstream(pinned, raw_up, fetch=lambda u: served[u], now=NOW)
    assert polled.passed and polled.admitted == ("2.3.4",)

    # 4. _artifacts.record_version threads version= into verify_artifact.
    rec_for_art = Record(
        "demo",
        kind="download",
        hosts=("linux-x64",),
        verify={
            "method": "checksum",
            "url": f"{origin}{{version}}/demo_{{version}}_SHA256SUMS",
        },
        allowed_origins=(origin,),
        layout=Layout(entry_points=("demo",), paths=(".",)),
        deltas=(
            RecordDelta(
                1, "2.3.4", "2026-06-15", surface=Surface(("Linux",), 1, "Demo.")
            ),
        ),
    )
    drv = _drivers.Driver(
        "demo", provision=_drivers.Provision(kind="github", repo="acme/demo")
    )
    monkeypatch.setattr(
        _provision,
        "assets_for",
        lambda forge, repo, tag="": [("demo_linux_x86_64.zip", art_url)],
    )
    monkeypatch.setattr(_artifacts, "_fetch", lambda u: served[u])
    updated, recorded = _artifacts.record_version(
        rec_for_art,
        drv,
        "2.3.4",
        "v2.3.4",
        store=Store(Home(tmp_path / "h"), host="linux-x64"),
        hosts=("linux-x64",),
        now=NOW,
    )
    assert "linux-x64" in recorded.found
    assert updated.delta_for("2.3.4").artifacts["linux-x64"].sha256 == sha
