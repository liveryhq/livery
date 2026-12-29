r"""Multi-pack and verified-loose index (`SRMIDX\x00\x01`) and `verified.log`."""

from __future__ import annotations

import bisect
import struct
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Final

from livery.strongroom._errors import FormatError
from livery.strongroom._formats._blake3 import DIGEST_SIZE, compute_digest_bytes
from livery.strongroom._formats._pack import crc32c

MAGIC_MIDX: Final = b"SRMIDX\x00\x01"
MIDX_HEADER_STRUCT: Final = struct.Struct(">8sHHI")
MIDX_ENTRY_STRUCT: Final = struct.Struct(">IQQBBH")
MIDX_FANOUT_SIZE: Final = 256
MIDX_FANOUT_BYTES: Final = MIDX_FANOUT_SIZE * 4
LOOSE_PACK_ID: Final = 0
VLOG_PREFIX_STRUCT: Final = struct.Struct(">32sQB")
VLOG_CRC_STRUCT: Final = struct.Struct(">I")
VLOG_RECORD_SIZE: Final = VLOG_PREFIX_STRUCT.size + VLOG_CRC_STRUCT.size


@dataclass(frozen=True)
class MidxRecord:
    """One object location in `midx` (`pack_id = 0` marks verified loose files)."""

    digest: bytes
    pack_id: int
    offset_or_size: int
    plain_size: int
    kind_hint: int = 0
    flags: int = 0

    def __post_init__(self) -> None:
        if type(self.digest) is not bytes or len(self.digest) != DIGEST_SIZE:
            raise FormatError("midx digest must be 32 bytes", code="invalid_digest")
        if type(self.pack_id) is not int or self.pack_id < 0:
            raise FormatError("midx pack_id must be non-negative", code="out_of_range")
        if self.offset_or_size < 0 or self.plain_size < 0:
            raise FormatError(
                "midx offset_or_size and plain_size must be non-negative",
                code="out_of_range",
            )
        if self.pack_id == LOOSE_PACK_ID and self.offset_or_size != self.plain_size:
            raise FormatError(
                "loose midx record must have offset_or_size == plain_size",
                code="size_mismatch",
            )
        if self.flags != 0:
            raise FormatError(
                "midx record flags must be 0",
                code="unsupported_flags",
            )


@dataclass(frozen=True)
class MultiPackIndex:
    """Decoded `midx` table supporting O(1) 8-bit bucket narrowing and ordinals."""

    pack_names: tuple[str, ...]
    fanout: tuple[int, ...]
    digests: tuple[bytes, ...]
    rows: tuple[tuple[int, int, int, int, int], ...]

    def ordinal(self, digest: bytes) -> int | None:
        """Return the dense ordinal index of *digest*, or `None` if absent."""
        if len(digest) != DIGEST_SIZE:
            raise FormatError("lookup digest must be 32 bytes", code="invalid_digest")
        bucket = digest[0]
        lo = 0 if bucket == 0 else self.fanout[bucket - 1]
        hi = self.fanout[bucket]
        pos = bisect.bisect_left(self.digests, digest, lo, hi)
        if pos < hi and self.digests[pos] == digest:
            return pos
        return None

    def lookup(self, digest: bytes) -> MidxRecord | None:
        """Look up *digest* and return its `MidxRecord`, or `None`."""
        pos = self.ordinal(digest)
        if pos is None:
            return None
        pack_id, offset_or_size, plain_size, kind_hint, flags = self.rows[pos]
        return MidxRecord(
            digest=digest,
            pack_id=pack_id,
            offset_or_size=offset_or_size,
            plain_size=plain_size,
            kind_hint=kind_hint,
            flags=flags,
        )

    def iter_entries(self) -> Iterator[MidxRecord]:
        """Yield all indexed records in sorted digest order."""
        for digest, row in zip(self.digests, self.rows, strict=True):
            pack_id, offset_or_size, plain_size, kind_hint, flags = row
            yield MidxRecord(
                digest=digest,
                pack_id=pack_id,
                offset_or_size=offset_or_size,
                plain_size=plain_size,
                kind_hint=kind_hint,
                flags=flags,
            )


def build_midx(
    pack_names: Sequence[str],
    records: Sequence[MidxRecord],
    *,
    algorithm: str = "sha256",
) -> bytes:
    r"""Build a deterministic `SRMIDX\x00\x01` binary file."""
    if len(pack_names) > 0xFFFF:
        raise FormatError("midx pack_names exceeds 65535 entries", code="out_of_range")
    for name in pack_names:
        if not name or not isinstance(name, str):
            raise FormatError(
                "midx pack names must be non-empty strings", code="invalid_format"
            )
    max_pack_id = len(pack_names)
    ordered = sorted(records, key=lambda rec: rec.digest)
    prev: bytes | None = None
    fanout = [0] * MIDX_FANOUT_SIZE
    for rec in ordered:
        if rec.pack_id > max_pack_id:
            raise FormatError(
                f"midx record references unknown pack_id {rec.pack_id}",
                code="out_of_range",
            )
        if prev is not None and rec.digest == prev:
            raise FormatError(
                "midx records contain duplicate digest", code="duplicate_entry"
            )
        prev = rec.digest
        fanout[rec.digest[0]] += 1
    running = 0
    for i in range(MIDX_FANOUT_SIZE):
        running += fanout[i]
        fanout[i] = running
    buf = bytearray()
    buf.extend(MIDX_HEADER_STRUCT.pack(MAGIC_MIDX, 0, len(pack_names), len(ordered)))
    for name in pack_names:
        raw_name = name.encode("utf-8")
        buf.extend(struct.pack(">H", len(raw_name)))
        buf.extend(raw_name)
    buf.extend(struct.pack(f">{MIDX_FANOUT_SIZE}I", *fanout))
    for rec in ordered:
        buf.extend(rec.digest)
    for rec in ordered:
        buf.extend(
            MIDX_ENTRY_STRUCT.pack(
                rec.pack_id,
                rec.offset_or_size,
                rec.plain_size,
                rec.kind_hint & 0xFF,
                rec.flags,
                0,
            )
        )
    buf.extend(compute_digest_bytes(bytes(buf), algorithm))
    return bytes(buf)


def decode_midx(data: bytes, *, algorithm: str = "sha256") -> MultiPackIndex:
    r"""Decode and verify an `SRMIDX\x00\x01` binary file."""
    if len(data) < MIDX_HEADER_STRUCT.size + DIGEST_SIZE:
        raise FormatError("midx file is truncated", code="truncated")
    body = data[:-DIGEST_SIZE]
    if data[-DIGEST_SIZE:] != compute_digest_bytes(body, algorithm):
        raise FormatError("midx trailer digest mismatch", code="trailer_mismatch")
    magic, flags, pack_count, entry_count = MIDX_HEADER_STRUCT.unpack_from(body, 0)
    if magic != MAGIC_MIDX:
        raise FormatError("midx magic must be b'SRMIDX\\x00\\x01'", code="bad_magic")
    if flags != 0:
        raise FormatError(
            f"midx has unsupported flags {flags:#x}", code="unsupported_flags"
        )
    cursor = MIDX_HEADER_STRUCT.size
    pack_names: list[str] = []
    for _ in range(pack_count):
        if cursor + 2 > len(body):
            raise FormatError("midx pack name length is truncated", code="truncated")
        (name_len,) = struct.unpack_from(">H", body, cursor)
        cursor += 2
        if name_len == 0 or cursor + name_len > len(body):
            raise FormatError("midx pack name is empty or truncated", code="truncated")
        raw_name = body[cursor : cursor + name_len]
        try:
            pack_names.append(raw_name.decode("utf-8"))
        except UnicodeDecodeError as error:
            raise FormatError(
                f"midx pack name is invalid UTF-8: {error}", code="invalid_utf8"
            ) from None
        cursor += name_len
    if cursor + MIDX_FANOUT_BYTES > len(body):
        raise FormatError("midx fanout table is truncated", code="truncated")
    fanout = struct.unpack_from(f">{MIDX_FANOUT_SIZE}I", body, cursor)
    cursor += MIDX_FANOUT_BYTES
    prev_f = 0
    for val in fanout:
        if val < prev_f:
            raise FormatError(
                "midx fanout table is not monotonic", code="unsorted_entries"
            )
        prev_f = val
    if fanout[-1] != entry_count:
        raise FormatError(
            "midx fanout final entry does not match entry count", code="size_mismatch"
        )
    digests_off = cursor
    rows_off = digests_off + entry_count * DIGEST_SIZE
    expected_len = rows_off + entry_count * MIDX_ENTRY_STRUCT.size
    if len(body) != expected_len:
        raise FormatError(
            "midx body length does not match entry count", code="size_mismatch"
        )
    digests: list[bytes] = []
    prev_d: bytes | None = None
    for i in range(entry_count):
        d = body[digests_off + i * DIGEST_SIZE : digests_off + (i + 1) * DIGEST_SIZE]
        if prev_d is not None and d <= prev_d:
            raise FormatError(
                "midx digests must be strictly sorted and unique",
                code="unsorted_entries",
            )
        digests.append(d)
        prev_d = d
    rows: list[tuple[int, int, int, int, int]] = []
    for i in range(entry_count):
        pack_id, offset_or_size, plain_size, kind_hint, row_flags, reserved = (
            MIDX_ENTRY_STRUCT.unpack_from(body, rows_off + i * MIDX_ENTRY_STRUCT.size)
        )
        if pack_id > pack_count or row_flags != 0 or reserved != 0:
            raise FormatError(
                "midx row contains invalid pack_id or reserved flags",
                code="unsupported_flags",
            )
        if pack_id == LOOSE_PACK_ID and offset_or_size != plain_size:
            raise FormatError(
                "loose midx row must have offset_or_size == plain_size",
                code="size_mismatch",
            )
        rows.append((pack_id, offset_or_size, plain_size, kind_hint, row_flags))
    return MultiPackIndex(
        pack_names=tuple(pack_names),
        fanout=fanout,
        digests=tuple(digests),
        rows=tuple(rows),
    )


def encode_verified_log_entry(digest: bytes, size: int, kind_hint: int = 0) -> bytes:
    """Encode one fixed 45-byte CRC32C record for `index/verified.log`."""
    if (
        type(digest) is not bytes
        or len(digest) != DIGEST_SIZE
        or type(size) is not int
        or size < 0
    ):
        raise FormatError(
            "invalid verified.log entry: expected 32-byte digest and non-negative size",
            code="invalid_format",
        )
    prefix = VLOG_PREFIX_STRUCT.pack(digest, size, kind_hint & 0xFF)
    return prefix + VLOG_CRC_STRUCT.pack(crc32c(prefix))


def decode_verified_log(data: bytes) -> list[tuple[bytes, int, int]]:
    """Decode all valid 45-byte records from `index/verified.log`, ignoring bad tail."""
    records: list[tuple[bytes, int, int]] = []
    offset = 0
    total = len(data)
    while offset + VLOG_RECORD_SIZE <= total:
        prefix = data[offset : offset + VLOG_PREFIX_STRUCT.size]
        (expected_crc,) = VLOG_CRC_STRUCT.unpack_from(
            data, offset + VLOG_PREFIX_STRUCT.size
        )
        if crc32c(prefix) != expected_crc:
            break
        digest, size, kind_hint = VLOG_PREFIX_STRUCT.unpack(prefix)
        records.append((digest, size, kind_hint))
        offset += VLOG_RECORD_SIZE
    return records
