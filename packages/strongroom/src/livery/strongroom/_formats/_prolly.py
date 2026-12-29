"""Prolly tree node codec (`SRP1`) for generic maps, directories, and refs."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Final

from livery.strongroom import cbor
from livery.strongroom._errors import FormatError
from livery.strongroom._formats._blake3 import DIGEST_SIZE
from livery.strongroom._formats._check import check_digest as _check_digest
from livery.strongroom._formats._check import check_uint as _check_uint
from livery.strongroom._formats._tree import TreeEntry

MAGIC_PROLLY: Final = b"SRP1"
SCHEMA_GENERIC: Final = 0
SCHEMA_DIRECTORY: Final = 1
SCHEMA_REFS: Final = 2
SCHEMA_BLOB_MAP: Final = 3
VALID_SCHEMAS: Final[frozenset[int]] = frozenset(
    {SCHEMA_GENERIC, SCHEMA_DIRECTORY, SCHEMA_REFS, SCHEMA_BLOB_MAP}
)
MAX_PROLLY_LEVEL: Final = 255


def validate_ref_key(key: bytes) -> str:
    """Validate a UTF-8 ref namespace key (`a/b/c`, NFC, no empty or dot segments)."""
    try:
        text = key.decode("utf-8")
    except UnicodeDecodeError as error:
        raise FormatError(
            f"ref key is not UTF-8: {error}", code="invalid_utf8"
        ) from None
    if not text or "\x00" in text:
        raise FormatError("ref key is empty or contains NUL", code="invalid_path")
    if unicodedata.normalize("NFC", text) != text:
        raise FormatError(f"ref key {text!r} is not in Unicode NFC", code="not_nfc")
    if text.startswith("/") or text.endswith("/"):
        raise FormatError(
            f"ref key {text!r} starts or ends with '/'", code="invalid_path"
        )
    for part in text.split("/"):
        if not part or part in (".", ".."):
            raise FormatError(
                f"ref key {text!r} contains invalid segment {part!r}",
                code="invalid_path",
            )
    return text


def _validate_leaf_entry(schema_id: int, key: bytes, value: cbor.Value) -> None:
    if schema_id == SCHEMA_DIRECTORY:
        TreeEntry.from_prolly_entry(key, value)
    elif schema_id == SCHEMA_REFS:
        validate_ref_key(key)
        if type(value) is bytes:
            if len(value) != DIGEST_SIZE:
                raise FormatError(
                    "ref prolly digest value must be 32 bytes", code="invalid_digest"
                )
        elif type(value) is list:
            if len(value) < 2:
                raise FormatError(
                    "ref conflict value must contain at least 2 digests",
                    code="wrong_arity",
                )
            digests = [_check_digest(item, "ref conflict[]") for item in value]
            if digests != sorted(set(digests)):
                raise FormatError(
                    "ref conflict digests must be strictly sorted and unique",
                    code="unsorted_entries",
                )
        else:
            raise FormatError(
                "ref prolly value must be a 32-byte digest or conflict list",
                code="invalid_digest",
            )
    elif schema_id == SCHEMA_BLOB_MAP:
        _check_digest(value, "blob-map prolly value")


@dataclass(frozen=True)
class ProllyChild:
    """Internal node pointer carrying aggregate subtree counts and bytes."""

    max_key: bytes
    child: bytes
    subtree_count: int
    subtree_bytes: int

    def __post_init__(self) -> None:
        if type(self.max_key) is not bytes:
            raise FormatError(
                "prolly child max_key must be bytes", code="invalid_format"
            )
        _check_digest(self.child, "prolly child digest")
        if type(self.subtree_count) is not int or self.subtree_count < 1:
            raise FormatError(
                "prolly child subtree_count must be >= 1", code="out_of_range"
            )
        _check_uint(self.subtree_bytes, "prolly child subtree_bytes")


@dataclass(frozen=True)
class ProllyLeaf:
    """Level-0 `SRP1` leaf node holding strictly sorted `(key, value)` pairs."""

    schema_id: int
    entries: tuple[tuple[bytes, cbor.Value], ...]

    def __post_init__(self) -> None:
        if type(self.schema_id) is not int or self.schema_id not in VALID_SCHEMAS:
            raise FormatError(
                f"unknown prolly schema_id {self.schema_id!r}", code="unknown_kind"
            )
        prev: bytes | None = None
        for key, value in self.entries:
            if type(key) is not bytes:
                raise FormatError("prolly leaf key must be bytes", code="invalid_key")
            if prev is not None and key <= prev:
                raise FormatError(
                    "prolly leaf keys must be strictly increasing",
                    code="unsorted_entries",
                )
            _validate_leaf_entry(self.schema_id, key, value)
            prev = key

    @property
    def level(self) -> int:
        return 0

    def encode(self) -> bytes:
        """Encode the leaf node as deterministic `SRP1` CBOR bytes."""
        return cbor.encode(
            [
                MAGIC_PROLLY,
                self.schema_id,
                0,
                [[key, value] for key, value in self.entries],
            ]
        )


@dataclass(frozen=True)
class ProllyInternal:
    """Internal `SRP1` node (`level` in `1..255`) holding sorted child pointers."""

    schema_id: int
    level: int
    children: tuple[ProllyChild, ...]

    def __post_init__(self) -> None:
        if type(self.schema_id) is not int or self.schema_id not in VALID_SCHEMAS:
            raise FormatError(
                f"unknown prolly schema_id {self.schema_id!r}", code="unknown_kind"
            )
        if type(self.level) is not int or not (1 <= self.level <= MAX_PROLLY_LEVEL):
            raise FormatError(
                f"prolly internal level must be in 1..{MAX_PROLLY_LEVEL}",
                code="out_of_range",
            )
        if not self.children:
            raise FormatError(
                "prolly internal node must have at least one child",
                code="empty_collection",
            )
        prev: bytes | None = None
        for child in self.children:
            if prev is not None and child.max_key <= prev:
                raise FormatError(
                    "prolly child max_key values must be strictly increasing",
                    code="unsorted_entries",
                )
            prev = child.max_key

    def encode(self) -> bytes:
        """Encode the internal node as deterministic `SRP1` CBOR bytes."""
        return cbor.encode(
            [
                MAGIC_PROLLY,
                self.schema_id,
                self.level,
                [
                    [
                        child.max_key,
                        child.child,
                        child.subtree_count,
                        child.subtree_bytes,
                    ]
                    for child in self.children
                ],
            ]
        )


ProllyNode = ProllyLeaf | ProllyInternal


def decode_prolly_node(data: bytes) -> ProllyNode:
    """Decode and validate an `SRP1` leaf or internal node."""
    try:
        raw = cbor.decode(data)
    except cbor.CodecError as error:
        raise FormatError(
            f"prolly node CBOR is invalid: {error}", code="invalid_cbor"
        ) from None
    if type(raw) is not list or len(raw) != 4:
        raise FormatError(
            "prolly node must be a 4-element CBOR array", code="wrong_arity"
        )
    if raw[0] != MAGIC_PROLLY:
        raise FormatError("prolly node magic tag must be b'SRP1'", code="bad_magic")
    schema_id = raw[1]
    level = raw[2]
    payload = raw[3]
    if type(schema_id) is not int or schema_id not in VALID_SCHEMAS:
        raise FormatError(
            f"unknown prolly schema_id {schema_id!r}", code="unknown_kind"
        )
    if type(level) is not int or not (0 <= level <= MAX_PROLLY_LEVEL):
        raise FormatError(
            f"prolly node level must be in 0..{MAX_PROLLY_LEVEL}", code="out_of_range"
        )
    if type(payload) is not list:
        raise FormatError("prolly node payload must be an array", code="invalid_format")
    if level == 0:
        entries: list[tuple[bytes, cbor.Value]] = []
        for item in payload:
            if type(item) is not list or len(item) != 2:
                raise FormatError(
                    "prolly leaf entry must be [key, value]", code="wrong_arity"
                )
            key = item[0]
            if type(key) is not bytes:
                raise FormatError("prolly leaf key must be bytes", code="invalid_key")
            entries.append((key, item[1]))
        return ProllyLeaf(schema_id=schema_id, entries=tuple(entries))
    children: list[ProllyChild] = []
    for item in payload:
        if type(item) is not list or len(item) != 4:
            raise FormatError(
                "prolly child must be [max_key, child, subtree_count, subtree_bytes]",
                code="wrong_arity",
            )
        max_key = item[0]
        child_digest = item[1]
        count = item[2]
        byte_total = item[3]
        if type(max_key) is not bytes or type(child_digest) is not bytes:
            raise FormatError(
                "prolly child max_key and digest must be bytes", code="invalid_format"
            )
        if type(count) is not int or type(byte_total) is not int:
            raise FormatError(
                "prolly child aggregates must be integers", code="invalid_format"
            )
        children.append(
            ProllyChild(
                max_key=max_key,
                child=child_digest,
                subtree_count=count,
                subtree_bytes=byte_total,
            )
        )
    return ProllyInternal(schema_id=schema_id, level=level, children=tuple(children))
