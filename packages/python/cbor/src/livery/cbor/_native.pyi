"""Type stubs for the compiled Rust extension ``livery.cbor._native``."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from types import TracebackType
from typing import Any, final

from livery.cbor._errors import ItemKind, ReadableBuffer, WriteableBuffer

__all__ = [
    "CANONICAL_NAN",
    "INT_MAX",
    "INT_MIN",
    "MAX_DEPTH",
    "ArrayReader",
    "ArrayWriter",
    "MapReader",
    "MapWriter",
    "Raw",
    "Reader",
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

MAX_DEPTH: int
"""Maximum permitted container nesting depth (512)."""

INT_MIN: int
"""Minimum encodable integer (-2**64)."""

INT_MAX: int
"""Maximum encodable integer (2**64 - 1)."""

CANONICAL_NAN: bytes
"""The single canonical NaN encoding (``b"\\xf9\\x7e\\x00"``)."""

@final
class Raw:
    """Immutable, pre-validated canonical CBOR item slice."""

    def __new__(cls, data: ReadableBuffer) -> Raw:
        """Validate *data* as a single canonical CBOR item and store it."""
        ...

    @property
    def data(self) -> bytes:
        """The validated canonical CBOR bytes."""
        ...

    @property
    def kind(self) -> ItemKind:
        """Logical CBOR item kind of the stored value."""
        ...

    def decode(self) -> Any:
        """Decode the stored canonical CBOR bytes into Python objects."""
        ...

    def __bytes__(self) -> bytes:
        """Return the canonical CBOR bytes."""
        ...

    def __len__(self) -> int:
        """Return the byte length of the stored item."""
        ...

    def __repr__(self) -> str:
        """Return an evaluable representation of the raw item."""
        ...

    def __hash__(self) -> int:
        """Hash the canonical byte representation."""
        ...

    def __eq__(self, value: object, /) -> bool:
        """Compare canonical bytes with another ``Raw`` instance."""
        ...

    def __ne__(self, value: object, /) -> bool:
        """Negated equality comparison with another ``Raw`` instance."""
        ...

@final
class Reader:
    """Streaming pull cursor over deterministically encoded CBOR bytes."""

    def __new__(cls, data: ReadableBuffer) -> Reader:
        """Create a cursor positioned at the start of *data*."""
        ...

    @property
    def offset(self) -> int:
        """Current byte offset from the start of the backing buffer."""
        ...

    @property
    def remaining(self) -> bytes:
        """Unconsumed bytes remaining in the backing buffer."""
        ...

    @property
    def is_eof(self) -> bool:
        """Whether no unconsumed bytes remain."""
        ...

    def peek_kind(self) -> ItemKind:
        """Inspect and validate the next item header without advancing."""
        ...

    def read_null(self) -> None:
        """Read a ``null`` item."""
        ...

    def read_bool(self) -> bool:
        """Read a boolean item."""
        ...

    def read_int(self) -> int:
        """Read a 65-bit CBOR integer."""
        ...

    def read_float(self) -> float:
        """Read a shortest-width IEEE 754 float."""
        ...

    def read_bytes(self) -> bytes:
        """Read a definite-length byte string."""
        ...

    def read_bytes_exact(self, length: int) -> bytes:
        """Read a byte string of exact *length*, rewinding on mismatch."""
        ...

    def read_str(self) -> str:
        """Read a definite-length valid UTF-8 text string."""
        ...

    def read_value(self) -> Any:
        """Decode one complete item into Python objects."""
        ...

    def read_raw(self) -> Raw:
        """Validate and capture one complete item as a ``Raw`` handle."""
        ...

    def skip_item(self) -> None:
        """Validate and skip one complete item."""
        ...

    def read_array(self) -> ArrayReader:
        """Enter a definite-length array cursor."""
        ...

    def read_map(self) -> MapReader:
        """Enter a definite-length map cursor."""
        ...

    def finish(self) -> None:
        """Confirm exactly one top-level item was read with no trailing bytes."""
        ...

    def __enter__(self) -> Reader:
        """Enter context manager returning ``self``."""
        ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_val: BaseException | None = None,
        exc_tb: TracebackType | None = None,
    ) -> bool:
        """Call ``finish()`` on clean exit; never suppress body exceptions."""
        ...

@final
class ArrayReader:
    """Streaming cursor over the elements of a definite-length CBOR array."""

    @property
    def len(self) -> int:
        """Total declared element count."""
        ...

    @property
    def remaining(self) -> int:
        """Number of elements not yet consumed."""
        ...

    @property
    def is_empty(self) -> bool:
        """Whether the declared element count is zero."""
        ...

    def peek_kind(self) -> ItemKind:
        """Inspect and validate the next element header without advancing."""
        ...

    def read_null(self) -> None:
        """Read the next element as ``null``."""
        ...

    def read_bool(self) -> bool:
        """Read the next element as a boolean."""
        ...

    def read_int(self) -> int:
        """Read the next element as an integer."""
        ...

    def read_float(self) -> float:
        """Read the next element as a float."""
        ...

    def read_bytes(self) -> bytes:
        """Read the next element as a byte string."""
        ...

    def read_bytes_exact(self, length: int) -> bytes:
        """Read the next element as a byte string of exact *length*."""
        ...

    def read_str(self) -> str:
        """Read the next element as a UTF-8 text string."""
        ...

    def read_value(self) -> Any:
        """Decode the next element into Python objects."""
        ...

    def read_raw(self) -> Raw:
        """Validate and capture the next element as a ``Raw`` handle."""
        ...

    def skip_item(self) -> None:
        """Validate and skip the next element."""
        ...

    def skip_remaining(self) -> None:
        """Validate and skip all remaining unconsumed elements."""
        ...

    def read_array(self) -> ArrayReader:
        """Enter the next element as a nested array cursor."""
        ...

    def read_map(self) -> MapReader:
        """Enter the next element as a nested map cursor."""
        ...

    def finish(self) -> None:
        """Confirm all declared elements were consumed and close the cursor."""
        ...

    def __len__(self) -> int:
        """Return the declared element count."""
        ...

    def __iter__(self) -> Iterator[Any]:
        """Iterate over remaining decoded elements."""
        ...

    def __next__(self) -> Any:
        """Decode and return the next element."""
        ...

    def __enter__(self) -> ArrayReader:
        """Enter context manager returning ``self``."""
        ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_val: BaseException | None = None,
        exc_tb: TracebackType | None = None,
    ) -> bool:
        """Close the cursor via ``finish()`` on clean exit, else mark incomplete."""
        ...

@final
class MapReader:
    """Streaming cursor over the entries of a definite-length CBOR map."""

    @property
    def len(self) -> int:
        """Total declared entry count."""
        ...

    @property
    def remaining(self) -> int:
        """Number of entries not yet started."""
        ...

    @property
    def is_empty(self) -> bool:
        """Whether the declared entry count is zero."""
        ...

    def next_key(self) -> str | None:
        """Read and validate the next canonical map key, or ``None`` when done."""
        ...

    def peek_kind(self) -> ItemKind:
        """Inspect and validate the current entry value header without advancing."""
        ...

    def read_null(self) -> None:
        """Read the current entry value as ``null``."""
        ...

    def read_bool(self) -> bool:
        """Read the current entry value as a boolean."""
        ...

    def read_int(self) -> int:
        """Read the current entry value as an integer."""
        ...

    def read_float(self) -> float:
        """Read the current entry value as a float."""
        ...

    def read_bytes(self) -> bytes:
        """Read the current entry value as a byte string."""
        ...

    def read_bytes_exact(self, length: int) -> bytes:
        """Read the current entry value as a byte string of exact *length*."""
        ...

    def read_str(self) -> str:
        """Read the current entry value as a UTF-8 text string."""
        ...

    def read_value(self) -> Any:
        """Decode the current entry value into Python objects."""
        ...

    def read_raw(self) -> Raw:
        """Validate and capture the current entry value as a ``Raw`` handle."""
        ...

    def skip_item(self) -> None:
        """Validate and skip the current entry value."""
        ...

    def skip_remaining(self) -> None:
        """Validate and skip any active value and all remaining entries."""
        ...

    def read_array(self) -> ArrayReader:
        """Enter the current entry value as a nested array cursor."""
        ...

    def read_map(self) -> MapReader:
        """Enter the current entry value as a nested map cursor."""
        ...

    def finish(self) -> None:
        """Confirm all declared entries were consumed and close the cursor."""
        ...

    def __len__(self) -> int:
        """Return the declared entry count."""
        ...

    def __iter__(self) -> Iterator[tuple[str, Any]]:
        """Iterate over remaining ``(key, value)`` entries."""
        ...

    def __next__(self) -> tuple[str, Any]:
        """Read and return the next ``(key, value)`` pair."""
        ...

    def __enter__(self) -> MapReader:
        """Enter context manager returning ``self``."""
        ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_val: BaseException | None = None,
        exc_tb: TracebackType | None = None,
    ) -> bool:
        """Close the cursor via ``finish()`` on clean exit, else mark incomplete."""
        ...

@final
class Writer:
    """Streaming, transactional canonical CBOR encoder."""

    def __init__(self) -> None:
        """Create an empty streaming CBOR writer."""
        ...

    @property
    def bytes_written(self) -> int:
        """Number of canonical CBOR bytes written into the buffer so far."""
        ...

    def write_null(self) -> None:
        """Write a ``null`` item."""
        ...

    def write_bool(self, value: bool) -> None:
        """Write a boolean item."""
        ...

    def write_int(self, value: int) -> None:
        """Write a 65-bit integer item."""
        ...

    def write_float(self, value: float) -> None:
        """Write a shortest-width IEEE 754 float item."""
        ...

    def write_bytes(self, value: ReadableBuffer) -> None:
        """Write a definite-length byte string."""
        ...

    def write_str(self, value: str) -> None:
        """Write a definite-length valid UTF-8 text string."""
        ...

    def write_value(self, value: Any) -> None:
        """Write any encodable Python value or ``Raw`` handle."""
        ...

    def write_raw(self, raw: Raw) -> None:
        """Splice a pre-validated ``Raw`` canonical CBOR item directly."""
        ...

    def write_array(self, length: int) -> ArrayWriter:
        """Open a definite-length array scope expecting *length* elements."""
        ...

    def write_map(self, length: int) -> MapWriter:
        """Open a definite-length map scope expecting *length* canonical entries."""
        ...

    def finish(self) -> bytes:
        """Finalize the writer and return the encoded canonical bytes."""
        ...

    def finish_raw(self) -> Raw:
        """Finalize the writer and return a pre-validated ``Raw`` handle."""
        ...

    def finish_into(self, buffer: WriteableBuffer, *, offset: int = 0) -> int:
        """Finalize the writer directly into *buffer* starting at *offset*."""
        ...

    def __enter__(self) -> Writer:
        """Enter context manager returning ``self``."""
        ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_val: BaseException | None = None,
        exc_tb: TracebackType | None = None,
    ) -> bool:
        """Close the writer cleanly or discard open state on exception."""
        ...

@final
class ArrayWriter:
    """Transactional writer scope for a definite-length CBOR array."""

    @property
    def length(self) -> int:
        """Total declared element count."""
        ...

    @property
    def remaining(self) -> int:
        """Number of elements still owed."""
        ...

    def write_null(self) -> None:
        """Write a ``null`` element."""
        ...

    def write_bool(self, value: bool) -> None:
        """Write a boolean element."""
        ...

    def write_int(self, value: int) -> None:
        """Write an integer element."""
        ...

    def write_float(self, value: float) -> None:
        """Write a float element."""
        ...

    def write_bytes(self, value: ReadableBuffer) -> None:
        """Write a byte string element."""
        ...

    def write_str(self, value: str) -> None:
        """Write a UTF-8 text string element."""
        ...

    def write_value(self, value: Any) -> None:
        """Write an encodable value or ``Raw`` element."""
        ...

    def write_raw(self, raw: Raw) -> None:
        """Splice a pre-validated ``Raw`` element directly."""
        ...

    def write_array(self, length: int) -> ArrayWriter:
        """Open a nested array scope."""
        ...

    def write_map(self, length: int) -> MapWriter:
        """Open a nested map scope."""
        ...

    def finish(self) -> None:
        """Close the array scope, rolling back on element count mismatch."""
        ...

    def __len__(self) -> int:
        """Return the declared element count."""
        ...

    def __enter__(self) -> ArrayWriter:
        """Enter context manager returning ``self``."""
        ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_val: BaseException | None = None,
        exc_tb: TracebackType | None = None,
    ) -> bool:
        """Call ``finish()`` on clean exit, or roll back on body exception."""
        ...

@final
class MapWriter:
    """Transactional writer scope for a definite-length canonical CBOR map."""

    @property
    def length(self) -> int:
        """Total declared entry count."""
        ...

    @property
    def remaining(self) -> int:
        """Number of entries still owed."""
        ...

    def write_key(self, key: str) -> None:
        """Validate canonical ordering and write the next text key."""
        ...

    def write_null(self) -> None:
        """Write a ``null`` value for the active key."""
        ...

    def write_bool(self, value: bool) -> None:
        """Write a boolean value for the active key."""
        ...

    def write_int(self, value: int) -> None:
        """Write an integer value for the active key."""
        ...

    def write_float(self, value: float) -> None:
        """Write a float value for the active key."""
        ...

    def write_bytes(self, value: ReadableBuffer) -> None:
        """Write a byte string value for the active key."""
        ...

    def write_str(self, value: str) -> None:
        """Write a UTF-8 text string value for the active key."""
        ...

    def write_value(self, value: Any) -> None:
        """Write an encodable value or ``Raw`` handle for the active key."""
        ...

    def write_raw(self, raw: Raw) -> None:
        """Splice a pre-validated ``Raw`` value for the active key."""
        ...

    def write_entry(self, key: str, value: Any) -> None:
        """Write a canonical text *key* followed immediately by *value*."""
        ...

    def write_array(self, length: int) -> ArrayWriter:
        """Open a nested array scope for the active key."""
        ...

    def write_map(self, length: int) -> MapWriter:
        """Open a nested map scope for the active key."""
        ...

    def finish(self) -> None:
        """Close the map scope, rolling back on incomplete or mismatched entries."""
        ...

    def __len__(self) -> int:
        """Return the declared entry count."""
        ...

    def __enter__(self) -> MapWriter:
        """Enter context manager returning ``self``."""
        ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_val: BaseException | None = None,
        exc_tb: TracebackType | None = None,
    ) -> bool:
        """Call ``finish()`` on clean exit, or roll back on body exception."""
        ...

def encode(value: Any) -> bytes:
    """Encode *value* deterministically into canonical CBOR bytes."""
    ...

def encode_into(value: Any, buffer: WriteableBuffer, *, offset: int = 0) -> int:
    """Encode *value* directly into mutable *buffer* starting at *offset*."""
    ...

def encoded_len(value: Any) -> int:
    """Compute the exact canonical encoded byte length of *value*."""
    ...

def decode(data: ReadableBuffer) -> Any:
    """Decode exactly one deterministically encoded CBOR item from *data*."""
    ...

def validate(data: ReadableBuffer) -> None:
    """Validate that *data* holds exactly one canonical CBOR item."""
    ...

def canonical_key_cmp(lhs: str, rhs: str) -> int:
    """Compare two text keys in RFC 8949 canonical order (-1, 0, or 1)."""
    ...

def is_canonical_key_order(keys: Sequence[str]) -> bool:
    """Return whether *keys* are strictly sorted and unique in canonical order."""
    ...

def canonical_sort_keys(keys: Iterable[str]) -> list[str]:
    """Return *keys* sorted canonically, refusing duplicates or invalid UTF-8."""
    ...
