"""The store's refusals, one class per thing a caller decides on.

Every error message names what was found and what was expected, so a
caller prints it and a reader knows the next action. A caller that
only wants to know "did the store refuse" catches
[livery.strongroom.StoreError][]; one that retries on a lost race
catches [livery.strongroom.RefConflict][].
"""

from __future__ import annotations

from typing import ClassVar, Final

_FORMAT_ERROR_CODES: Final[tuple[str, ...]] = (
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
    "invalid_timestamp",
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
)


class StoreError(Exception):
    """The store refused an operation; `.code` classifies it and message says why."""

    _default_code: ClassVar[str] = "store_error"
    CODES: ClassVar[tuple[str, ...]] = tuple(
        sorted(
            {
                "digest_mismatch",
                "manifest_error",
                "not_fast_forward",
                "object_erased",
                "object_missing",
                "policy_denied",
                "ref_conflict",
                "ref_protected",
                "source_unavailable",
                "store_busy",
                "store_error",
                "unknown_namespace",
                "write_once_refused",
                *_FORMAT_ERROR_CODES,
            }
        )
    )

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        resolved_code = self._default_code if code is None else code
        if code is not None and resolved_code not in self.CODES:
            raise ValueError(
                f"unknown error code {resolved_code!r} for {type(self).__name__}"
            )
        self.code: str = resolved_code


class ManifestError(StoreError):
    """The root manifest is missing, malformed, or of another store."""

    _default_code: ClassVar[str] = "manifest_error"
    CODES: ClassVar[tuple[str, ...]] = ("manifest_error",)


class IntegrityError(StoreError):
    """Bytes do not match their name: a landing mismatch or a corrupt object."""

    _default_code: ClassVar[str] = "digest_mismatch"
    CODES: ClassVar[tuple[str, ...]] = ("digest_mismatch",)


class MissingObject(StoreError):
    """The named object is not in the store."""

    _default_code: ClassVar[str] = "object_missing"
    CODES: ClassVar[tuple[str, ...]] = ("object_missing",)


class ErasedObject(StoreError):
    """The named object was erased; its tombstone says why."""

    _default_code: ClassVar[str] = "object_erased"
    CODES: ClassVar[tuple[str, ...]] = ("object_erased",)


class UnknownNamespace(StoreError):
    """A ref names a namespace the store was not opened with."""

    _default_code: ClassVar[str] = "unknown_namespace"
    CODES: ClassVar[tuple[str, ...]] = ("unknown_namespace",)


class RefConflict(StoreError):
    """A compare-and-swap lost: the ref does not name the expected previous digest."""

    _default_code: ClassVar[str] = "ref_conflict"
    CODES: ClassVar[tuple[str, ...]] = (
        "not_fast_forward",
        "ref_conflict",
        "write_once_refused",
    )


class WriteOnceRefused(RefConflict):
    """A write-once ref already names a different digest."""

    _default_code: ClassVar[str] = "write_once_refused"
    CODES: ClassVar[tuple[str, ...]] = ("write_once_refused",)


class NotFastForward(RefConflict):
    """A monotone ref's new target does not descend from its current one."""

    _default_code: ClassVar[str] = "not_fast_forward"
    CODES: ClassVar[tuple[str, ...]] = ("not_fast_forward",)


class LockTimeout(StoreError):
    """A live lock on the ref was not released within the timeout."""

    _default_code: ClassVar[str] = "store_busy"
    CODES: ClassVar[tuple[str, ...]] = ("store_busy",)


class RefProtected(StoreError):
    """The ref's mutation class does not allow dropping it."""

    _default_code: ClassVar[str] = "ref_protected"
    CODES: ClassVar[tuple[str, ...]] = ("ref_protected",)


class FormatError(StoreError):
    """Encoded bytes violate a strongroom format specification."""

    _default_code: ClassVar[str] = "invalid_format"
    CODES: ClassVar[tuple[str, ...]] = _FORMAT_ERROR_CODES


class Unreachable(StoreError):
    """A source did not answer for this object; the fetch skips it and reports.

    Attributes:
        status: The HTTP status the source answered with, or `None` for
            transport errors and broken redirect chains.
    """

    _default_code: ClassVar[str] = "source_unavailable"
    CODES: ClassVar[tuple[str, ...]] = ("source_unavailable",)

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message, code=code)
        self.status = status
