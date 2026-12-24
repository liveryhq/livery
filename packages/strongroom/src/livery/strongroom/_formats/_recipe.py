"""Unified Recipe codec (`SRR1`) for chunks, slices, literals, holes, and spans."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from livery.strongroom import cbor
from livery.strongroom._canonical import FormatError
from livery.strongroom._formats._blake3 import DIGEST_SIZE

MAGIC_RECIPE: Final = b"SRR1"
SEG_CHUNK: Final = 0
SEG_SLICE: Final = 1
SEG_LITERAL: Final = 2
SEG_HOLE: Final = 3
SEG_SPAN: Final = 4


def _check_digest(value: object, where: str) -> bytes:
    if type(value) is not bytes or len(value) != DIGEST_SIZE:
        raise FormatError(f"{where} must be a {DIGEST_SIZE}-byte digest")
    return value


def _check_pos_int(value: object, where: str) -> int:
    if type(value) is not int or value < 1:
        raise FormatError(f"{where} must be a positive integer")
    return value


def _check_uint(value: object, where: str) -> int:
    if type(value) is not int or value < 0:
        raise FormatError(f"{where} must be a non-negative integer")
    return value


@dataclass(frozen=True)
class ChunkSeg:
    digest: bytes
    size: int

    def __post_init__(self) -> None:
        _check_digest(self.digest, "chunk.digest")
        _check_pos_int(self.size, "chunk.size")

    @property
    def span_len(self) -> int:
        return self.size

    def to_cbor(self) -> list[cbor.Value]:
        return [SEG_CHUNK, self.digest, self.size]


@dataclass(frozen=True)
class SliceSeg:
    digest: bytes
    offset: int
    size: int

    def __post_init__(self) -> None:
        _check_digest(self.digest, "slice.digest")
        _check_uint(self.offset, "slice.offset")
        _check_pos_int(self.size, "slice.size")

    @property
    def span_len(self) -> int:
        return self.size

    def to_cbor(self) -> list[cbor.Value]:
        return [SEG_SLICE, self.digest, self.offset, self.size]


@dataclass(frozen=True)
class LiteralSeg:
    data: bytes

    def __post_init__(self) -> None:
        if type(self.data) is not bytes or not self.data:
            raise FormatError("literal.data must be non-empty bytes")

    @property
    def span_len(self) -> int:
        return len(self.data)

    def to_cbor(self) -> list[cbor.Value]:
        return [SEG_LITERAL, self.data]


@dataclass(frozen=True)
class HoleSeg:
    size: int

    def __post_init__(self) -> None:
        _check_pos_int(self.size, "hole.size")

    @property
    def span_len(self) -> int:
        return self.size

    def to_cbor(self) -> list[cbor.Value]:
        return [SEG_HOLE, self.size]


@dataclass(frozen=True)
class SpanSeg:
    digest: bytes
    span_size: int

    def __post_init__(self) -> None:
        _check_digest(self.digest, "span.digest")
        _check_pos_int(self.span_size, "span.span_size")

    @property
    def span_len(self) -> int:
        return self.span_size

    def to_cbor(self) -> list[cbor.Value]:
        return [SEG_SPAN, self.digest, self.span_size]


RecipeSeg = ChunkSeg | SliceSeg | LiteralSeg | HoleSeg | SpanSeg


def _decode_segment(raw: cbor.Value) -> RecipeSeg:
    if type(raw) is not list or len(raw) < 2:
        raise FormatError("recipe segment must be an array of at least 2 elements")
    tag = raw[0]
    if tag == SEG_CHUNK and len(raw) == 3:
        digest = raw[1]
        size = raw[2]
        if type(digest) is not bytes or type(size) is not int:
            raise FormatError("chunk segment must be [0, digest, size]")
        return ChunkSeg(digest=digest, size=size)
    if tag == SEG_SLICE and len(raw) == 4:
        digest = raw[1]
        offset = raw[2]
        size = raw[3]
        if (
            type(digest) is not bytes
            or type(offset) is not int
            or type(size) is not int
        ):
            raise FormatError("slice segment must be [1, digest, offset, size]")
        return SliceSeg(digest=digest, offset=offset, size=size)
    if tag == SEG_LITERAL and len(raw) == 2:
        data = raw[1]
        if type(data) is not bytes:
            raise FormatError("literal segment must be [2, bytes]")
        return LiteralSeg(data=data)
    if tag == SEG_HOLE and len(raw) == 2:
        size = raw[1]
        if type(size) is not int:
            raise FormatError("hole segment must be [3, size]")
        return HoleSeg(size=size)
    if tag == SEG_SPAN and len(raw) == 3:
        digest = raw[1]
        span_size = raw[2]
        if type(digest) is not bytes or type(span_size) is not int:
            raise FormatError("span segment must be [4, digest, span_size]")
        return SpanSeg(digest=digest, span_size=span_size)
    raise FormatError(f"invalid recipe segment tag or arity: {tag!r}")


@dataclass(frozen=True)
class Recipe:
    """An `SRR1` recipe over chunks, slices, literals, holes, and spans."""

    total_size: int
    segments: tuple[RecipeSeg, ...]
    chunker: str | None = None

    def __post_init__(self) -> None:
        _check_uint(self.total_size, "recipe.total_size")
        if self.chunker is not None and (
            type(self.chunker) is not str or not self.chunker
        ):
            raise FormatError("recipe.chunker must be None or a non-empty string")
        if not self.segments:
            raise FormatError("recipe must contain at least one segment")
        computed = sum(seg.span_len for seg in self.segments)
        if computed != self.total_size:
            raise FormatError(
                f"recipe.total_size {self.total_size} != segment sum {computed}"
            )

    def encode(self) -> bytes:
        """Encode the recipe as deterministic `SRR1` CBOR bytes."""
        return cbor.encode(
            [
                MAGIC_RECIPE,
                self.total_size,
                self.chunker,
                [seg.to_cbor() for seg in self.segments],
            ]
        )

    @classmethod
    def decode(cls, data: bytes) -> Recipe:
        """Decode and validate an `SRR1` recipe."""
        try:
            raw = cbor.decode(data)
        except cbor.CodecError as error:
            raise FormatError(f"recipe CBOR is invalid: {error}") from None
        if type(raw) is not list or len(raw) != 4:
            raise FormatError("recipe must be a 4-element CBOR array")
        if raw[0] != MAGIC_RECIPE:
            raise FormatError("recipe magic tag must be b'SRR1'")
        total_size = _check_uint(raw[1], "recipe.total_size")
        chunker = raw[2]
        if chunker is not None and (type(chunker) is not str or not chunker):
            raise FormatError("recipe.chunker must be null or a non-empty string")
        segs_raw = raw[3]
        if type(segs_raw) is not list:
            raise FormatError("recipe.segments must be an array")
        segments = tuple(_decode_segment(item) for item in segs_raw)
        return cls(total_size=total_size, segments=segments, chunker=chunker)
