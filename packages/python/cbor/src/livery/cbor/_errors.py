"""Structured errors and shared typing aliases for ``livery.cbor``."""

from __future__ import annotations

from typing import Literal, TypeAlias

ItemKind: TypeAlias = Literal[
    "null",
    "bool",
    "int",
    "float",
    "bytes",
    "text",
    "array",
    "map",
]
"""Logical kind of a CBOR data item in the deterministic subset."""

ErrorCode: TypeAlias = Literal[
    "not_shortest_form",
    "indefinite_length",
    "reserved_additional_info",
    "tag_refused",
    "simple_value_refused",
    "float_not_shortest",
    "non_canonical_nan",
    "map_key_not_text",
    "map_keys_not_sorted",
    "duplicate_map_key",
    "invalid_utf8",
    "truncated",
    "trailing_bytes",
    "integer_out_of_range",
    "max_depth_exceeded",
    "unexpected_kind",
    "integer_narrowing",
    "container_length_mismatch",
    "length_overflow",
    "buffer_too_small",
    "unexpected_byte_length",
    "unsupported_type",
    "invalid_cbor",
]
"""Closed snake_case error code shared with Rust ``livery_cbor::CodecError``."""

ReadableBuffer: TypeAlias = "bytes | bytearray | memoryview[int]"
"""Buffer types accepted by decoders and validators."""

WriteableBuffer: TypeAlias = "bytearray | memoryview[int]"
"""Mutable byte buffer types accepted by ``encode_into`` and ``Writer.finish_into``."""


class CodecError(ValueError):
    """A value with no deterministic encoding, or bytes that are not one.

    Attributes:
        code: Closed ``snake_case`` error code matching Rust ``CodecError.code()``.
        offset: Offending byte offset within the input or destination buffer when
            applicable, otherwise ``None``.
    """

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = "invalid_cbor",
        offset: int | None = None,
    ) -> None:
        """Create a ``CodecError`` with *message*, *code*, and optional *offset*."""
        super().__init__(message)
        self.code: ErrorCode = code
        self.offset: int | None = offset

    def __repr__(self) -> str:
        """Return an unambiguous representation including ``code`` and ``offset``."""
        if self.offset is None:
            return f"CodecError({str(self)!r}, code={self.code!r})"
        return f"CodecError({str(self)!r}, code={self.code!r}, offset={self.offset!r})"

    def __reduce__(
        self,
    ) -> tuple[object, tuple[str, ErrorCode, int | None]]:
        """Preserve ``code`` and ``offset`` across pickle round-trips."""
        return (_rebuild_codec_error, (str(self), self.code, self.offset))


def _rebuild_codec_error(
    message: str,
    code: ErrorCode,
    offset: int | None,
) -> CodecError:
    """Fast 3-argument constructor used by ``_native`` and ``pickle``."""
    return CodecError(message, code=code, offset=offset)
