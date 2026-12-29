"""Golden vectors and format codec tests for strongroom (refusals first)."""

from __future__ import annotations

import hashlib
import importlib
import json
import sys
import types
from pathlib import Path
from typing import Any, Protocol, cast

import pytest

from livery.strongroom import FormatError
from livery.strongroom._formats import (
    _annotation,
    _blake3,
    _chunkers,
    _compression,
    _escape,
    _manifest,
    _midx,
    _pack,
    _policy,
    _prolly,
    _recipe,
    _records,
    _tree,
    _version,
)

VECTORS = Path(__file__).resolve().parents[1] / "spec" / "vectors"

D1 = hashlib.sha256(b"one").digest()
D2 = hashlib.sha256(b"two").digest()
D3 = hashlib.sha256(b"three").digest()
SID = bytes(range(16))


def _load(name: str) -> dict[str, Any]:
    parsed: dict[str, Any] = json.loads((VECTORS / f"{name}.json").read_text("utf-8"))
    return parsed


# 1. Golden vector refusals (run before happy-path cases).


@pytest.mark.parametrize("case", _load("manifest")["refusals"], ids=lambda c: c["name"])
def test_manifest_refusal_vectors(case: dict[str, Any]) -> None:
    with pytest.raises(FormatError) as exc_info:
        _manifest.Manifest.decode(bytes.fromhex(case["hex"]))
    assert exc_info.value.code == case["code"]
    assert str(exc_info.value)


@pytest.mark.parametrize("case", _load("tree")["refusals"], ids=lambda c: c["name"])
def test_tree_refusal_vectors(case: dict[str, Any]) -> None:
    with pytest.raises(FormatError) as exc_info:
        _tree.Tree.decode(bytes.fromhex(case["hex"]))
    assert exc_info.value.code == case["code"]
    assert str(exc_info.value)


@pytest.mark.parametrize("case", _load("prolly")["refusals"], ids=lambda c: c["name"])
def test_prolly_refusal_vectors(case: dict[str, Any]) -> None:
    with pytest.raises(FormatError) as exc_info:
        _prolly.decode_prolly_node(bytes.fromhex(case["hex"]))
    assert exc_info.value.code == case["code"]
    assert str(exc_info.value)


@pytest.mark.parametrize("case", _load("version")["refusals"], ids=lambda c: c["name"])
def test_version_refusal_vectors(case: dict[str, Any]) -> None:
    with pytest.raises(FormatError) as exc_info:
        _version.Version.decode(bytes.fromhex(case["hex"]))
    assert exc_info.value.code == case["code"]
    assert str(exc_info.value)


@pytest.mark.parametrize("case", _load("recipe")["refusals"], ids=lambda c: c["name"])
def test_recipe_refusal_vectors(case: dict[str, Any]) -> None:
    with pytest.raises(FormatError) as exc_info:
        _recipe.Recipe.decode(bytes.fromhex(case["hex"]))
    assert exc_info.value.code == case["code"]
    assert str(exc_info.value)


@pytest.mark.parametrize("case", _load("pack")["refusals"], ids=lambda c: c["name"])
def test_pack_refusal_vectors(case: dict[str, Any]) -> None:
    raw = bytes.fromhex(case["hex"])
    with pytest.raises(FormatError) as exc_info:
        if case["kind"] == "idx":
            _pack.decode_idx(raw)
        else:
            _pack.rebuild_idx_from_pack(raw)
    assert exc_info.value.code == case["code"]
    assert str(exc_info.value)


@pytest.mark.parametrize("case", _load("midx")["refusals"], ids=lambda c: c["name"])
def test_midx_refusal_vectors(case: dict[str, Any]) -> None:
    with pytest.raises(FormatError) as exc_info:
        _midx.decode_midx(bytes.fromhex(case["hex"]))
    assert exc_info.value.code == case["code"]
    assert str(exc_info.value)


@pytest.mark.parametrize(
    "case", _load("annotation")["refusals"], ids=lambda c: c["name"]
)
def test_annotation_refusal_vectors(case: dict[str, Any]) -> None:
    with pytest.raises(FormatError) as exc_info:
        _annotation.Annotation.decode(bytes.fromhex(case["hex"]))
    assert exc_info.value.code == case["code"]
    assert str(exc_info.value)


@pytest.mark.parametrize("case", _load("escape")["refusals"], ids=lambda c: c["name"])
def test_escape_refusal_vectors(case: dict[str, Any]) -> None:
    with pytest.raises(FormatError) as exc_info:
        _escape.unescape_name(case["escaped"])
    assert exc_info.value.code == case["code"]
    assert str(exc_info.value)


@pytest.mark.parametrize(
    "case", _load("escape")["escape_refusals"], ids=lambda c: c["name"]
)
def test_escape_encode_refusal_vectors(case: dict[str, Any]) -> None:
    with pytest.raises(FormatError) as exc_info:
        _escape.escape_name(case["raw"])
    assert exc_info.value.code == case["code"]
    assert str(exc_info.value)


@pytest.mark.parametrize("case", _load("policy")["refusals"], ids=lambda c: c["name"])
def test_policy_refusal_vectors(case: dict[str, Any]) -> None:
    with pytest.raises(FormatError) as exc_info:
        _policy.NamespaceConfig.decode(bytes.fromhex(case["hex"]))
    assert exc_info.value.code == case["code"]
    assert str(exc_info.value)


@pytest.mark.parametrize("case", _load("chunkers")["refusals"], ids=lambda c: c["name"])
def test_chunker_refusal_vectors(case: dict[str, Any]) -> None:
    with pytest.raises(FormatError) as exc_info:
        if case["chunker"] == "fixed":
            _chunkers.fixed_chunks(b"x", chunk_size=case["chunk_size"])
        else:
            _chunkers.fastcdc_chunks(
                b"x",
                min_size=case["min_size"],
                avg_size=case["avg_size"],
                max_size=case["max_size"],
            )
    assert exc_info.value.code == case["code"]
    assert str(exc_info.value)


class _Encodable(Protocol):
    def encode(self) -> bytes: ...


def _decode_record(kind: str, raw: bytes) -> _Encodable:
    if kind == "tombstone":
        return _records.Tombstone.decode(raw)
    if kind == "listing":
        return _records.TierListing.decode(raw)
    if kind == "lease":
        return _records.WriterLease.decode(raw)
    if kind == "pruned":
        return _records.PrunedCut.decode(raw)
    if kind == "view_record":
        return _records.ViewRecord.decode(raw)
    return _records.ViewMarker.decode(raw)


@pytest.mark.parametrize("case", _load("records")["refusals"], ids=lambda c: c["name"])
def test_record_refusal_vectors(case: dict[str, Any]) -> None:
    with pytest.raises(FormatError) as exc_info:
        _decode_record(case["kind"], bytes.fromhex(case["hex"]))
    assert exc_info.value.code == case["code"]
    assert str(exc_info.value)


def test_timestamp_vectors() -> None:
    ts = _load("records")["timestamps"]
    for valid in ts["valid"]:
        assert _records.check_timestamp(valid, where="timestamp") == valid
    for case in ts["refusals"]:
        with pytest.raises(FormatError) as exc_info:
            _records.check_timestamp(case["value"], where="timestamp")
        assert exc_info.value.code == case["code"]
        assert str(exc_info.value)


def test_refs_vectors() -> None:
    doc = _load("refs")
    for case in doc["cases"]:
        ver_b = bytes.fromhex(case["version_hex"])
        head_b = bytes.fromhex(case["head_hex"])
        assert len(head_b) == 32
        assert hashlib.sha256(ver_b).digest() == head_b
        ver = _version.Version.decode(ver_b)
        assert ver.encode() == ver_b
        leaf_b = bytes.fromhex(case["ref_meta_leaf_hex"])
        leaf_d = bytes.fromhex(case["ref_meta_digest_hex"])
        assert hashlib.sha256(leaf_b).digest() == leaf_d
        assert ver.attachments["ref_meta"] == leaf_d
        leaf = _prolly.decode_prolly_node(leaf_b)
        assert leaf.encode() == leaf_b
        assert isinstance(leaf, _prolly.ProllyLeaf)
        assert leaf.schema_id == _prolly.SCHEMA_GENERIC
    for refusal in doc["refusals"]:
        raw = bytes.fromhex(refusal["head_hex"])
        assert len(raw) != 32
        assert refusal["code"] == "invalid_digest"


# 2. Golden vector round-trips.


@pytest.mark.parametrize("case", _load("manifest")["cases"], ids=lambda c: c["name"])
def test_manifest_cases(case: dict[str, Any]) -> None:
    raw = bytes.fromhex(case["hex"])
    manifest = _manifest.Manifest.decode(raw)
    assert manifest.encode() == raw
    assert manifest.algorithm == case["algorithm"]
    assert manifest.layout == case["layout"]
    assert manifest.store_id.hex() == case["store_id"]
    assert manifest.profile == case["profile"]
    assert manifest.effective_profile == (case["profile"] or "portable")


@pytest.mark.parametrize("case", _load("tree")["cases"], ids=lambda c: c["name"])
def test_tree_cases(case: dict[str, Any]) -> None:
    raw = bytes.fromhex(case["hex"])
    tree = _tree.Tree.decode(raw)
    assert tree.encode() == raw
    assert tree.entry_count == case["entry_count"]
    assert tree.byte_total == case["byte_total"]


@pytest.mark.parametrize("case", _load("prolly")["cases"], ids=lambda c: c["name"])
def test_prolly_cases(case: dict[str, Any]) -> None:
    raw = bytes.fromhex(case["hex"])
    node = _prolly.decode_prolly_node(raw)
    assert node.encode() == raw
    assert node.schema_id == case["schema_id"]
    assert node.level == case["level"]


@pytest.mark.parametrize("case", _load("version")["cases"], ids=lambda c: c["name"])
def test_version_cases(case: dict[str, Any]) -> None:
    raw = bytes.fromhex(case["hex"])
    version = _version.Version.decode(raw)
    assert version.encode() == raw


@pytest.mark.parametrize("case", _load("recipe")["cases"], ids=lambda c: c["name"])
def test_recipe_cases(case: dict[str, Any]) -> None:
    raw = bytes.fromhex(case["hex"])
    recipe = _recipe.Recipe.decode(raw)
    assert recipe.encode() == raw
    assert recipe.total_size == case["total_size"]


@pytest.mark.parametrize("case", _load("pack")["cases"], ids=lambda c: c["name"])
def test_pack_cases(case: dict[str, Any]) -> None:
    pack_b = bytes.fromhex(case["pack_hex"])
    idx_b = bytes.fromhex(case["idx_hex"])
    assert _pack.rebuild_idx_from_pack(pack_b) == idx_b
    idx = _pack.decode_idx(idx_b)
    assert idx.pack_digest.hex() == case["pack_digest"]
    assert idx.lookup(bytes(32)) is None
    for hex_d in case["entry_digests"]:
        d = bytes.fromhex(hex_d)
        row = idx.lookup(d)
        assert row is not None
        assert _pack.pack_read_entry(pack_b, row.offset, expected_digest=d, idx=idx)
    assert _pack.crc32c(b"hello world") == case["crc32c_hello"]


@pytest.mark.parametrize("case", _load("midx")["cases"], ids=lambda c: c["name"])
def test_midx_cases(case: dict[str, Any]) -> None:
    raw = bytes.fromhex(case["midx_hex"])
    midx = _midx.decode_midx(raw)
    assert list(midx.pack_names) == case["pack_names"]
    assert [r.digest.hex() for r in midx.iter_entries()] == sorted(case["digests"])
    assert midx.lookup(bytes(32)) is None
    for hex_d in case["digests"]:
        rec = midx.lookup(bytes.fromhex(hex_d))
        assert rec is not None
        assert midx.ordinal(rec.digest) is not None
    vlog = _midx.decode_verified_log(bytes.fromhex(case["verified_log_hex"]))
    assert [[d.hex(), sz, kh] for d, sz, kh in vlog] == case["verified_log"]


@pytest.mark.parametrize("case", _load("annotation")["cases"], ids=lambda c: c["name"])
def test_annotation_cases(case: dict[str, Any]) -> None:
    raw = bytes.fromhex(case["hex"])
    ann = _annotation.Annotation.decode(raw)
    assert ann.encode() == raw
    assert _annotation.resolve_annotation_claims(ann, case["query"]) == case["expected"]


@pytest.mark.parametrize("case", _load("escape")["cases"], ids=lambda c: c["name"])
def test_escape_cases(case: dict[str, Any]) -> None:
    assert _escape.escape_name(case["raw"]) == case["escaped"]
    assert _escape.unescape_name(case["escaped"]) == case["raw"]


def test_escape_sibling_collisions() -> None:
    for case in _load("escape")["sibling_cases"]:
        mapping = _escape.escape_siblings(case["names"])
        assert mapping == case["mapping"]
        folded = [value.casefold() for value in mapping.values()]
        assert len(folded) == len(set(folded))
        for raw, escaped in mapping.items():
            assert _escape.unescape_name(escaped) == raw


@pytest.mark.parametrize("case", _load("policy")["cases"], ids=lambda c: c["name"])
def test_policy_cases(case: dict[str, Any]) -> None:
    raw = bytes.fromhex(case["hex"])
    assert _policy.StoragePolicy.decode(raw).encode() == raw


def test_chunker_cases() -> None:
    doc = _load("chunkers")
    assert doc["gear_table_sha256"] == _chunkers.GEAR_TABLE_SHA256
    sample = bytes((i * 131 + 17) & 0xFF for i in range(100_000))
    for case in doc["cases"]:
        if case["chunker"] == "fixed":
            ranges = _chunkers.fixed_chunks(sample, chunk_size=case["chunk_size"])
        else:
            ranges = _chunkers.fastcdc_chunks(
                sample,
                min_size=case["min_size"],
                avg_size=case["avg_size"],
                max_size=case["max_size"],
            )
        assert [list(r) for r in ranges] == case["ranges"]
        assert sum(size for _, size in ranges) == len(sample)
    assert _chunkers.fixed_chunks(b"") == []
    assert _chunkers.fastcdc_chunks(b"") == []


@pytest.mark.parametrize("case", _load("records")["cases"], ids=lambda c: c["name"])
def test_record_cases(case: dict[str, Any]) -> None:
    raw = bytes.fromhex(case["hex"])
    decoded = _decode_record(case["kind"], raw)
    assert decoded.encode() == raw


# 3. Direct codec branch tests (compression, BLAKE3/Bao, edge cases).


def test_compression_bypass_dict_delta_and_refusals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _compression.clear_caches()
    assert _compression.compress_with_bypass(b"") == (_compression.ENCODING_PLAIN, b"")
    # Incompressible bytes bypass zstd.
    incomp = bytes(hashlib.sha256(i.to_bytes(4, "big")).digest()[0] for i in range(256))
    enc, out = _compression.compress_with_bypass(incomp)
    assert enc == _compression.ENCODING_PLAIN
    assert out == incomp
    # Compressible bytes use zstd.
    comp_in = b"strongroom " * 100
    enc2, out2 = _compression.compress_with_bypass(comp_in)
    assert enc2 == _compression.ENCODING_ZSTD
    assert _compression.decompress_zstd(out2) == comp_in
    assert _compression.decompress_zstd(out2) == comp_in  # cached thread decompressor
    with pytest.raises(FormatError) as exc_info:
        _compression.decompress_zstd(b"not-a-zstd-frame")
    assert exc_info.value.code == "compression_error"
    assert str(exc_info.value)

    # Dictionary training & round-trip.
    samples = [
        f"record-{i}-".encode() + b"payload-value-common-prefix-" * 8 for i in range(20)
    ]
    dict_bytes = _compression.train_dictionary(samples, dict_size=2048)
    dcomp = _compression.compress_zstd_dict(samples[0], dict_bytes)
    assert _compression.decompress_zstd_dict(dcomp, dict_bytes) == samples[0]
    assert (
        _compression.decompress_zstd_dict(dcomp, dict_bytes) == samples[0]
    )  # cache hit
    with pytest.raises(FormatError) as exc_info:
        _compression.decompress_zstd_dict(b"bad", dict_bytes)
    assert exc_info.value.code == "compression_error"
    assert str(exc_info.value)
    with pytest.raises(FormatError) as exc_info:
        _compression.train_dictionary([])
    assert exc_info.value.code == "empty_collection"
    assert str(exc_info.value)
    with pytest.raises(FormatError) as exc_info:
        _compression.train_dictionary(samples, dict_size=0)
    assert exc_info.value.code == "out_of_range"
    assert str(exc_info.value)
    with pytest.raises(FormatError) as exc_info:
        _compression.train_dictionary([b"x"], dict_size=1)
    assert exc_info.value.code == "compression_error"
    assert str(exc_info.value)

    # Raw prefix delta round-trip.
    prefix = b"shared header " * 40
    target = prefix + b"version two tail"
    delta = _compression.compress_zstd_delta(target, prefix)
    assert _compression.decompress_zstd_delta(delta, prefix) == target
    assert _compression.decompress_zstd_delta(delta, prefix) == target  # cache hit
    with pytest.raises(FormatError) as exc_info:
        _compression.decompress_zstd_delta(b"bad", prefix)
    assert exc_info.value.code == "compression_error"
    assert str(exc_info.value)

    _compression.clear_caches()
    _compression.clear_caches()

    # Fallback to backports.zstd when compression.zstd is missing.
    real_import = importlib.import_module
    fake_mod = types.ModuleType("backports.zstd")

    def fake_import(name: str) -> object:
        if name == "compression.zstd":
            raise ModuleNotFoundError(name)
        assert name == "backports.zstd"
        return fake_mod

    monkeypatch.setattr(importlib, "import_module", fake_import)
    assert _compression._import_zstd_module() is fake_mod
    monkeypatch.setattr(importlib, "import_module", real_import)


def test_blake3_pure_native_seam_and_bao_outboards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Official BLAKE3 vectors.
    assert (
        _blake3.blake3_pure(b"").hex()
        == "af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262"
    )
    assert (
        _blake3.blake3_pure(b"abc").hex()
        == "6437b3ac38465133ffb63b75273a8db548c558465d79db03fd359c6cd5bd9d85"
    )
    assert _blake3.compute_digest_bytes(b"a", "sha256") == hashlib.sha256(b"a").digest()
    assert _blake3.compute_digest_bytes(b"abc", "blake3") == _blake3.blake3_digest(
        b"abc"
    )
    with pytest.raises(FormatError) as exc_info:
        _blake3.compute_digest_bytes(b"a", "md5")
    assert exc_info.value.code == "unknown_algorithm"
    assert str(exc_info.value)

    # Exercise native blake3 delegation seam and missing-module fallback.
    fake_blake3 = types.ModuleType("blake3")

    class _FakeHasher:
        def __init__(self, data: bytes = b"") -> None:
            self._data = data

        def digest(self) -> bytes:
            return _blake3.blake3_pure(self._data)

    setattr(fake_blake3, "blake3", _FakeHasher)  # noqa: B010
    monkeypatch.setitem(sys.modules, "blake3", fake_blake3)
    assert _blake3.blake3_digest(b"abc") == _blake3.blake3_pure(b"abc")

    def missing(_name: str) -> object:
        raise ModuleNotFoundError("blake3")

    monkeypatch.setattr(importlib, "import_module", missing)
    assert _blake3._load_native_blake3() is None
    assert _blake3.blake3_digest(b"abc") == _blake3.blake3_pure(b"abc")

    # Bao outboard for empty, single-chunk, and multi-chunk buffers.
    for data in (b"", b"small", bytes(i & 0xFF for i in range(3500))):
        root, ob = _blake3.build_bao_outboard(data)
        assert root == _blake3.blake3_pure(data)
        assert _blake3.verify_bao_slice(root, ob, 0, data)

    big = bytes((i * 7) & 0xFF for i in range(3500))
    root, ob = _blake3.build_bao_outboard(big)
    assert _blake3.verify_bao_slice(root, ob, 1024, big[1024:2048])
    assert _blake3.verify_bao_slice(root, ob, 2048, big[2048:])
    assert not _blake3.verify_bao_slice(root, ob, 1024, b"X" + big[1025:2048])
    bad_ob = ob[:8] + bytes([ob[8] ^ 1]) + ob[9:]
    assert not _blake3.verify_bao_slice(root, bad_ob, 0, big)

    # Bao refusals.
    with pytest.raises(FormatError):
        _blake3.verify_bao_slice(b"short", ob, 0, big)
    with pytest.raises(FormatError):
        _blake3.verify_bao_slice(root, ob + b"\x00", 0, big)
    with pytest.raises(FormatError):
        _blake3.verify_bao_slice(root, ob + bytes(64), 0, big)
    with pytest.raises(FormatError):
        _blake3.verify_bao_slice(root, ob, 5, big[5:1024])
    with pytest.raises(FormatError):
        _blake3.verify_bao_slice(root, ob, 0, big + b"x")
    with pytest.raises(FormatError):
        _blake3.verify_bao_slice(root, ob, 0, big[:500])
    s_root, s_ob = _blake3.build_bao_outboard(b"tiny")
    with pytest.raises(FormatError):
        _blake3.verify_bao_slice(s_root, s_ob, 0, b"")


def test_pack_dict_delta_and_midx_edge_cases() -> None:
    samples = [f"k-{i}-".encode() + b"common-payload-" * 16 for i in range(16)]
    dict_bytes = _compression.train_dictionary(samples, dict_size=2048)
    dict_d = hashlib.sha256(dict_bytes).digest()
    p0 = b"shared prefix text " * 20
    p1 = p0 + b"delta suffix!"
    p0_d = hashlib.sha256(p0).digest()
    p1_d = hashlib.sha256(p1).digest()
    z_raw = b"zippable " * 30
    z_comp = _compression.compress_zstd(z_raw)
    z_d = hashlib.sha256(z_raw).digest()
    s0_comp = _compression.compress_zstd_dict(samples[0], dict_bytes)
    s0_d = hashlib.sha256(samples[0]).digest()
    p1_delta = _compression.compress_zstd_delta(p1, p0)

    # Put dict/delta entries before their references to exercise deferred rebuild.
    pack_b, idx_b, _ = _pack.build_pack_and_idx(
        [
            _pack.PackInputEntry(
                s0_d,
                s0_comp,
                len(samples[0]),
                encoding=_compression.ENCODING_ZSTD_DICT,
                ref_digest=dict_d,
            ),
            _pack.PackInputEntry(
                p1_d,
                p1_delta,
                len(p1),
                encoding=_compression.ENCODING_ZSTD_DELTA,
                ref_digest=p0_d,
            ),
            _pack.PackInputEntry(
                z_d, z_comp, len(z_raw), encoding=_compression.ENCODING_ZSTD
            ),
            _pack.PackInputEntry(dict_d, dict_bytes, len(dict_bytes)),
            _pack.PackInputEntry(p0_d, p0, len(p0)),
        ]
    )
    rebuilt = _pack.rebuild_idx_from_pack(pack_b)
    assert rebuilt == idx_b
    idx = _pack.decode_idx(idx_b)
    for digest, expected in ((s0_d, samples[0]), (p1_d, p1), (z_d, z_raw)):
        row = idx.lookup(digest)
        assert row is not None
        assert (
            _pack.pack_read_entry(pack_b, row.offset, expected_digest=digest, idx=idx)
            == expected
        )

    # Bucket 0 lookup branch.
    b0_d = b"\x00" * 32
    assert idx.lookup(b0_d) is None

    # Pack validation refusals.
    with pytest.raises(FormatError):
        _pack.PackInputEntry(b"short", b"", 0)
    with pytest.raises(FormatError):
        _pack.PackInputEntry(D1, b"", 0, encoding=9)
    with pytest.raises(FormatError):
        _pack.PackInputEntry(D1, b"", 0, encoding=_compression.ENCODING_ZSTD_DICT)
    with pytest.raises(FormatError):
        _pack.PackInputEntry(D1, b"", 0, ref_digest=D2)
    with pytest.raises(FormatError):
        _pack.PackInputEntry(D1, b"", -1)
    with pytest.raises(FormatError):
        _pack.build_pack_and_idx(
            [_pack.PackInputEntry(D1, b"a", 1), _pack.PackInputEntry(D1, b"a", 1)]
        )
    with pytest.raises(FormatError):
        _pack.build_pack_and_idx(
            [
                _pack.PackInputEntry(
                    D1,
                    b"a",
                    1,
                    encoding=_compression.ENCODING_ZSTD_DELTA,
                    ref_digest=D2,
                )
            ]
        )
    with pytest.raises(FormatError):
        _pack.pack_read_entry(b"short", 16)
    with pytest.raises(FormatError):
        _pack.pack_read_entry(pack_b, 16, _depth=17)
    row_s0 = idx.lookup(s0_d)
    assert row_s0 is not None
    with pytest.raises(FormatError):
        _pack.pack_read_entry(pack_b, row_s0.offset, idx=None)
    with pytest.raises(FormatError):
        _pack.pack_read_entry(pack_b, 16, expected_digest=b"\xff" * 32, idx=idx)
    with pytest.raises(FormatError):
        _pack.pack_read_entry(pack_b, 0)
    with pytest.raises(FormatError):
        idx.lookup(b"short")

    # Corrupted padding refusal in pack (1-byte entry has 3 padding bytes).
    one_d = hashlib.sha256(b"x").digest()
    pad_pack, _, _ = _pack.build_pack_and_idx([_pack.PackInputEntry(one_d, b"x", 1)])
    bad_pad = bytearray(pad_pack)
    bad_pad[-33] = 0xAA
    body_new = bytes(bad_pad[:-32])
    bad_pack = body_new + hashlib.sha256(body_new).digest()
    with pytest.raises(FormatError) as exc_info:
        _pack.rebuild_idx_from_pack(bad_pack)
    assert exc_info.value.code == "invalid_format"
    assert str(exc_info.value)

    # Verified log 45-byte CRC32C records: torn tails and bit-flip recovery.
    assert len(_midx.build_midx([], [])) == 1072
    valid = _midx.encode_verified_log_entry(D1, 10, 0)
    assert len(valid) == 45
    assert _midx.decode_verified_log(valid + b"\x00\x00") == [(D1, 10, 0)]
    assert _midx.decode_verified_log(valid + b"\x00" * 44) == [(D1, 10, 0)]
    flipped = bytearray(valid)
    flipped[10] ^= 0x01
    assert _midx.decode_verified_log(valid + bytes(flipped)) == [(D1, 10, 0)]
    with pytest.raises(FormatError):
        _midx.encode_verified_log_entry(b"x", 1)
    with pytest.raises(FormatError):
        _midx.MidxRecord(D1, 0, 1, 2)
    with pytest.raises(FormatError):
        _midx.MidxRecord(D1, 1, 0, 1, flags=1)
    with pytest.raises(FormatError):
        _midx.build_midx([], [_midx.MidxRecord(D1, 1, 0, 1)])
    with pytest.raises(FormatError):
        _midx.build_midx(
            [], [_midx.MidxRecord(D1, 0, 1, 1), _midx.MidxRecord(D1, 0, 1, 1)]
        )
    with pytest.raises(FormatError):
        _midx.build_midx([""], [])
    m = _midx.decode_midx(
        _midx.build_midx([], [_midx.MidxRecord(b"\x00" * 32, 0, 5, 5)])
    )
    assert m.ordinal(b"\x00" * 32) == 0
    assert m.lookup(b"\x00" * 32) is not None
    with pytest.raises(FormatError):
        m.ordinal(b"short")


def test_remaining_format_validations() -> None:
    # Manifest constructor refusals.
    with pytest.raises(FormatError):
        _manifest.Manifest(cast(Any, "sha1"), 1, SID)
    with pytest.raises(FormatError):
        _manifest.Manifest("sha256", 2, SID)
    with pytest.raises(FormatError):
        _manifest.Manifest("sha256", 1, b"short")
    with pytest.raises(FormatError):
        _manifest.Manifest("sha256", 1, SID, profile=cast(Any, "other"))

    # Escape validations.
    assert _escape.validate_name("a:b", profile="permissive") == "a:b"
    assert _escape.validate_name("readme.txt", profile="portable") == "readme.txt"
    for bad in ("", ".", "..", "a/b", "a\x00b", "e\u0301", "a" * 256):
        with pytest.raises(FormatError):
            _escape.validate_name(bad, profile="permissive")
    for bad in ("a\\b", "a\x1fb", "a:b", "a.", "a ", "NUL", "com1.txt"):
        with pytest.raises(FormatError):
            _escape.validate_name(bad, profile="portable")
    with pytest.raises(FormatError):
        _escape.validate_name("ok", profile=cast(Any, "bad"))

    # Tree validations and oversized flat tree refusal.
    with pytest.raises(FormatError):
        _tree.Tree(tuple(_tree.TreeEntry(_tree.KIND_FIFO, f"f{i}") for i in range(257)))
    big_entries = tuple(
        _tree.TreeEntry(_tree.KIND_BLOB, f"entry-{i:03d}-" + "x" * 60, 1, D1)
        for i in range(180)
    )
    with pytest.raises(FormatError) as exc_info:
        _tree.Tree(big_entries).encode()
    assert exc_info.value.code == "size_mismatch"
    assert str(exc_info.value)
    with pytest.raises(FormatError) as exc_info:
        _tree.Tree.decode(b"x" * 16385)
    assert exc_info.value.code == "size_mismatch"
    assert str(exc_info.value)
    with pytest.raises(FormatError):
        _tree.check_symlink_target("")
    with pytest.raises(FormatError):
        _tree.check_symlink_target("a\x00b")
    with pytest.raises(FormatError):
        _tree.check_symlink_target("/abs")
    with pytest.raises(FormatError):
        _tree.check_symlink_target("e\u0301")

    # Prolly ref key validations.
    assert _prolly.validate_ref_key(b"a/b") == "a/b"
    for bad_k in (
        b"\xff",
        b"",
        b"a\x00b",
        "e\u0301".encode(),
        b"/a",
        b"a/",
        b"a//b",
        b"a/../b",
    ):
        with pytest.raises(FormatError):
            _prolly.validate_ref_key(bad_k)

    # Annotation prefix validations and non-matching resolution.
    assert _annotation.validate_prefix("") == ""
    for bad_p in ("/a", "a/", "a//b", "a/./b", "a/../b", "a\x00b", "e\u0301"):
        with pytest.raises(FormatError):
            _annotation.validate_prefix(bad_p)
    ann = _annotation.Annotation(D1, (_annotation.AnnotationRule("src", {"k": 1}),))
    assert _annotation.resolve_annotation_claims(ann, "docs/a.md") == {}
    assert _annotation.resolve_annotation_claims(ann, "src/a.md") == {"k": 1}

    # Chunker validation edge cases.
    assert _chunkers.fastcdc_chunks(bytes(5000)) == [(0, 5000)]
    big_data = bytes((i * 19 + 3) & 0xFF for i in range(600_000))
    res = _chunkers.fastcdc_chunks(
        big_data, min_size=4096, avg_size=8192, max_size=16384
    )
    assert sum(sz for _, sz in res) == len(big_data)
    assert all(4096 <= sz <= 16384 for _, sz in res[:-1])
