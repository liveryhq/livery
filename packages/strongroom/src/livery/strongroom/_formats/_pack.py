r"""Binary `.pack` (`SRPACK\x00\x01`) and `.idx` (`SRPIDX\x00\x01`) codecs."""

from __future__ import annotations

import bisect
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from livery.strongroom._errors import FormatError
from livery.strongroom._formats._blake3 import DIGEST_SIZE, compute_digest_bytes
from livery.strongroom._formats._compression import (
    ENCODING_PLAIN,
    ENCODING_ZSTD,
    ENCODING_ZSTD_DELTA,
    ENCODING_ZSTD_DICT,
    VALID_ENCODINGS,
    decompress_zstd,
    decompress_zstd_delta,
    decompress_zstd_dict,
)

MAGIC_PACK: Final = b"SRPACK\x00\x01"
MAGIC_IDX: Final = b"SRPIDX\x00\x01"
FLAG_ENCRYPTED_INDEX: Final = 0x0001
KNOWN_PACK_FLAGS: Final = 0
ENTRY_ALIGN: Final = 8
PACK_HEADER_STRUCT: Final = struct.Struct(">8sHHI")
IDX_HEADER_STRUCT: Final = struct.Struct(">8sHHI")
IDX_ENTRY_STRUCT: Final = struct.Struct(">QQIBBH")
FANOUT_SIZE: Final = 256
FANOUT_BYTES: Final = FANOUT_SIZE * 4

# Precomputed Castagnoli CRC32C table (polynomial 0x82F63B78, reflected).
_CRC32C_POLY: Final = 0x82F63B78


def _make_crc32c_table() -> tuple[int, ...]:
    table: list[int] = []
    for i in range(256):
        crc = i
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ _CRC32C_POLY
            else:
                crc >>= 1
        table.append(crc)
    return tuple(table)


_CRC32C_TABLE: Final[tuple[int, ...]] = _make_crc32c_table()


def crc32c(data: bytes) -> int:
    """Compute the Castagnoli CRC-32C checksum of *data*."""
    crc = 0xFFFFFFFF
    table = _CRC32C_TABLE
    for byte in data:
        crc = table[(crc ^ byte) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


@dataclass(frozen=True)
class PackInputEntry:
    """One entry prepared for packing into a `.pack` file."""

    digest: bytes
    payload: bytes
    plain_size: int
    kind_hint: int = 0
    encoding: int = ENCODING_PLAIN
    ref_digest: bytes | None = None
    flags: int = 0

    def __post_init__(self) -> None:
        if type(self.digest) is not bytes or len(self.digest) != DIGEST_SIZE:
            raise FormatError(
                "pack entry digest must be 32 bytes", code="invalid_digest"
            )
        if self.encoding not in VALID_ENCODINGS:
            raise FormatError(
                f"unknown pack entry encoding {self.encoding!r}",
                code="unknown_encoding",
            )
        if self.encoding in (ENCODING_ZSTD_DICT, ENCODING_ZSTD_DELTA):
            if (
                type(self.ref_digest) is not bytes
                or len(self.ref_digest) != DIGEST_SIZE
            ):
                raise FormatError(
                    "dict/delta pack entry requires a 32-byte ref_digest",
                    code="missing_ref_target",
                )
        elif self.ref_digest is not None:
            raise FormatError(
                "plain/zstd pack entry must not carry ref_digest",
                code="invalid_format",
            )
        if self.plain_size < 0 or self.flags != 0:
            raise FormatError(
                "pack entry plain_size must be >= 0 and flags must be 0",
                code="unsupported_flags" if self.flags != 0 else "out_of_range",
            )


@dataclass(frozen=True)
class IdxEntry:
    """One index row pointing into a `.pack` file."""

    digest: bytes
    offset: int
    plain_size: int
    crc32c: int
    encoding: int
    flags: int


@dataclass(frozen=True)
class PackIndex:
    """Parsed `.idx` container bound to a single `.pack` file."""

    pack_digest: bytes
    fanout: tuple[int, ...]
    digests: tuple[bytes, ...]
    rows: tuple[tuple[int, int, int, int, int], ...]

    def lookup(self, digest: bytes) -> IdxEntry | None:
        """Look up *digest* in O(log(N / 256)) using the 256-entry fanout."""
        if len(digest) != DIGEST_SIZE:
            raise FormatError("lookup digest must be 32 bytes", code="invalid_digest")
        bucket = digest[0]
        lo = 0 if bucket == 0 else self.fanout[bucket - 1]
        hi = self.fanout[bucket]
        pos = bisect.bisect_left(self.digests, digest, lo, hi)
        if pos < hi and self.digests[pos] == digest:
            offset, plain_size, checksum, encoding, flags = self.rows[pos]
            return IdxEntry(
                digest=digest,
                offset=offset,
                plain_size=plain_size,
                crc32c=checksum,
                encoding=encoding,
                flags=flags,
            )
        return None


def _pad_len(length: int) -> int:
    rem = length % ENTRY_ALIGN
    return 0 if rem == 0 else ENTRY_ALIGN - rem


def _verify_trailer(data: bytes, algorithm: str, where: str) -> bytes:
    if len(data) < DIGEST_SIZE:
        raise FormatError(
            f"{where} is truncated before trailer digest", code="truncated"
        )
    body = data[:-DIGEST_SIZE]
    trailer = data[-DIGEST_SIZE:]
    expected = compute_digest_bytes(body, algorithm)
    if trailer != expected:
        raise FormatError(f"{where} trailer digest mismatch", code="trailer_mismatch")
    return body


def build_pack_and_idx(
    entries: Sequence[PackInputEntry],
    *,
    algorithm: str = "sha256",
) -> tuple[bytes, bytes, bytes]:
    """Build `(pack_bytes, idx_bytes, pack_digest)` from *entries*.

    Entries are validated for uniqueness and same-pack reference presence
    before emitting aligned records and the trailer digest.
    """
    present: set[bytes] = set()
    for entry in entries:
        if entry.digest in present:
            raise FormatError(
                "duplicate digest in pack entries", code="duplicate_entry"
            )
        present.add(entry.digest)
    for entry in entries:
        if entry.ref_digest is not None and entry.ref_digest not in present:
            raise FormatError(
                "pack dict/delta ref_digest is missing from the same pack",
                code="missing_ref_target",
            )

    pack_buf = bytearray()
    pack_buf.extend(PACK_HEADER_STRUCT.pack(MAGIC_PACK, 0, 0, len(entries)))
    idx_rows: list[IdxEntry] = []

    for entry in entries:
        offset = len(pack_buf)
        has_ref = entry.ref_digest is not None
        header = bytearray()
        header.extend(
            struct.pack(
                ">BBBBQQ",
                entry.kind_hint & 0xFF,
                entry.encoding,
                entry.flags,
                1 if has_ref else 0,
                entry.plain_size,
                len(entry.payload),
            )
        )
        if entry.ref_digest is not None:
            header.extend(entry.ref_digest)
        raw_entry = bytes(header) + entry.payload
        checksum = crc32c(entry.payload)
        pad = _pad_len(len(raw_entry))
        pack_buf.extend(raw_entry)
        if pad:
            pack_buf.extend(b"\x00" * pad)
        idx_rows.append(
            IdxEntry(
                digest=entry.digest,
                offset=offset,
                plain_size=entry.plain_size,
                crc32c=checksum,
                encoding=entry.encoding,
                flags=entry.flags,
            )
        )

    pack_trailer = compute_digest_bytes(bytes(pack_buf), algorithm)
    pack_buf.extend(pack_trailer)
    pack_bytes = bytes(pack_buf)
    idx_bytes = _build_idx_from_rows(idx_rows, pack_trailer, algorithm=algorithm)
    return (pack_bytes, idx_bytes, pack_trailer)


def _build_idx_from_rows(
    rows: Sequence[IdxEntry],
    pack_digest: bytes,
    *,
    algorithm: str = "sha256",
) -> bytes:
    ordered = sorted(rows, key=lambda row: row.digest)
    fanout = [0] * FANOUT_SIZE
    for row in ordered:
        fanout[row.digest[0]] += 1
    running = 0
    for i in range(FANOUT_SIZE):
        running += fanout[i]
        fanout[i] = running
    buf = bytearray()
    buf.extend(IDX_HEADER_STRUCT.pack(MAGIC_IDX, 0, 0, len(ordered)))
    buf.extend(pack_digest)
    buf.extend(struct.pack(f">{FANOUT_SIZE}I", *fanout))
    for row in ordered:
        buf.extend(row.digest)
    for row in ordered:
        buf.extend(
            IDX_ENTRY_STRUCT.pack(
                row.offset,
                row.plain_size,
                row.crc32c,
                row.encoding,
                row.flags,
                0,
            )
        )
    buf.extend(compute_digest_bytes(bytes(buf), algorithm))
    return bytes(buf)


def decode_idx(data: bytes, *, algorithm: str = "sha256") -> PackIndex:
    """Decode and verify an `.idx` binary file."""
    body = _verify_trailer(data, algorithm, "idx")
    header_end = IDX_HEADER_STRUCT.size
    if len(body) < header_end + DIGEST_SIZE + FANOUT_BYTES:
        raise FormatError("idx header is truncated", code="truncated")
    magic, flags, reserved, count = IDX_HEADER_STRUCT.unpack_from(body, 0)
    if magic != MAGIC_IDX:
        raise FormatError("idx magic must be b'SRPIDX\\x00\\x01'", code="bad_magic")
    if flags != 0 or reserved != 0:
        raise FormatError(
            f"idx has unsupported flags {flags:#x} or reserved {reserved:#x}",
            code="unsupported_flags",
        )
    pack_digest = body[header_end : header_end + DIGEST_SIZE]
    fanout_off = header_end + DIGEST_SIZE
    fanout = struct.unpack_from(f">{FANOUT_SIZE}I", body, fanout_off)
    prev_f = 0
    for value in fanout:
        if value < prev_f:
            raise FormatError(
                "idx fanout table is not monotonic", code="unsorted_entries"
            )
        prev_f = value
    if fanout[-1] != count:
        raise FormatError(
            "idx fanout final entry does not match entry count", code="size_mismatch"
        )
    digests_off = fanout_off + FANOUT_BYTES
    rows_off = digests_off + count * DIGEST_SIZE
    expected_len = rows_off + count * IDX_ENTRY_STRUCT.size
    if len(body) != expected_len:
        raise FormatError(
            "idx body length does not match entry count", code="size_mismatch"
        )
    digests: list[bytes] = []
    prev_d: bytes | None = None
    for i in range(count):
        d = body[digests_off + i * DIGEST_SIZE : digests_off + (i + 1) * DIGEST_SIZE]
        if prev_d is not None and d <= prev_d:
            raise FormatError(
                "idx digests must be strictly sorted and unique",
                code="unsorted_entries",
            )
        digests.append(d)
        prev_d = d
    rows: list[tuple[int, int, int, int, int]] = []
    for i in range(count):
        offset, plain_size, checksum, encoding, row_flags, row_reserved = (
            IDX_ENTRY_STRUCT.unpack_from(body, rows_off + i * IDX_ENTRY_STRUCT.size)
        )
        if encoding not in VALID_ENCODINGS or row_flags != 0 or row_reserved != 0:
            raise FormatError(
                "idx row contains invalid encoding or reserved flags",
                code="unsupported_flags"
                if encoding in VALID_ENCODINGS
                else "unknown_encoding",
            )
        rows.append((offset, plain_size, checksum, encoding, row_flags))
    return PackIndex(
        pack_digest=pack_digest,
        fanout=fanout,
        digests=tuple(digests),
        rows=tuple(rows),
    )


def decode_pack_entry_header(
    data: bytes, offset: int = 0, *, end: int | None = None
) -> tuple[int, int, int, bytes | None, int, int]:
    """Decode pack header into `(kind, enc, plain_size, ref, pay_off, pay_len)`."""
    limit = len(data) if end is None else end
    if offset < 0 or offset + 20 > limit:
        raise FormatError(
            f"pack entry header at offset {offset} is truncated", code="truncated"
        )
    kind_hint, encoding, flags, has_ref, plain_size, payload_len = struct.unpack_from(
        ">BBBBQQ", data, offset
    )
    if encoding not in VALID_ENCODINGS:
        raise FormatError(
            f"pack entry header at offset {offset} has invalid encoding {encoding}",
            code="unknown_kind",
        )
    if flags != 0:
        raise FormatError(
            f"pack entry header at offset {offset} has unsupported flags {flags:#x}",
            code="unsupported_flags",
        )
    if has_ref not in (0, 1):
        raise FormatError(
            f"pack entry header at offset {offset} has invalid has_ref {has_ref}"
            " (expected 0 or 1)",
            code="invalid_format",
        )
    cursor = offset + 20
    ref_digest: bytes | None = None
    if has_ref == 1:
        if cursor + DIGEST_SIZE > limit:
            raise FormatError(
                f"pack entry ref_digest at offset {offset} is truncated",
                code="truncated",
            )
        ref_digest = data[cursor : cursor + DIGEST_SIZE]
        cursor += DIGEST_SIZE
    return (kind_hint, encoding, plain_size, ref_digest, cursor, payload_len)


def _read_pack_record_at(
    pack_data: bytes,
    body_len: int,
    offset: int,
) -> tuple[int, int, int, bytes | None, bytes, int]:
    if offset < PACK_HEADER_STRUCT.size or offset + 20 > body_len:
        raise FormatError("pack entry offset is out of bounds", code="out_of_range")
    kind_hint, encoding, plain_size, ref_digest, cursor, payload_len = (
        decode_pack_entry_header(pack_data, offset, end=body_len)
    )
    payload_end = cursor + payload_len
    if payload_end > body_len:
        raise FormatError("pack entry payload is truncated", code="truncated")
    payload = pack_data[cursor:payload_end]
    raw_len = payload_end - offset
    pad = _pad_len(raw_len)
    next_offset = payload_end + pad
    if next_offset > body_len:
        raise FormatError("pack entry padding is truncated", code="truncated")
    if pad and pack_data[payload_end:next_offset] != b"\x00" * pad:
        raise FormatError("pack entry padding is non-zero", code="invalid_format")
    return (kind_hint, encoding, plain_size, ref_digest, payload, next_offset)


def pack_read_entry(
    pack_data: bytes,
    offset: int,
    *,
    expected_digest: bytes | None = None,
    idx: PackIndex | None = None,
    algorithm: str = "sha256",
    _depth: int = 0,
) -> bytes:
    """Read and decompress one entry at *offset* inside *pack_data*."""
    if _depth > 16:
        raise FormatError(
            "pack delta reference chain exceeds maximum depth", code="max_depth"
        )
    if len(pack_data) < PACK_HEADER_STRUCT.size + DIGEST_SIZE:
        raise FormatError("pack file is truncated", code="truncated")
    magic, flags, reserved, _count = PACK_HEADER_STRUCT.unpack_from(pack_data, 0)
    if magic != MAGIC_PACK or flags != KNOWN_PACK_FLAGS or reserved != 0:
        raise FormatError(
            "pack header magic or flags are invalid",
            code="bad_magic" if magic != MAGIC_PACK else "unsupported_flags",
        )
    body_len = len(pack_data) - DIGEST_SIZE
    _kind, encoding, plain_size, ref_digest, payload, _next = _read_pack_record_at(
        pack_data, body_len, offset
    )
    if encoding == ENCODING_PLAIN:
        plain = payload
    elif encoding == ENCODING_ZSTD:
        plain = decompress_zstd(payload)
    else:
        if ref_digest is None or idx is None:
            raise FormatError(
                "dict/delta pack entry requires ref_digest and pack index",
                code="missing_ref_target",
            )
        ref_row = idx.lookup(ref_digest)
        if ref_row is None:
            raise FormatError(
                "pack dict/delta ref_digest not found in pack index",
                code="missing_ref_target",
            )
        ref_bytes = pack_read_entry(
            pack_data,
            ref_row.offset,
            expected_digest=ref_digest,
            idx=idx,
            algorithm=algorithm,
            _depth=_depth + 1,
        )
        if encoding == ENCODING_ZSTD_DICT:
            plain = decompress_zstd_dict(payload, ref_bytes)
        else:
            plain = decompress_zstd_delta(payload, ref_bytes)
    if len(plain) != plain_size:
        raise FormatError(
            "pack entry decompressed length mismatch", code="size_mismatch"
        )
    if expected_digest is not None:
        actual = compute_digest_bytes(plain, algorithm)
        if actual != expected_digest:
            raise FormatError(
                "pack entry content digest mismatch", code="invalid_digest"
            )
    return plain


def rebuild_idx_from_pack(
    pack_data: bytes,
    *,
    algorithm: str = "sha256",
) -> bytes:
    """Verify a `.pack` file end-to-end and reconstruct its `.idx` bytes."""
    body = _verify_trailer(pack_data, algorithm, "pack")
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
    pack_digest = pack_data[-DIGEST_SIZE:]
    # First pass: collect raw records and verify offsets/padding/checksums.
    raw_records: list[tuple[int, int, int, bytes | None, bytes]] = []
    offset = PACK_HEADER_STRUCT.size
    for _ in range(count):
        _kind_hint, encoding, plain_size, ref_digest, payload, next_offset = (
            _read_pack_record_at(pack_data, len(body), offset)
        )
        raw_records.append((offset, encoding, plain_size, ref_digest, payload))
        offset = next_offset
    if offset != len(body):
        raise FormatError(
            "pack contains trailing bytes after entry count", code="trailing_bytes"
        )

    # Resolve plain/zstd first, then dict/delta referencing already-resolved digests.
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
                "pack has unresolvable or cyclic dict/delta references",
                code="missing_ref_target",
            )
        pending = next_pending

    return _build_idx_from_rows(
        [rows_by_idx[i] for i in range(count)],
        pack_digest,
        algorithm=algorithm,
    )
