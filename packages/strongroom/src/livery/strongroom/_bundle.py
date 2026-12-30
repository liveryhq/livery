"""Missing-closure delta discovery and self-contained `.pack` streaming."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final, cast

from livery.strongroom._errors import FormatError
from livery.strongroom._formats._annotation import Annotation
from livery.strongroom._formats._blake3 import DIGEST_SIZE, compute_digest_bytes
from livery.strongroom._formats._compression import (
    ENCODING_PLAIN,
    ENCODING_ZSTD,
    ENCODING_ZSTD_DICT,
    compress_with_bypass,
    decompress_zstd,
    decompress_zstd_delta,
    decompress_zstd_dict,
)
from livery.strongroom._formats._pack import (
    KNOWN_PACK_FLAGS,
    MAGIC_PACK,
    PACK_HEADER_STRUCT,
    IdxEntry,
    PackInputEntry,
    _build_idx_from_rows,
    _read_pack_record_at,
    _verify_trailer,
    build_pack_and_idx,
    crc32c,
)
from livery.strongroom._formats._prolly import (
    SCHEMA_BLOB_MAP,
    SCHEMA_DIRECTORY,
    SCHEMA_GENERIC,
    SCHEMA_REFS,
    ProllyInternal,
    ProllyLeaf,
    decode_prolly_node,
)
from livery.strongroom._formats._recipe import (
    ChunkSeg,
    Recipe,
    SliceSeg,
    SpanSeg,
)
from livery.strongroom._formats._tree import Tree, TreeEntry
from livery.strongroom._formats._version import Version
from livery.strongroom._objects import (
    KIND_HINT_STRUCTURED,
    ObjectEngine,
    detect_kind_hint,
)
from livery.strongroom._sweep import _enqueue_entry, walk_reachable

_PRESENT_LOCATIONS: Final[frozenset[str]] = frozenset({"unsealed", "packed", "loose"})

_STRUCTURED_DECODERS: Final[dict[bytes, Callable[[bytes], object]]] = {
    b"SRV1": Version.decode,
    b"SRT1": Tree.decode,
    b"SRP1": decode_prolly_node,
    b"SRR1": Recipe.decode,
    b"SRA1": Annotation.decode,
}


@dataclass(frozen=True)
class ImportReport:
    """Result summary returned by `import_pack`."""

    imported: int
    pack_name: str | None


def _check_digest(digest: bytes, name: str) -> None:
    if type(digest) is not bytes or len(digest) != DIGEST_SIZE:
        raise FormatError(
            f"{name} must be a {DIGEST_SIZE}-byte raw digest",
            code="invalid_digest",
        )


def _validate_structured(data: bytes) -> None:
    if detect_kind_hint(data) == KIND_HINT_STRUCTURED:
        _STRUCTURED_DECODERS[data[2:6]](data)


def _child_digests(engine: ObjectEngine, data: bytes) -> list[bytes]:
    if detect_kind_hint(data) != KIND_HINT_STRUCTURED:
        return []
    magic = data[2:6]
    if magic == b"SRV1":
        ver = Version.decode(data)
        out = [ver.tree, *ver.parents, *ver.attachments.values()]
        if ver.receipt is not None:
            out.append(ver.receipt)
        return out
    if magic == b"SRT1":
        tree = Tree.decode(data)
        work: list[tuple[bytes, str]] = []
        for entry in tree.entries:
            _enqueue_entry(entry, work)
        return [d for d, _kind in work]
    if magic == b"SRP1":
        node = decode_prolly_node(data)
        if isinstance(node, ProllyInternal):
            return [child.child for child in node.children]
        assert isinstance(node, ProllyLeaf)
        if node.schema_id == SCHEMA_DIRECTORY:
            dir_work: list[tuple[bytes, str]] = []
            for k_bytes, v_raw in node.entries:
                _enqueue_entry(TreeEntry.from_prolly_entry(k_bytes, v_raw), dir_work)
            return [d for d, _kind in dir_work]
        if node.schema_id == SCHEMA_REFS:
            refs_out: list[bytes] = []
            for _k, v_raw in node.entries:
                if type(v_raw) is bytes:
                    refs_out.append(v_raw)
                else:
                    assert type(v_raw) is list
                    refs_out.extend(item for item in v_raw if type(item) is bytes)
            return refs_out
        if node.schema_id == SCHEMA_BLOB_MAP:
            return [cast(bytes, v_raw) for _k, v_raw in node.entries]
        assert node.schema_id == SCHEMA_GENERIC
        return [
            v_raw
            for _k, v_raw in node.entries
            if type(v_raw) is bytes
            and len(v_raw) == DIGEST_SIZE
            and engine.stat(v_raw).location in _PRESENT_LOCATIONS
        ]
    if magic == b"SRR1":
        recipe = Recipe.decode(data)
        return [
            seg.digest
            for seg in recipe.segments
            if isinstance(seg, (ChunkSeg, SliceSeg, SpanSeg))
        ]
    ann = Annotation.decode(data)
    return [ann.target]


def missing_objects(
    engine: ObjectEngine,
    want_roots: Sequence[bytes],
    *,
    have_roots: Sequence[bytes] = (),
) -> tuple[bytes, ...]:
    """Return digests reachable from *want_roots* but not from *have_roots*.

    Walks *want_roots* in deterministic post-order DFS (children before parents)
    so imported packs can be validated bottom-up, immediately pruning any digest
    already in the local *have* closure or already visited.
    """
    for root in want_roots:
        _check_digest(root, "want_roots[]")
    for root in have_roots:
        _check_digest(root, "have_roots[]")

    have: set[bytes] = set()
    present_have = [
        (root, "any_node")
        for root in have_roots
        if engine.stat(root).location in _PRESENT_LOCATIONS
    ]
    if present_have:
        walked, _bitset = walk_reachable(
            engine,
            present_have,
            midx=None,
            allow_missing=True,
        )
        have = {d for d in walked if engine.stat(d).location in _PRESENT_LOCATIONS}

    seen: set[bytes] = set()
    order: list[bytes] = []
    stack: list[tuple[bytes, bool]] = [(root, False) for root in reversed(want_roots)]
    while stack:
        digest, expanded = stack.pop()
        if expanded:
            order.append(digest)
            continue
        if digest in have or digest in seen:
            continue
        seen.add(digest)
        data = engine.get(digest)
        stack.append((digest, True))
        for child in reversed(_child_digests(engine, data)):
            if child not in have and child not in seen:
                stack.append((child, False))
    return tuple(order)


def export_pack(
    engine: ObjectEngine,
    want_roots: Sequence[bytes],
    *,
    have_roots: Sequence[bytes] = (),
) -> bytes:
    """Export a self-contained `.pack` for objects in *want_roots* minus *have_roots*.

    Emits zero external delta base references. When nothing is missing, returns
    a valid 0-entry `.pack` with trailer digest.
    """
    engine.seal()
    missing = missing_objects(engine, want_roots, have_roots=have_roots)
    entries: list[PackInputEntry] = []
    for digest in missing:
        data = engine.get(digest)
        encoding, payload = compress_with_bypass(
            data,
            level=engine.policy.zstd_level,
            min_savings_pct=engine.policy.min_savings_pct,
        )
        entries.append(
            PackInputEntry(
                digest=digest,
                payload=payload,
                plain_size=len(data),
                kind_hint=detect_kind_hint(data),
                encoding=encoding,
            )
        )
    pack_bytes, _idx_bytes, _pack_digest = build_pack_and_idx(
        entries, algorithm=engine.manifest.algorithm
    )
    return pack_bytes


def import_pack(engine: ObjectEngine, pack_bytes: bytes) -> ImportReport:
    """Verify and import a self-contained `.pack` into *engine*.

    Validates the pack header, trailer digest, record framing, payload
    decompression (refusing unresolved or external delta bases), content digests,
    and structured node encodings before writing `.pack`/`.idx` and rebuilding
    `index/midx`.
    """
    algorithm = engine.manifest.algorithm
    body = _verify_trailer(pack_bytes, algorithm, "pack")
    if len(body) < PACK_HEADER_STRUCT.size:
        raise FormatError("pack header is truncated", code="truncated")
    magic, flags, reserved, count = PACK_HEADER_STRUCT.unpack_from(body, 0)
    if magic != MAGIC_PACK:
        raise FormatError("pack magic must be b'SRPACK\\x00\\x01'", code="bad_magic")
    if flags != KNOWN_PACK_FLAGS or reserved != 0:
        raise FormatError(
            f"pack has unsupported flags {flags:#x} or reserved {reserved:#x}",
            code="unsupported_flags",
        )

    raw_records: list[tuple[int, int, int, bytes | None, bytes]] = []
    offset = PACK_HEADER_STRUCT.size
    for _ in range(count):
        _kind_hint, encoding, plain_size, ref_digest, payload, next_offset = (
            _read_pack_record_at(pack_bytes, len(body), offset)
        )
        raw_records.append((offset, encoding, plain_size, ref_digest, payload))
        offset = next_offset
    if offset != len(body):
        raise FormatError(
            "pack contains trailing bytes after entry count", code="trailing_bytes"
        )

    if count == 0:
        return ImportReport(imported=0, pack_name=None)

    resolved: dict[bytes, bytes] = {}
    rows_by_idx: dict[int, IdxEntry] = {}
    pending = list(range(count))
    while pending:
        progressed = False
        next_pending: list[int] = []
        for idx_pos in pending:
            entry_offset, encoding, plain_size, ref_digest, payload = raw_records[
                idx_pos
            ]
            if encoding == ENCODING_PLAIN:
                plain = payload
            elif encoding == ENCODING_ZSTD:
                plain = decompress_zstd(payload)
            else:
                if ref_digest is None or ref_digest not in resolved:
                    next_pending.append(idx_pos)
                    continue
                ref_bytes = resolved[ref_digest]
                if encoding == ENCODING_ZSTD_DICT:
                    plain = decompress_zstd_dict(payload, ref_bytes)
                else:
                    plain = decompress_zstd_delta(payload, ref_bytes)
            if len(plain) != plain_size:
                raise FormatError(
                    "pack entry decompressed length mismatch", code="size_mismatch"
                )
            digest = compute_digest_bytes(plain, algorithm)
            if digest in resolved:
                raise FormatError(
                    "pack contains duplicate entry digest", code="duplicate_entry"
                )
            _validate_structured(plain)
            resolved[digest] = plain
            rows_by_idx[idx_pos] = IdxEntry(
                digest=digest,
                offset=entry_offset,
                plain_size=plain_size,
                crc32c=crc32c(payload),
                encoding=encoding,
                flags=0,
            )
            progressed = True
        if not progressed:
            raise FormatError(
                "pack has unresolvable or external dict/delta references",
                code="missing_ref_target",
            )
        pending = next_pending

    pack_digest = pack_bytes[-DIGEST_SIZE:]
    idx_bytes = _build_idx_from_rows(
        [rows_by_idx[i] for i in range(count)],
        pack_digest,
        algorithm=algorithm,
    )
    pack_name = f"{pack_digest.hex()}.pack"
    idx_name = f"{pack_digest.hex()}.idx"
    with engine.writer_lease(), engine._seal_lock:
        engine._pack_dir.mkdir(parents=True, exist_ok=True)
        engine._local.put(f"objects/pack/{pack_name}", pack_bytes, if_none_match=True)
        engine._local.put(f"objects/pack/{idx_name}", idx_bytes, if_none_match=True)
        engine._rebuild_midx_locked()
    return ImportReport(imported=count, pack_name=pack_name)


__all__ = ["ImportReport", "export_pack", "import_pack", "missing_objects"]
