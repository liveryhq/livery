"""Chunker registry (`fixed` and normalized `fastcdc`) with pinned gear table."""

from __future__ import annotations

import hashlib
from typing import Final

from livery.strongroom._canonical import FormatError

MIN_FIXED_CHUNK: Final = 4096
DEFAULT_FIXED_CHUNK: Final = 65536
DEFAULT_FASTCDC_MIN: Final = 16384
DEFAULT_FASTCDC_AVG: Final = 65536
DEFAULT_FASTCDC_MAX: Final = 262144

GEAR_TABLE: Final[tuple[int, ...]] = tuple(
    int.from_bytes(
        hashlib.sha256(b"strongroom-fastcdc-gear-v1:" + bytes([i])).digest()[:8],
        "big",
    )
    for i in range(256)
)
GEAR_TABLE_SHA256: Final[str] = hashlib.sha256(
    b"".join(value.to_bytes(8, "big") for value in GEAR_TABLE)
).hexdigest()


def fixed_chunks(
    data: bytes, *, chunk_size: int = DEFAULT_FIXED_CHUNK
) -> list[tuple[int, int]]:
    """Split *data* into contiguous `(offset, size)` ranges of *chunk_size* bytes."""
    if type(chunk_size) is not int or chunk_size < MIN_FIXED_CHUNK:
        raise FormatError(f"fixed chunk size must be an integer >= {MIN_FIXED_CHUNK}")
    total = len(data)
    if total == 0:
        return []
    return [
        (offset, min(chunk_size, total - offset))
        for offset in range(0, total, chunk_size)
    ]


def _is_power_of_two(value: int) -> bool:
    return value > 0 and (value & (value - 1)) == 0


def fastcdc_chunks(
    data: bytes,
    *,
    min_size: int = DEFAULT_FASTCDC_MIN,
    avg_size: int = DEFAULT_FASTCDC_AVG,
    max_size: int = DEFAULT_FASTCDC_MAX,
) -> list[tuple[int, int]]:
    """Split *data* using normalized FastCDC with the pinned 64-bit gear table."""
    if (
        type(min_size) is not int
        or type(avg_size) is not int
        or type(max_size) is not int
    ):
        raise FormatError("FastCDC sizes must be integers")
    if min_size < MIN_FIXED_CHUNK or not (min_size < avg_size < max_size):
        raise FormatError(
            f"FastCDC requires {MIN_FIXED_CHUNK} <= min_size < avg_size < max_size"
        )
    if not _is_power_of_two(avg_size):
        raise FormatError("FastCDC avg_size must be a power of two")
    total = len(data)
    if total == 0:
        return []
    avg_bits = avg_size.bit_length() - 1
    mask_s = (1 << (avg_bits + 1)) - 1
    mask_l = (1 << (avg_bits - 1)) - 1
    gear = GEAR_TABLE
    mask64 = 0xFFFFFFFFFFFFFFFF
    chunks: list[tuple[int, int]] = []
    offset = 0
    while offset < total:
        remaining = total - offset
        if remaining <= min_size:
            chunks.append((offset, remaining))
            break
        limit = min(remaining, max_size)
        normal = min(avg_size, limit)
        fp = 0
        pos = min_size
        cut = limit
        while pos < normal:
            fp = ((fp << 1) + gear[data[offset + pos]]) & mask64
            pos += 1
            if (fp & mask_s) == 0:
                cut = pos
                break
        if cut == limit:
            while pos < limit:
                fp = ((fp << 1) + gear[data[offset + pos]]) & mask64
                pos += 1
                if (fp & mask_l) == 0:
                    cut = pos
                    break
        chunks.append((offset, cut))
        offset += cut
    return chunks
