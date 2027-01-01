"""The classes to derive from: a storage back end, and a filter for a walk."""

from __future__ import annotations

import builtins
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from livery.strongroom_rust._errors import FormatError

if TYPE_CHECKING:
    from livery.strongroom_rust._native import (
        Grant,
        ObjectMeta,
        TierCapabilities,
    )
    from livery.strongroom_rust._types import (
        DiskEntryKind,
        FilterDecision,
        ReadableBuffer,
    )


class Tier(Protocol):
    """A place that keeps bytes under keys, such as a directory, a server or a bucket.

    Derive from this class to keep a store somewhere new, and give an instance to
    [livery.strongroom_rust.Store.create_in][]. `LocalTier`, `MemoryTier` and `HttpTier`
    have the same methods.

    The store calls a tier from several threads. Raise
    [livery.strongroom_rust.MissingObject][] for a key that is not there, because the
    store then looks elsewhere. Any other exception stops the operation and reaches the
    caller unchanged.

    `grant` has the headers that give access to a server. A tier without access control
    ignores it.
    """

    def capabilities(self) -> TierCapabilities:
        """Say what the tier can do. The store asks once, when it opens."""
        ...

    def get(self, key: str, *, grant: Grant | None = None) -> bytes:
        """Return all bytes of *key*."""
        ...

    def get_at_most(
        self, key: str, max_length: int, *, grant: Grant | None = None
    ) -> bytes:
        """Return all bytes of *key*, or refuse when there are more than *max_length*.

        The default reads everything first. A tier that knows the size before it reads
        should do better, since this method protects against answers without an end.

        Raises:
            FormatError: The object is larger than *max_length*.
        """
        data = self.get(key, grant=grant)
        if len(data) > max_length:
            raise FormatError(
                f"object {key!r} is longer than the limit of {max_length} bytes",
                code="out_of_range",
            )
        return data

    def get_range(
        self, key: str, offset: int, length: int, *, grant: Grant | None = None
    ) -> bytes:
        """Return *length* bytes of *key* from *offset*."""
        ...

    def get_ranges(
        self,
        key: str,
        ranges: Sequence[tuple[int, int]],
        *,
        grant: Grant | None = None,
    ) -> builtins.list[bytes]:
        """Return several parts of *key*, each given as its offset and length.

        The default asks for one part at a time. The store itself does not call this.
        """
        return [
            self.get_range(key, offset, length, grant=grant)
            for offset, length in ranges
        ]

    def head(self, key: str, *, grant: Grant | None = None) -> ObjectMeta:
        """Return the size of *key* without its bytes."""
        ...

    def list(
        self, prefix: str, *, grant: Grant | None = None
    ) -> builtins.list[ObjectMeta]:
        """Return every key that starts with *prefix*."""
        ...

    def put(
        self,
        key: str,
        data: ReadableBuffer,
        *,
        if_none_match: bool = False,
        grant: Grant | None = None,
    ) -> bool:
        """Write *data* to *key*, so that a reader sees all of it or none of it.

        With *if_none_match*, keep an existing object and return `False`.
        """
        ...

    def cas(
        self,
        key: str,
        expected: bytes | None,
        new_data: ReadableBuffer,
        *,
        grant: Grant | None = None,
    ) -> bool:
        """Write *new_data* if *key* still has the bytes *expected*, in one step.

        `None` expects that there is no such key. Return `False` when the key has other
        bytes.
        """
        ...

    def remove(self, key: str, *, grant: Grant | None = None) -> None:
        """Remove *key*. A key that is not there is no error."""
        ...

    def local_path(self, key: str) -> Path | None:
        """Return the file that has the bytes of *key*, or `None` without such a file.

        The default has no files. The store itself does not call this.
        """
        del key
        return None


class WalkFilter(Protocol):
    """Decides which paths a walk over a directory takes.

    Derive from this class and give an instance to
    [livery.strongroom_rust.WriteBatch.collect][] or
    [livery.strongroom_rust.View.status][]. An exception from any method stops the
    operation and reaches the caller unchanged.
    """

    def enter_dir(self, rel_dir: str, dir_path: Path) -> None:
        """Prepare for the paths in *rel_dir*, for example by reading an ignore file.

        The default does nothing.
        """
        del rel_dir, dir_path

    def leave_dir(self) -> None:
        """Forget what the last `enter_dir` prepared. The default does nothing."""
        return

    def classify(
        self, rel_path: str, name: str, kind: DiskEntryKind, size: int
    ) -> FilterDecision:
        """Decide on one path.

        Args:
            rel_path: The path from the top of the walk, with `/` between its parts.
            name: The last part of the path.
            kind: What is at the path.
            size: The size of a file in bytes.

        Returns:
            `"include"`, `"ignore"`, or a [livery.strongroom_rust.Quarantine][] with the
            reason.
        """
        ...
