"""The errors of a store, one class for each thing that a caller decides on.

Catch [livery.strongroom_rust.StoreError][] to know that the store refused. Catch a
subclass to react: a program that lost a race for a ref catches
[livery.strongroom_rust.RefConflict][] and tries again. Every error has a `code`, a
short name that stays the same when the text of the message changes.
"""

from __future__ import annotations

from typing import ClassVar, Literal, TypeAlias

FormatErrorKind: TypeAlias = Literal[
    "bad_magic",
    "compression_error",
    "dirty_view",
    "duplicate_entry",
    "empty_collection",
    "empty_recipe",
    "forbidden_char",
    "invalid_cbor",
    "invalid_chunk_size",
    "invalid_digest",
    "invalid_escape",
    "invalid_format",
    "invalid_key",
    "invalid_name",
    "invalid_path",
    "invalid_policy",
    "invalid_utf8",
    "max_depth",
    "merge_conflict",
    "missing_annotation",
    "missing_node",
    "missing_ref_target",
    "name_too_long",
    "not_nfc",
    "out_of_range",
    "reserved_name",
    "size_mismatch",
    "symlink_escape",
    "too_many_entries",
    "trailer_mismatch",
    "trailing_bytes",
    "truncated",
    "unknown_algorithm",
    "unknown_encoding",
    "unknown_kind",
    "unknown_profile",
    "unresolved_conflict",
    "unsorted_entries",
    "unsupported_flags",
    "unsupported_layout",
    "view_exists",
    "view_mismatch",
    "view_missing",
    "wrong_arity",
]
"""The codes of [livery.strongroom_rust.FormatError][]."""

ErrorCode: TypeAlias = (
    FormatErrorKind
    | Literal[
        "digest_mismatch",
        "io",
        "lock_timeout",
        "manifest_error",
        "not_fast_forward",
        "object_erased",
        "object_missing",
        "policy_denied",
        "ref_conflict",
        "ref_protected",
        "source_unavailable",
        "store_error",
        "unknown_namespace",
        "write_once_refused",
    ]
)
"""The codes of [livery.strongroom_rust.StoreError][] and all its subclasses."""


class StoreError(Exception):
    """The store refused an operation.

    Attributes:
        code: The short name of the reason.
        status: The HTTP status that a server answered with, or `None`.
    """

    default_code: ClassVar[ErrorCode] = "store_error"
    """The code of an error that is made without one."""

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode | None = None,
        status: int | None = None,
    ) -> None:
        """Create an error. Without *code* it has the `default_code` of its class."""
        super().__init__(message)
        self.message: str = message
        self.code: ErrorCode = self.default_code if code is None else code
        self.status: int | None = status

    def __str__(self) -> str:
        """Return the message."""
        return self.message

    def __reduce__(self) -> tuple[object, ...]:
        """Keep every attribute when the error is pickled."""
        return (_restore, (type(self), self.message), self.__dict__.copy())


class ManifestError(StoreError):
    """The `strongroom.cbor` of the store is missing, damaged or of another store."""

    default_code: ClassVar[ErrorCode] = "manifest_error"


class IntegrityError(StoreError):
    """The bytes do not match their digest or checksum."""

    default_code: ClassVar[ErrorCode] = "digest_mismatch"


class MissingObject(StoreError):
    """The store does not have the object."""

    default_code: ClassVar[ErrorCode] = "object_missing"


class ErasedObject(StoreError):
    """The object was erased. Its tombstone says by whom and why."""

    default_code: ClassVar[ErrorCode] = "object_erased"


class UnknownNamespace(StoreError):
    """The store was opened without this namespace."""

    default_code: ClassVar[ErrorCode] = "unknown_namespace"


class RefConflict(StoreError):
    """The ref is not what the caller expected, because another writer changed it."""

    default_code: ClassVar[ErrorCode] = "ref_conflict"


class WriteOnceRefused(RefConflict):
    """The namespace allows one write for each ref, and this ref has another target."""

    default_code: ClassVar[ErrorCode] = "write_once_refused"


class NotFastForward(RefConflict):
    """The new target of a monotone ref does not descend from the current target."""

    default_code: ClassVar[ErrorCode] = "not_fast_forward"


class RefProtected(StoreError):
    """The namespace does not allow that a ref is removed."""

    default_code: ClassVar[ErrorCode] = "ref_protected"


class FormatError(StoreError):
    """An argument or encoded bytes break a rule of the format. `code` says which."""

    default_code: ClassVar[ErrorCode] = "invalid_format"


class Unreachable(StoreError):
    """A tier or mirror did not answer for an object."""

    default_code: ClassVar[ErrorCode] = "source_unavailable"


class PolicyDenied(StoreError):
    """A server refused access with HTTP status 401, 403 or 451."""

    default_code: ClassVar[ErrorCode] = "policy_denied"


class LockTimeout(StoreError):
    """Another process kept a lock for longer than the timeout.

    Attributes:
        path: The lock file, or `None`.
    """

    default_code: ClassVar[ErrorCode] = "lock_timeout"

    def __init__(
        self,
        message: str,
        *,
        path: str | None = None,
    ) -> None:
        """Create an error for the lock file at *path*."""
        super().__init__(message)
        self.path: str | None = path


class StoreIOError(StoreError, OSError):
    """The operating system refused to read or write a file.

    It is an `OSError` too, so `errno` and `filename` have their usual meaning.
    """

    default_code: ClassVar[ErrorCode] = "io"

    def __init__(
        self,
        message: str,
        *,
        errno: int | None = None,
        filename: str | None = None,
    ) -> None:
        """Create an error for the file *filename*."""
        super().__init__(message)
        self.errno: int | None = errno
        self.filename: str | None = filename

    def __reduce__(self) -> tuple[object, ...]:
        """Keep `errno` and `filename`, which are no entries of `__dict__`."""
        state = {**self.__dict__, "errno": self.errno, "filename": self.filename}
        return (_restore, (type(self), self.message), state)


_BY_CODE: dict[str, type[StoreError]] = {
    kind.default_code: kind
    for kind in (
        StoreError,
        ManifestError,
        IntegrityError,
        MissingObject,
        ErasedObject,
        UnknownNamespace,
        RefConflict,
        WriteOnceRefused,
        NotFastForward,
        RefProtected,
        Unreachable,
        PolicyDenied,
    )
}


def _restore(kind: type[StoreError], message: str) -> StoreError:
    """Make an error for `pickle`, which sets the other attributes."""
    return kind(message)


def _rebuild(
    message: str,
    code: ErrorCode,
    status: int | None,
    path: str | None,
    errno: int | None,
) -> StoreError:
    """Make the error for the compiled module."""
    if code == "io":
        return StoreIOError(message, errno=errno, filename=path)
    if code == "lock_timeout":
        return LockTimeout(message, path=path)
    return _BY_CODE.get(code, FormatError)(message, code=code, status=status)
