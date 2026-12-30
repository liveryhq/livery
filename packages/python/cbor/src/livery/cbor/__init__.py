"""Deterministic RFC 8949 section 4.2.1 CBOR codec, compiled in Rust.

Every value in the subset has exactly one byte representation, and decoding
refuses every non-canonical encoding. Built on ``livery-cbor`` via PyO3 with
free-threaded Python support (``gil_used = false``).

Reach for [livery.cbor.encode][] and [livery.cbor.decode][] for one-shot
serialization, [livery.cbor.Reader][] and [livery.cbor.Writer][] for
streaming validation and construction, or [livery.cbor.Raw][] for
pre-validated canonical CBOR fragments.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version
from typing import Any, TypeAlias

from livery.cbor._errors import (
    CodecError,
    ErrorCode,
    ItemKind,
    ReadableBuffer,
    WriteableBuffer,
)
from livery.cbor._native import (
    CANONICAL_NAN,
    INT_MAX,
    INT_MIN,
    MAX_DEPTH,
    ArrayReader,
    ArrayWriter,
    MapReader,
    MapWriter,
    Raw,
    Reader,
    Writer,
    canonical_key_cmp,
    canonical_sort_keys,
    decode,
    encode,
    encode_into,
    encoded_len,
    is_canonical_key_order,
    validate,
)

__all__ = [
    "CANONICAL_NAN",
    "INT_MAX",
    "INT_MIN",
    "MAX_DEPTH",
    "ArrayReader",
    "ArrayWriter",
    "CodecError",
    "Encodable",
    "ErrorCode",
    "ItemKind",
    "MapReader",
    "MapWriter",
    "Raw",
    "ReadableBuffer",
    "Reader",
    "Value",
    "WriteableBuffer",
    "Writer",
    "canonical_key_cmp",
    "canonical_sort_keys",
    "decode",
    "encode",
    "encode_into",
    "encoded_len",
    "is_canonical_key_order",
    "validate",
]

__version__: str = _distribution_version("livery-cbor")
"""Installed version of the ``livery-cbor`` distribution."""

Value: TypeAlias = (
    "bool | int | float | bytes | str | list[Any] | dict[str, Any] | None"
)
"""A decoded CBOR value in the deterministic subset."""

Encodable: TypeAlias = "Value | Raw"
"""Any value accepted by ``encode``, ``encode_into``, ``encoded_len``, or ``Writer``."""
