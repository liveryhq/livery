"""Structured error types and error codes for ``livery.workshop_sdk``."""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal, TypeAlias, final

SdkErrorCode: TypeAlias = Literal[
    "unbound_host",
    "capability_denied",
    "invalid_path",
    "tool_denied",
    "exec_failed",
    "exec_timeout",
    "invalid_payload",
]
"""Closed ``snake_case`` error codes raised across the workshop SDK boundary."""

ALL_SDK_ERROR_CODES: frozenset[SdkErrorCode] = frozenset(
    {
        "unbound_host",
        "capability_denied",
        "invalid_path",
        "tool_denied",
        "exec_failed",
        "exec_timeout",
        "invalid_payload",
    }
)
"""Canonical set of all valid [livery.workshop_sdk.SdkErrorCode][] values."""


@final
class SdkError(Exception):
    """Structured failure raised by ``livery.workshop_sdk`` records or host calls.

    Attributes:
        code: Closed ``snake_case`` error code identifying the failure class.
    """

    def __init__(self, message: str, *, code: SdkErrorCode) -> None:
        """Create an ``SdkError`` with descriptive *message* and *code*.

        Args:
            message: Human-readable explanation naming the offending value.
            code: Closed error discriminant from
                [livery.workshop_sdk.SdkErrorCode][].

        Raises:
            ValueError: When *code* is not a valid ``SdkErrorCode``.
        """
        if code not in ALL_SDK_ERROR_CODES:
            raise ValueError(f"unknown SdkError code: {code!r}")
        super().__init__(message)
        self._code: SdkErrorCode = code

    @property
    def code(self) -> SdkErrorCode:
        """Closed ``snake_case`` error code for programmatic handling."""
        return self._code

    def __repr__(self) -> str:
        """Return an unambiguous developer representation including ``code``."""
        return f"SdkError({str(self)!r}, code={self._code!r})"

    def __reduce__(
        self,
    ) -> tuple[Callable[[str, SdkErrorCode], SdkError], tuple[str, SdkErrorCode]]:
        """Preserve message and ``code`` across ``pickle`` round-trips."""
        return (_rebuild_sdk_error, (str(self), self._code))


def _rebuild_sdk_error(message: str, code: SdkErrorCode) -> SdkError:
    """Reconstruct an [livery.workshop_sdk.SdkError][] during unpickling."""
    return SdkError(message, code=code)
