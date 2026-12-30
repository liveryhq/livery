"""Tests for namespace oplog, forward-committing undo, merge-base, and delta packs."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

import livery.strongroom as sr
from livery.strongroom import (
    Annotation,
    AnnotationRule,
    ChunkSeg,
    Digest,
    FormatError,
    HoleSeg,
    ImportReport,
    LiteralSeg,
    MissingObject,
    Namespace,
    NamespaceConfig,
    NamespaceOp,
    ObjectEngine,
    ProllyChild,
    ProllyInternal,
    ProllyLeaf,
    Recipe,
    RefEngine,
    SliceSeg,
    SpanSeg,
    Store,
    Subject,
    UnknownNamespace,
    Version,
    cbor,
)
from livery.strongroom._bundle import import_pack, missing_objects
from livery.strongroom._dag import merge_base
from livery.strongroom._formats._blake3 import compute_digest_bytes
from livery.strongroom._formats._compression import (
    ENCODING_PLAIN,
    ENCODING_ZSTD,
    ENCODING_ZSTD_DELTA,
    ENCODING_ZSTD_DICT,
    compress_zstd,
    compress_zstd_delta,
    compress_zstd_dict,
    train_dictionary,
)
from livery.strongroom._formats._pack import (
    MAGIC_PACK,
    PACK_HEADER_STRUCT,
    PackInputEntry,
    _pad_len,
    build_pack_and_idx,
)
from livery.strongroom._formats._prolly import (
    SCHEMA_BLOB_MAP,
    SCHEMA_DIRECTORY,
    SCHEMA_GENERIC,
    SCHEMA_REFS,
)
from livery.strongroom._formats._records import PrunedCut
from livery.strongroom._formats._tree import KIND_BLOB, TreeEntry
from livery.strongroom._formats._tree import Tree as RawTree


def _make_store(root: Path, *, ns: tuple[Namespace, ...] = ()) -> Store:
    return Store.create(
        root,
        namespaces=ns or (Namespace("refs", mutation="monotone"),),
    )


def _put_tree(engine: ObjectEngine, entries: list[tuple[str, bytes, int]]) -> bytes:
    raw_entries = [
        TreeEntry(kind=KIND_BLOB, name=name, size=size, digest=d)
        for name, d, size in entries
    ]
    return engine.put(RawTree.of(raw_entries).encode())


def _put_ver(
    engine: ObjectEngine,
    tree: bytes,
    parents: tuple[bytes, ...] = (),
    *,
    attachments: dict[str, bytes] | None = None,
    receipt: bytes | None = None,
    headers: tuple[tuple[str, cbor.Value], ...] = (),
) -> bytes:
    return engine.put(
        Version(
            tree=tree,
            parents=parents,
            attachments=attachments or {},
            receipt=receipt,
            headers=headers,
        ).encode()
    )


def _write_pruned_cut(engine: ObjectEngine, version_digest: bytes, ns: str) -> None:
    pruned_dir = engine.root / "index" / "pruned"
    pruned_dir.mkdir(parents=True, exist_ok=True)
    cut = PrunedCut(version_digest=version_digest, namespace=ns, pruned_at_ns=1)
    (pruned_dir / f"{version_digest.hex()}.cbor").write_bytes(cut.encode())


def _raw_pack(
    entries: list[tuple[int, int, int, bytes | None, bytes]],
    *,
    magic: bytes = MAGIC_PACK,
    flags: int = 0,
    reserved: int = 0,
    count_override: int | None = None,
    trailing: bytes = b"",
    algorithm: str = "sha256",
) -> bytes:
    buf = bytearray()
    count = len(entries) if count_override is None else count_override
    buf.extend(PACK_HEADER_STRUCT.pack(magic, flags, reserved, count))
    for kind_hint, encoding, plain_size, ref_digest, payload in entries:
        hdr = struct.pack(
            ">BBBBQQ",
            kind_hint,
            encoding,
            0,
            1 if ref_digest is not None else 0,
            plain_size,
            len(payload),
        )
        raw = hdr + (ref_digest or b"") + payload
        buf.extend(raw)
        pad = _pad_len(len(raw))
        if pad:
            buf.extend(b"\x00" * pad)
    buf.extend(trailing)
    buf.extend(compute_digest_bytes(bytes(buf), algorithm))
    return bytes(buf)


def test_public_exports_include_import_report_and_namespace_op() -> None:
    assert sr.ImportReport is ImportReport
    assert sr.NamespaceOp is NamespaceOp
    assert "ImportReport" in sr.__all__
    assert "NamespaceOp" in sr.__all__


def test_namespace_history_and_restore_namespace(tmp_path: Path) -> None:
    store = _make_store(
        tmp_path / "store",
        ns=(Namespace("main", mutation="volatile"),),
    )
    by = Subject("person", "willem")
    b1 = store.put(b"one")
    b2 = store.put(b"two")
    b3 = store.put(b"three")
    rec_d = store.put(b"receipt-bytes")

    assert store.namespace_history("main") == ()
    assert store.namespace_history("main", limit=0) == ()

    with pytest.raises(UnknownNamespace):
        store.namespace_history("missing")
    with pytest.raises(FormatError) as exc_lim:
        store.namespace_history("main", limit=-1)
    assert exc_lim.value.code == "out_of_range"

    store.set_ref("main", "alpha", b1, by=by, meta={"step": 1})
    op1 = store.ref_engine.head_version_digest("main")
    assert op1 is not None
    store.set_ref("main", "alpha", b2, by=by, meta={"step": 2})
    op2 = store.ref_engine.head_version_digest("main")
    assert op2 is not None
    store.set_ref("main", "beta", b3, by=by, meta={"step": 3})
    op3 = store.ref_engine.head_version_digest("main")
    assert op3 is not None

    history = store.namespace_history("main")
    assert [bytes.fromhex(op.version.encoded) for op in history] == [op3, op2, op1]
    assert history[0].parents == (Digest("sha256", op2.hex()),)
    assert history[-1].parents == ()

    limited = store.namespace_history("main", limit=2)
    assert len(limited) == 2
    assert bytes.fromhex(limited[0].version.encoded) == op3

    # Validation failures on restore_namespace.
    with pytest.raises(UnknownNamespace):
        store.ref_engine.restore_namespace("missing", op1)
    with pytest.raises(FormatError) as exc_bad:
        store.ref_engine.restore_namespace("main", b"short")
    assert exc_bad.value.code == "invalid_digest"
    with pytest.raises(MissingObject):
        store.ref_engine.restore_namespace("main", b"\x00" * 32)
    with pytest.raises(FormatError):
        store.ref_engine.restore_namespace("main", bytes.fromhex(b1.encoded))

    # Forward-committing undo back to op1 restores tree and ref_meta.
    restored_d = store.restore_namespace(
        "main",
        Digest("sha256", op1.hex()),
        headers=(("reason", "rollback"),),
        receipt=rec_d,
    )
    assert store.ref("main", "alpha") == b1
    assert store.ref("main", "beta") is None
    rec = store.record("main", "alpha")
    assert rec is not None
    assert rec.meta == {"step": 1}

    new_history = store.namespace_history("main")
    assert new_history[0].version == restored_d
    assert new_history[0].parents == (Digest("sha256", op3.hex()),)
    assert new_history[0].receipt == rec_d
    assert new_history[0].headers == (("reason", "rollback"),)


def test_restore_namespace_without_current_head(tmp_path: Path) -> None:
    store = _make_store(
        tmp_path / "store",
        ns=(
            Namespace("src", mutation="volatile"),
            Namespace("dst", mutation="volatile"),
        ),
    )
    blob = store.put(b"payload")
    store.set_ref("src", "k", blob, by=Subject("person", "willem"))
    src_head = store.ref_engine.head_version_digest("src")
    assert src_head is not None
    restored = store.ref_engine.restore_namespace("dst", src_head)
    ver = Version.decode(store.engine.get(restored))
    assert ver.parents == ()
    assert store.ref("dst", "k") == blob


def test_namespace_history_dedup_missing_parent_and_pruned_cut(tmp_path: Path) -> None:
    engine = ObjectEngine.create(tmp_path / "eng")
    refs = RefEngine(engine, {"main": NamespaceConfig(mutation="volatile")})
    empty_tree = _put_tree(engine, [])
    missing_p = b"\xaa" * 32
    pruned_p = _put_ver(engine, empty_tree)
    _write_pruned_cut(engine, pruned_p, "main")

    shared = _put_ver(engine, empty_tree, (missing_p, pruned_p))
    left = _put_ver(engine, empty_tree, (shared,), headers=(("side", "left"),))
    right = _put_ver(engine, empty_tree, (shared,), headers=(("side", "right"),))
    head = _put_ver(engine, empty_tree, (left, right))
    engine.seal()
    refs._write_head("main", head, "full")

    history = refs.namespace_history("main")
    digests = [d for d, _ver in history]
    assert digests == [head, left, right, shared]

    # Pruned head stops immediately.
    refs._write_head("main", pruned_p, "full")
    assert refs.namespace_history("main") == []


def test_merge_base_linear_diamond_crisscross_disjoint_and_cuts(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "store")
    eng = store.engine
    t = _put_tree(eng, [])

    with pytest.raises(FormatError) as exc_v1:
        merge_base(eng, b"short", b"\x00" * 32)
    assert exc_v1.value.code == "invalid_digest"
    with pytest.raises(FormatError) as exc_v2:
        merge_base(eng, b"\x00" * 32, b"short")
    assert exc_v2.value.code == "invalid_digest"

    root = _put_ver(eng, t)
    b1 = _put_ver(eng, t, (root,), headers=(("branch", "b1"),))
    b2 = _put_ver(eng, t, (root,), headers=(("branch", "b2"),))
    linear = _put_ver(eng, t, (b1,))
    diamond = _put_ver(eng, t, (b1, b2))
    cc_x = _put_ver(eng, t, (b1, b2), headers=(("side", "x"),))
    cc_y = _put_ver(eng, t, (b2, b1), headers=(("side", "y"),))
    # Deep ancestor to exercise duplicate visited nodes during non-maximal pruning.
    c1 = _put_ver(eng, t, (b1, b2))
    c2 = _put_ver(eng, t, (c1, root))
    other_root = _put_ver(eng, t, (b"\xbb" * 32,))
    eng.seal()

    # Identical version.
    assert merge_base(eng, root, root) == (root,)
    assert store.merge_base(
        Digest("sha256", root.hex()), Digest("sha256", root.hex())
    ) == (Digest("sha256", root.hex()),)

    # Linear history.
    assert merge_base(eng, b1, linear) == (b1,)

    # Single diamond.
    assert merge_base(eng, b1, b2) == (root,)
    assert merge_base(eng, diamond, b1) == (b1,)
    assert merge_base(eng, c2, c1) == (c1,)

    # Criss-cross merge returns both maximal common ancestors sorted.
    assert merge_base(eng, cc_x, cc_y) == tuple(sorted((b1, b2)))

    # Disjoint histories (also exercises missing parent stop).
    assert merge_base(eng, root, other_root) == ()

    # Pruned cut below b1/b2 keeps b1/b2 as maximal LCAs; self returns (root,).
    _write_pruned_cut(eng, root, "refs")
    assert merge_base(eng, root, root) == (root,)
    assert merge_base(eng, b1, b2) == ()
    assert merge_base(eng, cc_x, cc_y) == tuple(sorted((b1, b2)))

    # Add a common ancestor above the pruned cut and verify non-maximal pruning.
    d1 = _put_ver(eng, t, (b1,))
    d2 = _put_ver(eng, t, (d1,))
    d3 = _put_ver(eng, t, (d1, d2))
    eng.seal()
    assert merge_base(eng, d3, d2) == (d2,)


def test_missing_objects_all_structured_kinds_and_subtree_pruning(
    tmp_path: Path,
) -> None:
    eng = ObjectEngine.create(tmp_path / "eng")
    b_shared = eng.put(b"shared-blob")
    b_new = eng.put(b"new-blob")
    b_slice_src = eng.put(b"0123456789abcdef")
    b_chunk = eng.put(b"chunk-bytes")
    b_receipt = eng.put(b"receipt")
    b_att = eng.put(b"attachment")
    b_map_val = eng.put(b"blob-map-value")
    b_generic_obj = eng.put(b"generic-obj")
    b_ref_single = eng.put(b"ref-single")
    b_ref_c1 = eng.put(b"ref-c1")
    b_ref_c2 = eng.put(b"ref-c2")
    sorted_cands = sorted((b_ref_c1, b_ref_c2))

    # Recipe with ChunkSeg, SliceSeg, SpanSeg, LiteralSeg, HoleSeg.
    sub_recipe = eng.put(
        Recipe(total_size=4, segments=(LiteralSeg(data=b"abcd"),)).encode()
    )
    recipe_d = eng.put(
        Recipe(
            total_size=len(b"chunk-bytes") + 4 + 4 + 2,
            segments=(
                ChunkSeg(digest=b_chunk, size=len(b"chunk-bytes")),
                SliceSeg(digest=b_slice_src, offset=2, size=4),
                SpanSeg(digest=sub_recipe, span_size=4),
                HoleSeg(size=2),
            ),
        ).encode()
    )

    # Annotation targeting recipe.
    ann_d = eng.put(
        Annotation(
            target=recipe_d,
            rules=(AnnotationRule(prefix="", claims={"license": "MIT"}),),
        ).encode()
    )

    # Prolly nodes: DIRECTORY, REFS, BLOB_MAP, GENERIC, and internal.
    dir_entry = TreeEntry(
        kind=KIND_BLOB, name="a.txt", size=len(b"new-blob"), digest=b_new
    )
    dir_leaf = eng.put(
        ProllyLeaf(
            schema_id=SCHEMA_DIRECTORY,
            entries=((dir_entry.name.encode("utf-8"), dir_entry.to_prolly_value()),),
        ).encode()
    )
    dir_internal = eng.put(
        ProllyInternal(
            schema_id=SCHEMA_DIRECTORY,
            level=1,
            children=(
                ProllyChild(
                    max_key=b"a.txt",
                    child=dir_leaf,
                    subtree_count=1,
                    subtree_bytes=len(b"new-blob"),
                ),
            ),
        ).encode()
    )
    refs_leaf = eng.put(
        ProllyLeaf(
            schema_id=SCHEMA_REFS,
            entries=(
                (b"a", b_ref_single),
                (b"b", list(sorted_cands)),
            ),
        ).encode()
    )
    blob_map_leaf = eng.put(
        ProllyLeaf(
            schema_id=SCHEMA_BLOB_MAP,
            entries=((b"k", b_map_val),),
        ).encode()
    )
    generic_leaf = eng.put(
        ProllyLeaf(
            schema_id=SCHEMA_GENERIC,
            entries=(
                (b"non_obj", b"\xcc" * 32),
                (b"obj", b_generic_obj),
                (b"text", "hello"),
            ),
        ).encode()
    )

    shared_tree = _put_tree(eng, [("shared.txt", b_shared, len(b"shared-blob"))])
    shared_ver = _put_ver(eng, shared_tree)

    want_tree = _put_tree(
        eng,
        [
            ("ann", ann_d, 10),
            ("dir", dir_internal, 10),
            ("generic", generic_leaf, 10),
            ("map", blob_map_leaf, 10),
            ("refs", refs_leaf, 10),
        ],
    )
    want_ver = _put_ver(
        eng,
        want_tree,
        (shared_ver,),
        attachments={"note": b_att},
        receipt=b_receipt,
    )
    eng.seal()

    # Input validation.
    with pytest.raises(FormatError) as exc_w:
        missing_objects(eng, [b"bad"])
    assert exc_w.value.code == "invalid_digest"
    with pytest.raises(FormatError) as exc_h:
        missing_objects(eng, [want_ver], have_roots=[b"bad"])
    assert exc_h.value.code == "invalid_digest"

    # Absent have_root is skipped; shared_ver is pruned without descending into it.
    read_log: list[bytes] = []
    real_get = eng.get

    def _spy_get(digest: bytes, *args: object, **kwargs: object) -> bytes:
        read_log.append(digest)
        return real_get(digest, *args, **kwargs)  # type: ignore[arg-type]

    eng.get = _spy_get  # type: ignore[method-assign]
    try:
        missing = missing_objects(
            eng,
            [want_ver, want_ver],
            have_roots=[b"\xdd" * 32, shared_ver],
        )
    finally:
        eng.get = real_get  # type: ignore[method-assign]

    assert shared_ver not in missing
    assert shared_tree not in missing
    assert b_shared not in missing
    assert missing[-1] == want_ver
    assert missing.index(b_new) < missing.index(dir_leaf) < missing.index(dir_internal)
    assert missing.index(b_chunk) < missing.index(recipe_d) < missing.index(ann_d)
    assert b_generic_obj in missing
    assert b"\xcc" * 32 not in missing
    assert b_map_val in missing
    assert b_ref_single in missing
    assert b_ref_c1 in missing and b_ref_c2 in missing
    assert b_att in missing and b_receipt in missing
    # shared_ver was read once for have-closure, never again during want walk.
    assert read_log.count(shared_ver) == 1


def test_export_and_import_pack_round_trip_and_store_facade(tmp_path: Path) -> None:
    src = _make_store(tmp_path / "src")
    dst = _make_store(tmp_path / "dst")

    b1 = src.put(b"alpha" * 200)
    b2 = src.put(b"beta" * 200)
    t1_raw = _put_tree(src.engine, [("a.txt", bytes.fromhex(b1.encoded), 1000)])
    v1_raw = _put_ver(src.engine, t1_raw)
    v1 = Digest("sha256", v1_raw.hex())

    t2_raw = _put_tree(
        src.engine,
        [
            ("a.txt", bytes.fromhex(b1.encoded), 1000),
            ("b.txt", bytes.fromhex(b2.encoded), 800),
        ],
    )
    v2_raw = _put_ver(src.engine, t2_raw, (v1_raw,))
    v2 = Digest("sha256", v2_raw.hex())

    # Empty export / import writes no pack files.
    empty_pack = src.export_pack([])
    assert dst.import_pack(empty_pack) == ImportReport(imported=0, pack_name=None)
    assert not list((dst.root / "objects" / "pack").glob("*"))

    # Initial full export -> import into dst.
    full_pack = src.export_pack([v1])
    rep1 = dst.import_pack(full_pack)
    assert rep1.imported == 3
    assert rep1.pack_name is not None and rep1.pack_name.endswith(".pack")
    assert dst.get(b1) == b"alpha" * 200
    assert Version.decode(dst.get(v1)).tree == t1_raw

    # Idempotent re-import succeeds.
    assert dst.import_pack(full_pack) == rep1

    # Incremental delta export (v2 minus v1) excludes v1's subtree.
    delta_missing = src.missing_objects([v2], have_roots=[v1])
    assert b1 not in delta_missing
    assert b2 in delta_missing
    assert v2 in delta_missing
    assert delta_missing[-1] == v2

    delta_pack = src.export_pack([v2], have_roots=[v1])
    rep2 = dst.import_pack(delta_pack)
    assert rep2.imported == 3
    assert dst.get(b2) == b"beta" * 200
    assert Version.decode(dst.get(v2)).parents == (v1_raw,)


def test_import_pack_internal_dict_and_delta_and_refusals(tmp_path: Path) -> None:
    eng = ObjectEngine.create(tmp_path / "eng")

    # Self-contained pack with ZSTD_DICT and ZSTD_DELTA (delta before base!).
    samples = [b"common-header-" + f"item-{i:04d}-".encode() * 40 for i in range(8)]
    dict_bytes = train_dictionary(samples, dict_size=2048)
    dict_d = compute_digest_bytes(dict_bytes, "sha256")
    base_bytes = b"prefix-base-" * 80
    base_d = compute_digest_bytes(base_bytes, "sha256")
    derived_bytes = base_bytes + b"-tail-extension"
    derived_d = compute_digest_bytes(derived_bytes, "sha256")
    sample_bytes = samples[0]
    sample_d = compute_digest_bytes(sample_bytes, "sha256")

    dict_pack, _idx, _pd = build_pack_and_idx(
        [
            PackInputEntry(
                digest=derived_d,
                payload=compress_zstd_delta(derived_bytes, base_bytes),
                plain_size=len(derived_bytes),
                encoding=ENCODING_ZSTD_DELTA,
                ref_digest=base_d,
            ),
            PackInputEntry(
                digest=sample_d,
                payload=compress_zstd_dict(sample_bytes, dict_bytes),
                plain_size=len(sample_bytes),
                encoding=ENCODING_ZSTD_DICT,
                ref_digest=dict_d,
            ),
            PackInputEntry(
                digest=base_d,
                payload=compress_zstd(base_bytes),
                plain_size=len(base_bytes),
                encoding=ENCODING_ZSTD,
            ),
            PackInputEntry(
                digest=dict_d,
                payload=dict_bytes,
                plain_size=len(dict_bytes),
                encoding=ENCODING_PLAIN,
            ),
        ],
        algorithm="sha256",
    )
    rep = import_pack(eng, dict_pack)
    assert rep.imported == 4
    assert eng.get(derived_d) == derived_bytes
    assert eng.get(sample_d) == sample_bytes

    # Truncated header (valid trailer over short body).
    short_hdr = b"SRPACK" + compute_digest_bytes(b"SRPACK", "sha256")
    with pytest.raises(FormatError) as exc:
        import_pack(eng, short_hdr)
    assert exc.value.code == "truncated"

    # Bad magic.
    with pytest.raises(FormatError) as exc:
        import_pack(eng, _raw_pack([], magic=b"BADMAG\x00\x01"))
    assert exc.value.code == "bad_magic"

    # Unsupported flags.
    with pytest.raises(FormatError) as exc:
        import_pack(eng, _raw_pack([], flags=1))
    assert exc.value.code == "unsupported_flags"

    # Trailing bytes after entry count.
    with pytest.raises(FormatError) as exc:
        import_pack(eng, _raw_pack([], trailing=b"extra"))
    assert exc.value.code == "trailing_bytes"

    # Trailer mismatch.
    with pytest.raises(FormatError) as exc:
        import_pack(eng, dict_pack[:-1] + bytes([dict_pack[-1] ^ 0xFF]))
    assert exc.value.code == "trailer_mismatch"

    # External / unresolved delta base refused.
    ext_pack = _raw_pack(
        [
            (
                0,
                ENCODING_ZSTD_DELTA,
                len(derived_bytes),
                b"\xee" * 32,
                compress_zstd_delta(derived_bytes, base_bytes),
            )
        ]
    )
    with pytest.raises(FormatError) as exc:
        import_pack(eng, ext_pack)
    assert exc.value.code == "missing_ref_target"

    # Decompressed length mismatch.
    bad_len_pack = _raw_pack([(0, ENCODING_PLAIN, 99, None, b"short")])
    with pytest.raises(FormatError) as exc:
        import_pack(eng, bad_len_pack)
    assert exc.value.code == "size_mismatch"

    # Corrupt zstd frame.
    bad_zstd_pack = _raw_pack([(0, ENCODING_ZSTD, 10, None, b"not-zstd")])
    with pytest.raises(FormatError) as exc:
        import_pack(eng, bad_zstd_pack)
    assert exc.value.code == "compression_error"

    # Duplicate entry digest.
    dup_pack = _raw_pack(
        [
            (0, ENCODING_PLAIN, 3, None, b"dup"),
            (0, ENCODING_PLAIN, 3, None, b"dup"),
        ]
    )
    with pytest.raises(FormatError) as exc:
        import_pack(eng, dup_pack)
    assert exc.value.code == "duplicate_entry"

    # Corrupt structured SRV1 object refused.
    bad_srv1 = cbor.encode([b"SRV1", b"wrong-arity"])
    bad_struct_pack = _raw_pack([(1, ENCODING_PLAIN, len(bad_srv1), None, bad_srv1)])
    with pytest.raises(FormatError) as exc:
        import_pack(eng, bad_struct_pack)
    assert exc.value.code == "wrong_arity"
