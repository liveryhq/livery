"""Refusal and edge-branch coverage for strongroom format codecs."""

from __future__ import annotations

import hashlib
import struct
from typing import Any, cast

import pytest

from livery.strongroom import FormatError, cbor
from livery.strongroom._formats import (
    _annotation,
    _chunkers,
    _compression,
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

D1 = hashlib.sha256(b"one").digest()
D2 = hashlib.sha256(b"two").digest()
SID = bytes(range(16))
SORTED_12 = sorted((D1, D2))


def _with_trailer(body: bytes) -> bytes:
    return body + hashlib.sha256(body).digest()


def test_annotation_refusals() -> None:
    with pytest.raises(FormatError):
        _annotation.validate_prefix(cast(Any, 123))
    with pytest.raises(FormatError):
        _annotation.AnnotationRule("a", {"": 1})
    with pytest.raises(FormatError):
        _annotation.Annotation(b"short", ())
    with pytest.raises(FormatError):
        _annotation.Annotation.decode(b"\xff")
    with pytest.raises(FormatError):
        _annotation.Annotation.decode(cbor.encode([b"SRA1", D1]))
    with pytest.raises(FormatError):
        _annotation.Annotation.decode(cbor.encode([b"SRA1", b"short", []]))
    with pytest.raises(FormatError):
        _annotation.Annotation.decode(cbor.encode([b"SRA1", D1, {}]))
    with pytest.raises(FormatError):
        _annotation.Annotation.decode(cbor.encode([b"SRA1", D1, [["only"]]]))
    with pytest.raises(FormatError):
        _annotation.Annotation.decode(cbor.encode([b"SRA1", D1, [[1, {}]]]))
    with pytest.raises(FormatError):
        _annotation.Annotation.decode(
            b"\x83\x44SRA1\x58\x20" + D1 + b"\x81\x82\x61a\xa1\x01\x02"
        )


def test_chunkers_branches() -> None:
    with pytest.raises(FormatError):
        _chunkers.fastcdc_chunks(b"x", min_size=cast(Any, "a"))
    # Construct buffers that exercise mask_s cut, mask_l cut, and max_size cut.
    data_s = bytes((i * 73 + 11) & 0xFF for i in range(65536))
    parts_s = _chunkers.fastcdc_chunks(
        data_s, min_size=4096, avg_size=8192, max_size=32768
    )
    assert sum(sz for _, sz in parts_s) == len(data_s)
    # All-zero bytes keep rolling fingerprint predictable to hit mask_l/limit path.
    zeros = bytes(40000)
    parts_z = _chunkers.fastcdc_chunks(
        zeros, min_size=4096, avg_size=8192, max_size=16384
    )
    assert sum(sz for _, sz in parts_z) == len(zeros)
    # Drive both mask_s break and mask_l break deterministically by finding seeds.
    found_s = False
    found_l = False
    for seed in range(256):
        buf = bytes(((i * 37 + seed) ^ (i >> 3)) & 0xFF for i in range(16384))
        cuts = _chunkers.fastcdc_chunks(
            buf, min_size=4096, avg_size=8192, max_size=16384
        )
        first = cuts[0][1]
        if 4096 < first < 8192:
            found_s = True
        elif 8192 < first < 16384:
            found_l = True
        if found_s and found_l:
            break
    assert found_s or found_l
    # Exercise mask_l branch with a synthetic gear table producing odd fps.
    orig_gear = _chunkers.GEAR_TABLE
    alt_gear = (1,) * 256
    _chunkers_mod: Any = _chunkers
    _chunkers_mod.GEAR_TABLE = alt_gear
    try:
        hit_max = _chunkers.fastcdc_chunks(
            bytes(20000), min_size=4096, avg_size=8192, max_size=16384
        )
        assert hit_max[0] == (0, 16384)
    finally:
        _chunkers_mod.GEAR_TABLE = orig_gear


def test_manifest_decode_refusals() -> None:
    with pytest.raises(FormatError):
        _manifest.Manifest.decode(
            cbor.encode({"algorithm": "sha256", "layout": "1", "store_id": SID})
        )
    with pytest.raises(FormatError):
        _manifest.Manifest.decode(
            cbor.encode({"algorithm": "sha256", "layout": 1, "store_id": "nope"})
        )


def test_midx_refusals() -> None:
    with pytest.raises(FormatError):
        _midx.MidxRecord(b"x", 0, 0, 0)
    with pytest.raises(FormatError):
        _midx.MidxRecord(D1, -1, 0, 0)
    with pytest.raises(FormatError):
        _midx.MidxRecord(D1, 1, -1, 0)
    with pytest.raises(FormatError):
        _midx.build_midx([f"p{i}" for i in range(0x10000)], [])
    assert _midx.build_midx(["a.pack", "b.pack"], [])
    with pytest.raises(FormatError):
        _midx.decode_midx(_with_trailer(struct.pack(">8sHHI", b"BADMAGIC", 0, 0, 0)))
    with pytest.raises(FormatError):
        _midx.decode_midx(
            _with_trailer(struct.pack(">8sHHI", _midx.MAGIC_MIDX, 1, 0, 0))
        )
    with pytest.raises(FormatError):
        _midx.decode_midx(
            _with_trailer(struct.pack(">8sHHI", _midx.MAGIC_MIDX, 0, 1, 0))
        )
    with pytest.raises(FormatError):
        _midx.decode_midx(
            _with_trailer(struct.pack(">8sHHIH", _midx.MAGIC_MIDX, 0, 1, 0, 0))
        )
    with pytest.raises(FormatError):
        _midx.decode_midx(
            _with_trailer(
                struct.pack(">8sHHIH", _midx.MAGIC_MIDX, 0, 1, 0, 1) + b"\xff"
            )
        )
    with pytest.raises(FormatError):
        _midx.decode_midx(
            _with_trailer(struct.pack(">8sHHI", _midx.MAGIC_MIDX, 0, 0, 0))
        )

    # Non-monotonic fanout, count/body mismatch, unsorted digests, bad rows.
    valid_empty = _midx.build_midx(["p1"], [_midx.MidxRecord(D1, 1, 16, 5)])
    base_body = bytearray(valid_empty[:-32])
    hdr_end = _midx.MIDX_HEADER_STRUCT.size + 4  # header + u16(2) + "p1"
    # Non-monotonic fanout
    nm = bytearray(base_body)
    struct.pack_into(">II", nm, hdr_end, 1, 0)
    with pytest.raises(FormatError) as exc_info:
        _midx.decode_midx(_with_trailer(bytes(nm)))
    assert exc_info.value.code == "unsorted_entries"
    assert str(exc_info.value)
    # Final fanout != entry_count
    fc = bytearray(base_body)
    struct.pack_into(">I", fc, hdr_end + _midx.MIDX_FANOUT_BYTES - 4, 2)
    with pytest.raises(FormatError) as exc_info:
        _midx.decode_midx(_with_trailer(bytes(fc)))
    assert exc_info.value.code == "size_mismatch"
    assert str(exc_info.value)
    # Body length mismatch
    with pytest.raises(FormatError) as exc_info:
        _midx.decode_midx(_with_trailer(bytes(base_body) + b"\x00"))
    assert exc_info.value.code == "size_mismatch"
    assert str(exc_info.value)
    # Unsorted / duplicate digests
    two = bytearray(
        _midx.build_midx(
            ["p1"], [_midx.MidxRecord(D1, 1, 16, 5), _midx.MidxRecord(D2, 1, 40, 5)]
        )[:-32]
    )
    dig_off = hdr_end + _midx.MIDX_FANOUT_BYTES
    two[dig_off + 32 : dig_off + 64] = two[dig_off : dig_off + 32]
    with pytest.raises(FormatError) as exc_info:
        _midx.decode_midx(_with_trailer(bytes(two)))
    assert exc_info.value.code == "unsorted_entries"
    assert str(exc_info.value)
    # Bad row flags
    br = bytearray(base_body)
    row_off = hdr_end + _midx.MIDX_FANOUT_BYTES + 32
    struct.pack_into(">IQQBBH", br, row_off, 1, 16, 5, 0, 1, 0)
    with pytest.raises(FormatError) as exc_info:
        _midx.decode_midx(_with_trailer(bytes(br)))
    assert exc_info.value.code == "unsupported_flags"
    assert str(exc_info.value)
    # Loose row offset_or_size != plain_size
    bl = bytearray(base_body)
    struct.pack_into(">IQQBBH", bl, row_off, 0, 1, 2, 0, 0, 0)
    with pytest.raises(FormatError) as exc_info:
        _midx.decode_midx(_with_trailer(bytes(bl)))
    assert exc_info.value.code == "size_mismatch"
    assert str(exc_info.value)


def test_pack_and_idx_refusals() -> None:
    # Truncated idx / bad magic / flags / fanout / digests / rows
    with pytest.raises(FormatError):
        _pack.decode_idx(_with_trailer(b"short"))
    with pytest.raises(FormatError):
        _pack.decode_idx(
            _with_trailer(
                struct.pack(">8sHHI", b"BADMAGIC", 0, 0, 0)
                + bytes(32 + _pack.FANOUT_BYTES)
            )
        )
    with pytest.raises(FormatError):
        _pack.decode_idx(
            _with_trailer(
                struct.pack(">8sHHI", _pack.MAGIC_IDX, 1, 0, 0)
                + bytes(32 + _pack.FANOUT_BYTES)
            )
        )

    pb, ib, _ = _pack.build_pack_and_idx(
        [
            _pack.PackInputEntry(D1, b"a", 1),
            _pack.PackInputEntry(D2, b"b", 1),
        ]
    )
    ib_body = bytearray(ib[:-32])
    fan_off = _pack.IDX_HEADER_STRUCT.size + 32
    # Non-monotonic fanout
    nm = bytearray(ib_body)
    struct.pack_into(">II", nm, fan_off, 1, 0)
    with pytest.raises(FormatError):
        _pack.decode_idx(_with_trailer(bytes(nm)))
    # Final fanout != count
    fc = bytearray(ib_body)
    struct.pack_into(">I", fc, fan_off + _pack.FANOUT_BYTES - 4, 9)
    with pytest.raises(FormatError):
        _pack.decode_idx(_with_trailer(bytes(fc)))
    # Body length mismatch
    with pytest.raises(FormatError):
        _pack.decode_idx(_with_trailer(bytes(ib_body) + b"\x00"))
    # Unsorted digests
    dig_off = fan_off + _pack.FANOUT_BYTES
    us = bytearray(ib_body)
    us[dig_off + 32 : dig_off + 64] = us[dig_off : dig_off + 32]
    with pytest.raises(FormatError):
        _pack.decode_idx(_with_trailer(bytes(us)))
    # Bad row encoding
    row_off = dig_off + 64
    br = bytearray(ib_body)
    struct.pack_into(">QQIBBH", br, row_off, 16, 1, 0, 9, 0, 0)
    with pytest.raises(FormatError):
        _pack.decode_idx(_with_trailer(bytes(br)))

    # Pack record header / ref_digest / payload / padding truncation refusals
    with pytest.raises(FormatError):
        _pack._read_pack_record_at(b"\x00" * 40, 40, 4)
    bad_hdr = struct.pack(">BBBBQQ", 0, 9, 0, 0, 1, 1)
    with pytest.raises(FormatError):
        _pack._read_pack_record_at(b"\x00" * 16 + bad_hdr, 36, 16)
    trunc_ref = struct.pack(">BBBBQQ", 0, 0, 0, 1, 1, 1) + b"\x00" * 4
    with pytest.raises(FormatError):
        _pack._read_pack_record_at(b"\x00" * 16 + trunc_ref, 40, 16)
    trunc_pay = struct.pack(">BBBBQQ", 0, 0, 0, 0, 1, 10) + b"\x00"
    with pytest.raises(FormatError):
        _pack._read_pack_record_at(b"\x00" * 16 + trunc_pay, 37, 16)
    trunc_pad = struct.pack(">BBBBQQ", 0, 0, 0, 0, 1, 1) + b"x"
    with pytest.raises(FormatError):
        _pack._read_pack_record_at(b"\x00" * 16 + trunc_pad, 37, 16)

    # Read without expected_digest, bad magic, missing ref, size mismatch.
    raw_plain = _pack.pack_read_entry(pb, 16, expected_digest=None)
    assert raw_plain == b"a"
    with pytest.raises(FormatError):
        _pack.pack_read_entry(_with_trailer(b"BADMAGIC" + bytes(16)), 16)
    # Build entry referencing missing digest in idx
    prefix = b"0123456789abcdef"
    pd1 = hashlib.sha256(prefix).digest()
    d_entry = _pack.PackInputEntry(pd1, prefix, len(prefix))
    d_entry2 = _pack.PackInputEntry(
        D2,
        _compression.compress_zstd_delta(prefix + b"yz", prefix),
        len(prefix) + 2,
        encoding=_compression.ENCODING_ZSTD_DELTA,
        ref_digest=pd1,
    )
    pb2, ib2, _ = _pack.build_pack_and_idx([d_entry, d_entry2])
    empty_idx = _pack.decode_idx(_pack._build_idx_from_rows([], bytes(32)))
    idx2 = _pack.decode_idx(ib2)
    row2 = idx2.lookup(D2)
    assert row2 is not None
    with pytest.raises(FormatError) as exc_info:
        _pack.pack_read_entry(pb2, row2.offset, idx=empty_idx)
    assert exc_info.value.code == "missing_ref_target"
    assert str(exc_info.value)
    # Plain size mismatch
    mism_body = (
        struct.pack(">8sHHI", _pack.MAGIC_PACK, 0, 0, 1)
        + struct.pack(">BBBBQQ", 0, 0, 0, 0, 99, 1)
        + b"x\x00\x00\x00"
    )
    mism_pack = _with_trailer(mism_body)
    with pytest.raises(FormatError) as exc_info:
        _pack.pack_read_entry(mism_pack, 16)
    assert exc_info.value.code == "size_mismatch"
    assert str(exc_info.value)
    with pytest.raises(FormatError) as exc_info:
        _pack.rebuild_idx_from_pack(mism_pack)
    assert exc_info.value.code == "size_mismatch"
    assert str(exc_info.value)
    # Truncated pack header & trailing bytes
    with pytest.raises(FormatError):
        _pack.rebuild_idx_from_pack(_with_trailer(b"short"))
    with pytest.raises(FormatError) as exc_info:
        _pack.rebuild_idx_from_pack(_with_trailer(pb[:-32] + b"\x00"))
    assert exc_info.value.code == "trailing_bytes"
    assert str(exc_info.value)
    # Duplicate entry digest inside pack
    dup_body = (
        struct.pack(">8sHHI", _pack.MAGIC_PACK, 0, 0, 2)
        + struct.pack(">BBBBQQ", 0, 0, 0, 0, 1, 1)
        + b"x\x00\x00\x00"
        + struct.pack(">BBBBQQ", 0, 0, 0, 0, 1, 1)
        + b"x\x00\x00\x00"
    )
    with pytest.raises(FormatError) as exc_info:
        _pack.rebuild_idx_from_pack(_with_trailer(dup_body))
    assert exc_info.value.code == "duplicate_entry"
    assert str(exc_info.value)


def test_policy_refusals() -> None:
    bad_ns_kwargs: list[dict[str, Any]] = [
        {"mutation": "bad"},
        {"merge": "bad"},
        {"history": "bad"},
        {"history": "window", "history_window": 0},
        {"history": "full", "history_window": 2},
        {"durability": "bad"},
        {"profile": "bad"},
        {"required_annotations": ("",)},
        {"required_annotations": ("a", "a")},
    ]
    for kw in bad_ns_kwargs:
        with pytest.raises(FormatError):
            _policy.NamespaceConfig(**kw)
    with pytest.raises(FormatError):
        _policy.NamespaceConfig.decode(b"\xff")
    with pytest.raises(FormatError):
        _policy.NamespaceConfig.from_cbor_value([])
    with pytest.raises(FormatError):
        _policy.NamespaceConfig.from_cbor_value({"mutation": "volatile"})
    base: dict[str, cbor.Value] = {
        "mutation": "volatile",
        "merge": "lww",
        "history": "none",
        "durability": "os",
        "profile": "portable",
    }
    for key, bad_val in (
        ("mutation", 1),
        ("merge", 1),
        ("history", 1),
        ("history_window", "2"),
        ("durability", 1),
        ("profile", 1),
        ("required_annotations", "x"),
        ("required_annotations", [1]),
    ):
        m: dict[str, cbor.Value] = dict(base)
        m[key] = cast(cbor.Value, bad_val)
        with pytest.raises(FormatError):
            _policy.NamespaceConfig.from_cbor_value(m)
    bad_sp_kwargs: list[dict[str, Any]] = [
        {"pack_threshold": -1},
        {"pack_target": 10},
        {"min_savings_pct": 101},
        {"zstd_level": 0},
    ]
    for skw in bad_sp_kwargs:
        with pytest.raises(FormatError):
            _policy.StoragePolicy(**skw)
    with pytest.raises(FormatError):
        _policy.StoragePolicy.decode(b"\xff")
    with pytest.raises(FormatError):
        _policy.StoragePolicy.decode(cbor.encode([]))
    with pytest.raises(FormatError):
        _policy.StoragePolicy.decode(cbor.encode({"a": 1}))
    with pytest.raises(FormatError):
        _policy.StoragePolicy.decode(
            cbor.encode(
                {
                    "pack_threshold": "1",
                    "pack_target": 4096,
                    "min_savings_pct": 5,
                    "zstd_level": 3,
                    "default_namespace": base,
                }
            )
        )


def test_prolly_refusals() -> None:
    with pytest.raises(FormatError):
        _prolly.ProllyChild(cast(Any, "x"), D1, 1, 0)
    with pytest.raises(FormatError):
        _prolly.ProllyChild(b"a", b"short", 1, 0)
    with pytest.raises(FormatError):
        _prolly.ProllyLeaf(99, ())
    with pytest.raises(FormatError):
        _prolly.ProllyLeaf(0, ((cast(Any, "a"), 1),))
    with pytest.raises(FormatError):
        _prolly.ProllyLeaf(_prolly.SCHEMA_REFS, ((b"a", b"short"),))
    with pytest.raises(FormatError):
        _prolly.ProllyLeaf(_prolly.SCHEMA_REFS, ((b"a", [D1]),))
    with pytest.raises(FormatError):
        _prolly.ProllyLeaf(_prolly.SCHEMA_REFS, ((b"a", [D1, D1]),))
    with pytest.raises(FormatError):
        _prolly.ProllyInternal(99, 1, (_prolly.ProllyChild(b"a", D1, 1, 0),))
    with pytest.raises(FormatError):
        _prolly.ProllyInternal(0, 0, (_prolly.ProllyChild(b"a", D1, 1, 0),))
    with pytest.raises(FormatError):
        _prolly.ProllyInternal(
            0,
            1,
            (_prolly.ProllyChild(b"b", D1, 1, 0), _prolly.ProllyChild(b"a", D2, 1, 0)),
        )
    with pytest.raises(FormatError):
        _prolly.decode_prolly_node(b"\xff")
    with pytest.raises(FormatError):
        _prolly.decode_prolly_node(cbor.encode([b"SRP1"]))
    with pytest.raises(FormatError):
        _prolly.decode_prolly_node(cbor.encode([b"SRP1", 0, 0, {}]))
    with pytest.raises(FormatError):
        _prolly.decode_prolly_node(cbor.encode([b"SRP1", 0, 0, [[b"a"]]]))
    with pytest.raises(FormatError):
        _prolly.decode_prolly_node(cbor.encode([b"SRP1", 0, 0, [["a", 1]]]))
    with pytest.raises(FormatError):
        _prolly.decode_prolly_node(cbor.encode([b"SRP1", 0, 1, [[b"a"]]]))
    with pytest.raises(FormatError):
        _prolly.decode_prolly_node(cbor.encode([b"SRP1", 0, 1, [["a", D1, 1, 0]]]))
    with pytest.raises(FormatError):
        _prolly.decode_prolly_node(cbor.encode([b"SRP1", 0, 1, [[b"a", D1, "1", 0]]]))


def test_recipe_refusals() -> None:
    with pytest.raises(FormatError):
        _recipe.ChunkSeg(b"short", 1)
    with pytest.raises(FormatError):
        _recipe.HoleSeg(0)
    with pytest.raises(FormatError):
        _recipe.Recipe(1, (_recipe.HoleSeg(1),), chunker="")
    with pytest.raises(FormatError):
        _recipe.Recipe.decode(b"\xff")
    with pytest.raises(FormatError):
        _recipe.Recipe.decode(cbor.encode([b"SRR1"]))
    with pytest.raises(FormatError):
        _recipe.Recipe.decode(cbor.encode([b"SRR1", 1, "", [[3, 1]]]))
    with pytest.raises(FormatError):
        _recipe.Recipe.decode(cbor.encode([b"SRR1", 1, None, {}]))
    with pytest.raises(FormatError):
        _recipe.Recipe.decode(cbor.encode([b"SRR1", 1, None, [[3]]]))
    with pytest.raises(FormatError):
        _recipe.Recipe.decode(cbor.encode([b"SRR1", 1, None, [[0, "x", 1]]]))
    with pytest.raises(FormatError):
        _recipe.Recipe.decode(cbor.encode([b"SRR1", 1, None, [[1, "x", 0, 1]]]))
    with pytest.raises(FormatError):
        _recipe.Recipe.decode(cbor.encode([b"SRR1", 1, None, [[2, "x"]]]))
    with pytest.raises(FormatError):
        _recipe.Recipe.decode(cbor.encode([b"SRR1", 1, None, [[3, "x"]]]))
    with pytest.raises(FormatError):
        _recipe.Recipe.decode(cbor.encode([b"SRR1", 1, None, [[4, "x", 1]]]))


def test_records_refusals() -> None:
    tomb = _records.Tombstone(D1, 1, "person", "willem", "why")
    assert _records.Tombstone.decode(tomb.encode()) == tomb
    with pytest.raises(FormatError):
        _records.Tombstone(D1, -1, "person", "w", "r")
    with pytest.raises(FormatError):
        _records.Tombstone(D1, 1, cast(Any, 1), "w", "r")
    with pytest.raises(FormatError):
        _records.Tombstone(D1, 1, "person", "", "r")
    with pytest.raises(FormatError):
        _records.Tombstone.decode(b"\xff")
    with pytest.raises(FormatError):
        _records.Tombstone.decode(cbor.encode([]))
    with pytest.raises(FormatError):
        _records.Tombstone.decode(cbor.encode({"a": 1}))
    with pytest.raises(FormatError):
        _records.TierListing(b"short", (), ())
    with pytest.raises(FormatError):
        _records.TierListing(SID, ("",), ())
    with pytest.raises(FormatError):
        _records.TierListing(SID, ("a",), tuple(sorted((D1, D2), reverse=True)))
    with pytest.raises(FormatError):
        _records.TierListing.decode(b"\xff")
    with pytest.raises(FormatError):
        _records.TierListing.decode(cbor.encode([]))
    with pytest.raises(FormatError):
        _records.TierListing.decode(cbor.encode({"a": 1}))
    with pytest.raises(FormatError):
        _records.TierListing.decode(
            cbor.encode({"store_id": "x", "packs": [], "loose": []})
        )
    with pytest.raises(FormatError):
        _records.TierListing.decode(
            cbor.encode({"store_id": SID, "packs": {}, "loose": []})
        )
    with pytest.raises(FormatError):
        _records.TierListing(SID, ("a.pack",), (), pack_sizes=cast(Any, []))
    with pytest.raises(FormatError):
        _records.TierListing(SID, ("a.pack",), (), pack_sizes={"other.pack": 10})
    with pytest.raises(FormatError):
        _records.TierListing.decode(
            cbor.encode(
                {"store_id": SID, "packs": ["a.pack"], "loose": [], "pack_sizes": []}
            )
        )
    ls_sized = _records.TierListing(SID, ("a.pack",), (), pack_sizes={"a.pack": 64})
    assert _records.TierListing.decode(ls_sized.encode()) == ls_sized
    assert _records.TierListing.decode(_records.TierListing(SID, (), ()).encode()) == (
        _records.TierListing(SID, (), ())
    )
    wl_ps = _records.WriterLease("w1", 1, 2, "tok", proc_start=12345)
    assert _records.WriterLease.decode(wl_ps.encode()) == wl_ps
    with pytest.raises(FormatError):
        _records.WriterLease.decode(b"\xff")
    with pytest.raises(FormatError):
        _records.WriterLease.decode(cbor.encode([]))
    with pytest.raises(FormatError):
        _records.WriterLease.decode(cbor.encode({"pid": 1}))
    with pytest.raises(FormatError):
        _records.ViewMarker("v", D1, b"short", False)
    with pytest.raises(FormatError):
        _records.ViewMarker("v", D1, SID, cast(Any, 1))
    with pytest.raises(FormatError):
        _records.ViewMarker("v", D1, SID, False, paths=("",))
    with pytest.raises(FormatError):
        _records.ViewMarker("v", D1, SID, False, paths=("b", "a"))
    with pytest.raises(FormatError):
        _records.ViewMarker.decode(b"\xff")
    with pytest.raises(FormatError):
        _records.ViewMarker.decode(cbor.encode([]))
    with pytest.raises(FormatError):
        _records.ViewMarker.decode(cbor.encode({"view_id": "v"}))
    with pytest.raises(FormatError):
        _records.ViewMarker.decode(
            cbor.encode(
                {
                    "view_id": "v",
                    "root": D1,
                    "store_id": SID,
                    "writable": False,
                    "paths": "a",
                }
            )
        )
    vm_paths = _records.ViewMarker("v", D1, SID, False, paths=("a/b", "c"))
    assert _records.ViewMarker.decode(vm_paths.encode()) == vm_paths
    with pytest.raises(FormatError):
        _records.ViewMarker.decode(
            cbor.encode(
                {"view_id": "v", "root": D1, "store_id": "x", "writable": False}
            )
        )


def test_tree_and_version_refusals() -> None:
    # Prolly entry roundtrip on TreeEntry
    entry = _tree.TreeEntry(_tree.KIND_BLOB, "a.txt", 5, D1)
    assert _tree.TreeEntry.from_prolly_entry(b"a.txt", entry.to_prolly_value()) == entry
    with pytest.raises(FormatError):
        _tree.TreeEntry.from_prolly_entry(b"\xff", [0, 1, D1])
    with pytest.raises(FormatError):
        _tree.TreeEntry.from_prolly_entry(b"a", [])

    # TreeEntry constructor refusals
    with pytest.raises(FormatError):
        _tree.TreeEntry(cast(Any, "0"), "a")
    with pytest.raises(FormatError):
        _tree.TreeEntry(_tree.KIND_BLOB, "a", 1, D1, target="x")
    with pytest.raises(FormatError):
        _tree.TreeEntry(_tree.KIND_BLOB, "a", 1, D1, aliases={"": b"1"})
    with pytest.raises(FormatError):
        _tree.TreeEntry(_tree.KIND_BLOB, "a", 1, D1, aliases={"k": cast(Any, "1")})
    with pytest.raises(FormatError):
        _tree.TreeEntry(_tree.KIND_SYMLINK, "a")
    with pytest.raises(FormatError):
        _tree.TreeEntry(_tree.KIND_SYMLINK, "a", target="b", digest=D1)
    t1 = _tree.ConflictTerm(_tree.KIND_BLOB, 1, D1)
    t2 = _tree.ConflictTerm(_tree.KIND_BLOB, 1, D2)
    sorted_t = tuple(sorted((t1, t2), key=lambda t: t.canonical_key()))
    with pytest.raises(FormatError):
        _tree.TreeEntry(_tree.KIND_CONFLICT, "a", adds=(t1,))
    with pytest.raises(FormatError):
        _tree.TreeEntry(_tree.KIND_CONFLICT, "a", removes=(t1,), adds=())
    with pytest.raises(FormatError):
        _tree.TreeEntry(_tree.KIND_CONFLICT, "a", removes=(t1,), adds=(t1,))
    with pytest.raises(FormatError):
        _tree.TreeEntry(_tree.KIND_CONFLICT, "a", adds=tuple(reversed(sorted_t)))
    with pytest.raises(FormatError):
        _tree.TreeEntry(_tree.KIND_CONFLICT, "a", adds=sorted_t, digest=D1)
    with pytest.raises(FormatError):
        _tree.TreeEntry(
            _tree.KIND_CONFLICT, "a", removes=(cast(Any, "bad"),), adds=(t1,)
        )
    with pytest.raises(FormatError):
        _tree.TreeEntry(_tree.KIND_CONFLICT, "a", adds=(cast(Any, "bad"), t1))
    with pytest.raises(FormatError):
        _tree.TreeEntry(_tree.KIND_BLOB, "a", 1, D1, adds=(t1,))
    with pytest.raises(FormatError):
        _tree.TreeEntry(_tree.KIND_BLOCK_DEV, "a", major=1, minor=2, digest=D1)
    with pytest.raises(FormatError):
        _tree.TreeEntry(_tree.KIND_FIFO, "a", digest=D1)
    with pytest.raises(FormatError):
        _tree.TreeEntry(99, "a")

    # ConflictTerm validation refusals
    with pytest.raises(FormatError):
        _tree.ConflictTerm(cast(Any, "0"))
    with pytest.raises(FormatError):
        _tree.ConflictTerm(_tree.KIND_CONFLICT)
    with pytest.raises(FormatError):
        _tree.ConflictTerm(_tree.KIND_BLOB, 1, D1, target="x")
    with pytest.raises(FormatError):
        _tree.ConflictTerm(_tree.KIND_BLOB, 1, D1, aliases={"": b"1"})
    with pytest.raises(FormatError):
        _tree.ConflictTerm(_tree.KIND_BLOB, 1, D1, aliases={"k": cast(Any, "1")})
    with pytest.raises(FormatError):
        _tree.ConflictTerm(_tree.KIND_SYMLINK)
    with pytest.raises(FormatError):
        _tree.ConflictTerm(_tree.KIND_SYMLINK, target="b", digest=D1)
    with pytest.raises(FormatError):
        _tree.ConflictTerm(_tree.KIND_BLOCK_DEV, major=1, minor=2, digest=D1)
    with pytest.raises(FormatError):
        _tree.ConflictTerm(_tree.KIND_FIFO, digest=D1)
    with pytest.raises(FormatError):
        _tree.ConflictTerm(99)
    with pytest.raises(FormatError):
        _tree.ConflictTerm.from_tree_entry(
            _tree.TreeEntry(_tree.KIND_CONFLICT, "c", adds=sorted_t)
        )
    for bad_term in (
        [],
        ["0"],
        [6],
        [0, 1],
        [0, 1, D1, {1: b"x"}],
        [3],
        [16, 1],
        [18, 1],
        [99],
    ):
        with pytest.raises(FormatError):
            _tree.ConflictTerm.from_cbor_list(cast(cbor.Value, bad_term))

    # TreeEntry.from_cbor_list refusals
    for raw in (
        [],
        ["0", "a"],
        [0, "a", 1],
        [0, "a", 1, D1, {1: b"x"}],
        [3, "a"],
        [6, "a", "bad"],
        [6, "a", [], "bad"],
        [16, "a", 1],
        [18, "a", 1],
        [99, "a"],
    ):
        with pytest.raises(FormatError):
            _tree.TreeEntry.from_cbor_list(cast(cbor.Value, raw))

    with pytest.raises(FormatError):
        _tree.Tree.decode(b"\xff")
    with pytest.raises(FormatError):
        _tree.Tree.decode(cbor.encode([b"SRT1", 0, 0, {}]))

    # Version refusals
    with pytest.raises(FormatError):
        _version.Version(D1, attachments={cast(Any, 1): D1})
    with pytest.raises(FormatError):
        _version.Version(D1, headers=(("", 1),))
    with pytest.raises(FormatError):
        _version.Version.decode(b"\xff")
    with pytest.raises(FormatError):
        _version.Version.decode(cbor.encode([b"SRV1", D1, {}, {}, None, []]))
    with pytest.raises(FormatError):
        _version.Version.decode(cbor.encode([b"SRV1", D1, [], [], None, []]))
    with pytest.raises(FormatError):
        _version.Version.decode(
            b"\x86\x44SRV1\x58\x20" + D1 + b"\x80\xa1\x01\x58\x20" + D1 + b"\xf6\x80"
        )
    with pytest.raises(FormatError):
        _version.Version.decode(cbor.encode([b"SRV1", D1, [], {}, None, {}]))


def test_final_format_edge_branches() -> None:
    # _pack.py: bad magic with valid trailer, and cyclic/unresolvable dict reference
    with pytest.raises(FormatError) as exc_info:
        _pack.rebuild_idx_from_pack(
            _with_trailer(struct.pack(">8sHHI", b"BADMAGIC", 0, 0, 0))
        )
    assert exc_info.value.code == "bad_magic"
    assert str(exc_info.value)
    cyc_body = (
        struct.pack(">8sHHI", _pack.MAGIC_PACK, 0, 0, 1)
        + struct.pack(">BBBBQQ", 0, _compression.ENCODING_ZSTD_DICT, 0, 1, 1, 1)
        + D1
        + b"x"
        + b"\x00" * 3
    )
    with pytest.raises(FormatError) as exc_info:
        _pack.rebuild_idx_from_pack(_with_trailer(cyc_body))
    assert exc_info.value.code == "missing_ref_target"
    assert str(exc_info.value)
    # _policy.py: NamespaceConfig.encode
    ns = _policy.NamespaceConfig()
    assert _policy.NamespaceConfig.decode(ns.encode()) == ns
    # _prolly.py / _recipe.py / _tree.py: _check_uint, _check_digest, Tree.of
    with pytest.raises(FormatError):
        _prolly.ProllyChild(b"a", D1, 1, -1)
    with pytest.raises(FormatError):
        _recipe.Recipe(-1, (_recipe.HoleSeg(1),))
    with pytest.raises(FormatError):
        _tree.TreeEntry(_tree.KIND_BLOB, "a", -1, D1)
    with pytest.raises(FormatError):
        _tree.TreeEntry(_tree.KIND_BLOB, "a", 1, b"short")
    built = _tree.Tree.of(
        [
            _tree.TreeEntry(_tree.KIND_FIFO, "b"),
            _tree.TreeEntry(_tree.KIND_FIFO, "a"),
        ]
    )
    assert [e.name for e in built.entries] == ["a", "b"]
