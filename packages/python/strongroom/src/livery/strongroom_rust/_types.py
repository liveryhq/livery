"""The names of the string values that the package takes and returns."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeAlias

if TYPE_CHECKING:
    from livery.strongroom_rust._native import (
        Digest,
        FolderSource,
        HttpSource,
        OriginHint,
        Quarantine,
        RefCandidate,
    )

Algorithm: TypeAlias = Literal["sha256", "blake3"]
"""The hash function of a store."""

ConflictChoice: TypeAlias = Literal["working", "base", "delete"] | int
"""How to resolve a conflict in a view.

`"working"` takes the file as it is in the view, `"base"` the version that both sides
started from, and `"delete"` removes the path. A number takes the side at that index.
"""

DiffKind: TypeAlias = Literal["added", "removed", "modified"]
"""What happened to an entry between two trees or maps."""

DirKind: TypeAlias = Literal["flat", "large"]
"""How a directory is stored: as one object, or as a map when it is large."""

DiskEntryKind: TypeAlias = Literal[
    "file", "executable", "symlink", "directory", "other"
]
"""What a walk found at a path."""

DurabilityMode: TypeAlias = Literal["full", "os", "none"]
"""How far a write goes before it counts as done.

`"full"` waits for the disk, `"os"` hands the bytes to the operating system in an order
that a crash cannot break, and `"none"` does neither.
"""


EntryKind: TypeAlias = Literal[
    "blob",
    "executable",
    "tree",
    "symlink",
    "version",
    "large_dir",
    "conflict",
    "chunked_blob",
    "chunked_executable",
    "block_dev",
    "char_dev",
    "fifo",
    "socket",
    "whiteout",
]
"""What an entry of a tree is."""

EvictScope: TypeAlias = Literal["loose_only", "all"]
"""Which copies of an object to evict: the one in its own file, or also in packs."""

FillPolicy: TypeAlias = Literal["copy", "reference"]
"""Whether objects from a folder are copied into the store or read where they are."""

HistoryMode: TypeAlias = Literal["full", "window", "none"]
"""How much of its history a namespace keeps."""

HttpMethod: TypeAlias = Literal["GET", "HEAD"]
"""The method of an HTTP request."""

MapKind: TypeAlias = Literal["generic", "directory", "refs", "blob_map"]
"""What a map is used for."""

MergeMode: TypeAlias = Literal["lww", "conflict", "map-union"]
"""What happens when two writers change the same ref."""

MutationMode: TypeAlias = Literal["write-once", "monotone", "volatile"]
"""How the refs of a namespace may change."""

ObjectLocation: TypeAlias = Literal["packed", "loose", "erased", "absent"]
"""Where a store keeps an object."""

ObjectState: TypeAlias = Literal["present", "absent", "erased"]
"""Whether a store has an object."""

Profile: TypeAlias = Literal["portable", "permissive"]
"""Which file names a tree may have.

`"portable"` allows the names that work on every operating system.
"""

SubjectKind: TypeAlias = Literal["person", "call", "receipt", "code"]
"""Who or what did something."""

UnescapeMode: TypeAlias = Literal["auto", "always", "never"]
"""Whether escaped file names are turned back into the original names."""

CborValue: TypeAlias = Any
"""A value that CBOR can represent.

`None`, `bool`, `int`, `float`, `bytes`, `str`, a `list` of values, or a `dict` from
`str` to values.
"""

PathLike: TypeAlias = str | os.PathLike[str]
"""A path in the file system."""

ReadableBuffer: TypeAlias = "bytes | bytearray | memoryview[int]"
"""Bytes to read from."""

WritableBuffer: TypeAlias = "bytearray | memoryview[int]"
"""Bytes to write into."""


DigestLike: TypeAlias = "Digest | bytes"
"""A digest, or its 32 bytes as records have them."""

DigestMap: TypeAlias = "dict[str, Digest] | dict[str, bytes] | dict[str, DigestLike]"
"""Digests by name."""

FilterDecision: TypeAlias = "Literal['include', 'ignore'] | Quarantine"
"""What to do with a path: take it, leave it out, or leave it out and report it."""

RefExpect: TypeAlias = "Literal['any', 'absent'] | DigestLike | RefCandidate"
"""What a ref must be before it changes.

`"any"` accepts everything and `"absent"` no ref at all. A digest accepts a ref that
points to it, and a candidate also compares the metadata.
"""

Source: TypeAlias = "FolderSource | HttpSource | OriginHint"
"""A mirror that a store reads from."""


class BinaryReader(Protocol):
    """An open binary file, or any object that has its `read` method."""

    def read(self, size: int, /) -> bytes:
        """Return up to *size* bytes, and no bytes at the end."""
        ...
