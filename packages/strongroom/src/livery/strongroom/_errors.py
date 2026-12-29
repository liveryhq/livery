"""The store's refusals, one class per thing a caller decides on.

Every error message names what was found and what was expected, so a
caller prints it and a reader knows the next action. A caller that
only wants to know "did the store refuse" catches
[livery.strongroom.StoreError][]; one that retries on a lost race
catches [livery.strongroom.RefConflict][].
"""

from __future__ import annotations

from typing import ClassVar


class StoreError(Exception):
    """The store refused an operation; `.code` classifies it and message says why."""

    _default_code: ClassVar[str] = "store_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code: str = self._default_code if code is None else code


class ManifestError(StoreError):
    """The root manifest is missing, malformed, or of another store."""

    _default_code: ClassVar[str] = "manifest_error"


class IntegrityError(StoreError):
    """Bytes do not match their name: a landing mismatch or a corrupt object."""

    _default_code: ClassVar[str] = "digest_mismatch"


class MissingObject(StoreError):
    """The named object is not in the store."""

    _default_code: ClassVar[str] = "object_missing"


class ErasedObject(StoreError):
    """The named object was erased; its tombstone says why."""

    _default_code: ClassVar[str] = "object_erased"


class UnknownNamespace(StoreError):
    """A ref names a namespace the store was not opened with."""

    _default_code: ClassVar[str] = "unknown_namespace"


class RefConflict(StoreError):
    """A compare-and-swap lost: the ref does not name the expected previous digest."""

    _default_code: ClassVar[str] = "ref_conflict"


class WriteOnceRefused(RefConflict):
    """A write-once ref already names a different digest."""

    _default_code: ClassVar[str] = "write_once_refused"


class NotFastForward(RefConflict):
    """A monotone ref's new target does not descend from its current one."""

    _default_code: ClassVar[str] = "not_fast_forward"


class LockTimeout(StoreError):
    """A live lock on the ref was not released within the timeout."""

    _default_code: ClassVar[str] = "store_busy"


class RefProtected(StoreError):
    """The ref's mutation class does not allow dropping it."""

    _default_code: ClassVar[str] = "ref_protected"


class FormatError(StoreError):
    """Encoded bytes violate a strongroom format specification."""

    _default_code: ClassVar[str] = "invalid_format"


class Unreachable(StoreError):
    """A source did not answer for this object; the fetch skips it and reports.

    Attributes:
        status: The HTTP status the source answered with, or `None` for
            transport errors and broken redirect chains.
    """

    _default_code: ClassVar[str] = "source_unavailable"

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message, code=code)
        self.status = status
