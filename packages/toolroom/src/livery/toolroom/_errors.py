"""Structured Toolroom base exception and machine-readable error codes."""

from __future__ import annotations

from typing import ClassVar


class ToolroomError(Exception):
    """Base exception for all `livery.toolroom` failures.

    Attributes:
        code: Closed ``snake_case`` machine-readable error code mapping 1:1
            to Rust error enum variants, independent of human message prose.
    """

    CODES: ClassVar[tuple[str, ...]] = ()
    _VALID_CODES: ClassVar[frozenset[str]] = frozenset()
    code: str

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        if "CODES" in cls.__dict__:
            cls._VALID_CODES = frozenset(cls.CODES)

    def __init__(self, message: str, *, code: str) -> None:
        if self._VALID_CODES and code not in self._VALID_CODES:
            raise ValueError(
                f"{type(self).__name__}: unknown error code {code!r};"
                f" expected one of {sorted(self._VALID_CODES)}"
            )
        super().__init__(message)
        self.code = code
