"""Unified Recipe codec (`SRR1`) for chunks, slices, literals, holes, and spans."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from livery.strongroom import cbor
from livery.strongroom._errors import FormatError
from livery.strongroom._formats._check import check_digest as _check_digest
from livery.strongroom._formats._check import check_pos_int as _check_pos_int
from livery.strongroom._formats._check import check_uint as _check_uint

MAGIC_RECIPE: Final = b"SRR1"
SEG_CHUNK: Final = 0
SEG_SLICE: Final = 1
SEG_LITERAL: Final = 2
SEG_HOLE: Final = 3
SEG_SPAN: Final = 4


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
            raise FormatError(
                "literal.data must be non-empty bytes", code="empty_collection"
            )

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
        raise FormatError(
            "recipe segment must be an array of at least 2 elements",
            code="wrong_arity",
        )
    tag = raw[0]
    if tag == SEG_CHUNK and len(raw) == 3:
        digest = raw[1]
        size = raw[2]
        if type(digest) is not bytes or type(size) is not int:
            raise FormatError(
                "chunk segment must be [0, digest, size]", code="invalid_format"
            )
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
            raise FormatError(
                "slice segment must be [1, digest, offset, size]",
                code="invalid_format",
            )
        return SliceSeg(digest=digest, offset=offset, size=size)
    if tag == SEG_LITERAL and len(raw) == 2:
        data = raw[1]
        if type(data) is not bytes:
            raise FormatError(
                "literal segment must be [2, bytes]", code="invalid_format"
            )
        return LiteralSeg(data=data)
    if tag == SEG_HOLE and len(raw) == 2:
        size = raw[1]
        if type(size) is not int:
            raise FormatError("hole segment must be [3, size]", code="invalid_format")
        return HoleSeg(size=size)
    if tag == SEG_SPAN and len(raw) == 3:
        digest = raw[1]
        span_size = raw[2]
        if type(digest) is not bytes or type(span_size) is not int:
            raise FormatError(
                "span segment must be [4, digest, span_size]", code="invalid_format"
            )
        return SpanSeg(digest=digest, span_size=span_size)
    raise FormatError(
        f"invalid recipe segment tag or arity: {tag!r}", code="unknown_kind"
    )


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
            raise FormatError(
                "recipe.chunker must be None or a non-empty string",
                code="invalid_format",
            )
        if not self.segments:
            raise FormatError(
                "recipe must contain at least one segment", code="empty_recipe"
            )
        computed = sum(seg.span_len for seg in self.segments)
        if computed != self.total_size:
            raise FormatError(
                f"recipe.total_size {self.total_size} != segment sum {computed}",
                code="size_mismatch",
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
            raise FormatError(
                f"recipe CBOR is invalid: {error}", code="invalid_cbor"
            ) from None
        if type(raw) is not list or len(raw) != 4:
            raise FormatError(
                "recipe must be a 4-element CBOR array", code="wrong_arity"
            )
        if raw[0] != MAGIC_RECIPE:
            raise FormatError("recipe magic tag must be b'SRR1'", code="bad_magic")
        total_size = _check_uint(raw[1], "recipe.total_size")
        chunker = raw[2]
        if chunker is not None and (type(chunker) is not str or not chunker):
            raise FormatError(
                "recipe.chunker must be null or a non-empty string",
                code="invalid_format",
            )
        segs_raw = raw[3]
        if type(segs_raw) is not list:
            raise FormatError("recipe.segments must be an array", code="invalid_format")
        segments = tuple(_decode_segment(item) for item in segs_raw)
        return cls(total_size=total_size, segments=segments, chunker=chunker)
