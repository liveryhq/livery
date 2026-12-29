"""BLAKE3 hashing, Bao outboard trees, and raw-byte digest helpers.

When the optional `blake3` package is installed it handles whole-buffer
hashing via lazy `importlib.import_module`. The pure-Python BLAKE3 core
provides deterministic verification and 1024-byte chunk Bao outboards.
"""

from __future__ import annotations

import hashlib
import importlib
import struct
from typing import Final, Protocol, cast

from livery.strongroom._errors import FormatError

DIGEST_SIZE: Final = 32
CHUNK_LEN: Final = 1024
BLOCK_LEN: Final = 64

_IV: Final[tuple[int, ...]] = (
    0x6A09E667,
    0xBB67AE85,
    0x3C6EF372,
    0xA54FF53A,
    0x510E527F,
    0x9B05688C,
    0x1F83D9AB,
    0x5BE0CD19,
)
_MSG_PERM: Final[tuple[int, ...]] = (
    2,
    6,
    3,
    10,
    7,
    0,
    4,
    13,
    1,
    11,
    12,
    5,
    9,
    14,
    15,
    8,
)
_CHUNK_START: Final = 1
_CHUNK_END: Final = 2
_PARENT: Final = 4
_ROOT: Final = 8
_MASK32: Final = 0xFFFFFFFF


class _Blake3HasherProto(Protocol):
    def digest(self) -> bytes: ...


class _Blake3ModuleProto(Protocol):
    def blake3(self, data: bytes = b"") -> _Blake3HasherProto: ...


def _rotr(value: int, bits: int) -> int:
    return ((value >> bits) | (value << (32 - bits))) & _MASK32


def _g(state: list[int], a: int, b: int, c: int, d: int, mx: int, my: int) -> None:
    state[a] = (state[a] + state[b] + mx) & _MASK32
    state[d] = _rotr(state[d] ^ state[a], 16)
    state[c] = (state[c] + state[d]) & _MASK32
    state[b] = _rotr(state[b] ^ state[c], 12)
    state[a] = (state[a] + state[b] + my) & _MASK32
    state[d] = _rotr(state[d] ^ state[a], 8)
    state[c] = (state[c] + state[d]) & _MASK32
    state[b] = _rotr(state[b] ^ state[c], 7)


def _round(state: list[int], m: list[int]) -> None:
    _g(state, 0, 4, 8, 12, m[0], m[1])
    _g(state, 1, 5, 9, 13, m[2], m[3])
    _g(state, 2, 6, 10, 14, m[4], m[5])
    _g(state, 3, 7, 11, 15, m[6], m[7])
    _g(state, 0, 5, 10, 15, m[8], m[9])
    _g(state, 1, 6, 11, 12, m[10], m[11])
    _g(state, 2, 7, 8, 13, m[12], m[13])
    _g(state, 3, 4, 9, 14, m[14], m[15])


def _compress(
    cv: tuple[int, ...],
    block: bytes,
    counter: int,
    block_len: int,
    flags: int,
) -> list[int]:
    padded = (
        block if len(block) == BLOCK_LEN else block + b"\x00" * (BLOCK_LEN - len(block))
    )
    m = list(struct.unpack("<16I", padded))
    state = [
        cv[0],
        cv[1],
        cv[2],
        cv[3],
        cv[4],
        cv[5],
        cv[6],
        cv[7],
        _IV[0],
        _IV[1],
        _IV[2],
        _IV[3],
        counter & _MASK32,
        (counter >> 32) & _MASK32,
        block_len,
        flags,
    ]
    for step in range(7):
        _round(state, m)
        if step < 6:
            m = [m[index] for index in _MSG_PERM]
    for i in range(8):
        state[i] ^= state[i + 8]
        state[i + 8] ^= cv[i]
    return state


def _chunk_cv(chunk_data: bytes, chunk_index: int, *, is_root: bool) -> bytes:
    cv = _IV
    if not chunk_data:
        words = _compress(
            cv,
            b"",
            chunk_index,
            0,
            _CHUNK_START | _CHUNK_END | (_ROOT if is_root else 0),
        )
        return struct.pack("<8I", *words[:8])
    num_blocks = (len(chunk_data) + BLOCK_LEN - 1) // BLOCK_LEN
    for block_idx in range(num_blocks):
        start = block_idx * BLOCK_LEN
        block = chunk_data[start : start + BLOCK_LEN]
        flags = 0
        if block_idx == 0:
            flags |= _CHUNK_START
        if block_idx == num_blocks - 1:
            flags |= _CHUNK_END
            if is_root:
                flags |= _ROOT
        words = _compress(cv, block, chunk_index, len(block), flags)
        cv = tuple(words[:8])
    return struct.pack("<8I", *cv)


def _parent_cv(left_cv: bytes, right_cv: bytes, *, is_root: bool) -> bytes:
    flags = _PARENT | (_ROOT if is_root else 0)
    words = _compress(_IV, left_cv + right_cv, 0, BLOCK_LEN, flags)
    return struct.pack("<8I", *words[:8])


def _split_left_chunks(chunk_count: int) -> int:
    """Return the largest power of two strictly smaller than *chunk_count*."""
    power = 1
    while power * 2 < chunk_count:
        power *= 2
    return power


def blake3_pure(data: bytes) -> bytes:
    """Compute the 32-byte BLAKE3 digest of *data* in pure Python."""
    chunk_count = max(1, (len(data) + CHUNK_LEN - 1) // CHUNK_LEN)
    if chunk_count == 1:
        return _chunk_cv(data, 0, is_root=True)
    nodes: list[bytes] = []
    for idx in range(chunk_count):
        start = idx * CHUNK_LEN
        nodes.append(_chunk_cv(data[start : start + CHUNK_LEN], idx, is_root=False))

    def _reduce(items: list[bytes], *, is_root: bool) -> bytes:
        if len(items) == 1:
            return items[0]
        split = _split_left_chunks(len(items))
        left = _reduce(items[:split], is_root=False)
        right = _reduce(items[split:], is_root=False)
        return _parent_cv(left, right, is_root=is_root)

    return _reduce(nodes, is_root=True)


def _load_native_blake3() -> _Blake3ModuleProto | None:
    try:
        return cast(_Blake3ModuleProto, importlib.import_module("blake3"))
    except ModuleNotFoundError:
        return None


class _Blake3Hasher:
    """Hashlib-compatible BLAKE3 hasher using native `blake3` when installed."""

    def __init__(self, data: bytes = b"") -> None:
        self._buf = bytearray(data)

    def update(self, data: bytes, /) -> None:
        self._buf.extend(data)

    def digest(self) -> bytes:
        return blake3_digest(bytes(self._buf))

    def hexdigest(self) -> str:
        return self.digest().hex()


def blake3_hasher(data: bytes = b"") -> _Blake3Hasher:
    """Return a hashlib-compatible BLAKE3 hasher initialized with *data*."""
    return _Blake3Hasher(data)


def blake3_digest(data: bytes) -> bytes:
    """Compute the 32-byte BLAKE3 digest, delegating to `blake3` if installed."""
    native = _load_native_blake3()
    if native is not None:
        return native.blake3(data).digest()
    return blake3_pure(data)


def _emit_bao_tree(chunks: list[bytes]) -> tuple[bytes, bytes]:
    """Reduce non-empty 1024-byte chunk CVs into `(root_digest, pre_order_nodes)`."""
    records: list[bytes] = []

    def _emit(items: list[bytes], *, is_root: bool) -> bytes:
        if len(items) == 1:
            return items[0]
        record_slot = len(records)
        records.append(b"")
        split = _split_left_chunks(len(items))
        left = _emit(items[:split], is_root=False)
        right = _emit(items[split:], is_root=False)
        records[record_slot] = left + right
        return _parent_cv(left, right, is_root=is_root)

    root = _emit(chunks, is_root=True)
    return (root, b"".join(records))


class Blake3OutboardState:
    """Streaming BLAKE3 digest and Bao pre-order outboard accumulator."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._chunks: list[bytes] = []
        self._total_len = 0

    def update(self, data: bytes | bytearray | memoryview) -> None:
        if not data:
            return
        self._buf.extend(data)
        self._total_len += len(data)
        while len(self._buf) > CHUNK_LEN:
            chunk = bytes(self._buf[:CHUNK_LEN])
            del self._buf[:CHUNK_LEN]
            self._chunks.append(_chunk_cv(chunk, len(self._chunks), is_root=False))

    def finalize(self) -> tuple[bytes, bytes]:
        header = struct.pack("<Q", self._total_len)
        tail = bytes(self._buf)
        if not self._chunks:
            return (_chunk_cv(tail, 0, is_root=True), header)
        chunks = [*self._chunks, _chunk_cv(tail, len(self._chunks), is_root=False)]
        root, nodes = _emit_bao_tree(chunks)
        return (root, header + nodes)


def build_bao_outboard(data: bytes) -> tuple[bytes, bytes]:
    """Build `(root_digest, outboard)` for *data* in Bao pre-order layout.

    The outboard starts with the 8-byte little-endian content length
    followed by 64-byte `(left_cv || right_cv)` parent records in
    pre-order traversal order. Single-chunk inputs have only the 8-byte
    length header.
    """
    state = Blake3OutboardState()
    state.update(data)
    return state.finalize()


def verify_bao_slice(
    root_digest: bytes,
    outboard: bytes,
    slice_offset: int,
    slice_bytes: bytes,
) -> bool:
    """Verify that *slice_bytes* at *slice_offset* match *root_digest* via *outboard*.

    *slice_offset* must align to a 1024-byte chunk boundary, and
    *slice_bytes* must end on a chunk boundary or at the exact end of the
    content length recorded in *outboard*.
    """
    if len(root_digest) != DIGEST_SIZE or len(outboard) < 8:
        raise FormatError(
            "invalid Bao root digest or truncated outboard header",
            code="invalid_digest" if len(root_digest) != DIGEST_SIZE else "truncated",
        )
    total_len = struct.unpack_from("<Q", outboard, 0)[0]
    node_bytes = outboard[8:]
    if len(node_bytes) % 64 != 0:
        raise FormatError(
            "Bao outboard body is not a multiple of 64 bytes", code="size_mismatch"
        )
    chunk_count = max(1, (total_len + CHUNK_LEN - 1) // CHUNK_LEN)
    expected_nodes = chunk_count - 1
    if len(node_bytes) != expected_nodes * 64:
        raise FormatError(
            "Bao outboard length does not match content size", code="size_mismatch"
        )
    if slice_offset < 0 or slice_offset > total_len or slice_offset % CHUNK_LEN != 0:
        raise FormatError(
            "Bao slice offset must be non-negative and chunk-aligned",
            code="out_of_range",
        )
    slice_end = slice_offset + len(slice_bytes)
    if slice_end > total_len:
        raise FormatError(
            "Bao slice extends beyond content length", code="out_of_range"
        )
    if slice_end != total_len and slice_end % CHUNK_LEN != 0:
        raise FormatError(
            "Bao interior slice must end on a chunk boundary", code="out_of_range"
        )
    if total_len == 0:
        return _chunk_cv(slice_bytes, 0, is_root=True) == root_digest
    if chunk_count == 1:
        if slice_offset != 0 or slice_end != total_len:
            raise FormatError(
                "Bao single-chunk slice must cover the full content",
                code="size_mismatch",
            )
        return _chunk_cv(slice_bytes, 0, is_root=True) == root_digest

    first_chunk = slice_offset // CHUNK_LEN
    last_chunk = (slice_end - 1) // CHUNK_LEN if slice_bytes else first_chunk
    cursor = 0

    def _walk(
        start_chunk: int, count: int, expected_cv: bytes, *, is_root: bool
    ) -> bool:
        nonlocal cursor
        if count == 1:
            if start_chunk < first_chunk or start_chunk > last_chunk:
                return True
            byte_start = start_chunk * CHUNK_LEN
            local_start = byte_start - slice_offset
            chunk_end = min(total_len, byte_start + CHUNK_LEN)
            local_end = chunk_end - slice_offset
            actual = _chunk_cv(
                slice_bytes[local_start:local_end], start_chunk, is_root=False
            )
            return actual == expected_cv
        node_offset = cursor * 64
        cursor += 1
        left_cv = node_bytes[node_offset : node_offset + 32]
        right_cv = node_bytes[node_offset + 32 : node_offset + 64]
        if _parent_cv(left_cv, right_cv, is_root=is_root) != expected_cv:
            return False
        split = _split_left_chunks(count)
        left_ok = _walk(start_chunk, split, left_cv, is_root=False)
        right_ok = _walk(start_chunk + split, count - split, right_cv, is_root=False)
        return left_ok and right_ok

    return _walk(0, chunk_count, root_digest, is_root=True)


def compute_digest_bytes(data: bytes, algorithm: str = "sha256") -> bytes:
    """Compute the raw 32-byte digest of *data* under *algorithm*."""
    if algorithm == "sha256":
        return hashlib.sha256(data).digest()
    if algorithm == "blake3":
        return blake3_digest(data)
    raise FormatError(
        f"unsupported digest algorithm {algorithm!r}", code="unknown_algorithm"
    )
