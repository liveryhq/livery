"""Structured errors and shared typing aliases for ``livery.os``."""

from __future__ import annotations

import os
from typing import Literal, TypeAlias

ErrorCode: TypeAlias = Literal[
    "io",
    "io_pair",
    "short_read",
    "offset_overflow",
    "invalid_path",
    "destination_exists",
    "lock_timeout",
    "invalid_lock_token",
    "unsupported_host",
    "missing_home_dir",
    "invalid_timestamp",
]
"""Closed snake_case error code shared 1:1 with Rust ``livery_os::OsError``."""

Durability: TypeAlias = Literal["os", "full"]
"""Storage durability policy applied before atomic publication."""

CloneMode: TypeAlias = Literal["readonly", "readonly_executable", "writable"]
"""Sharing and permission policy passed to ``clone_file`` and ``clone_tree``."""

MadeRung: TypeAlias = Literal["clone", "hardlink", "copy"]
"""Materialisation rung achieved by ``clone_file`` or ``clone_tree``."""

DirKind: TypeAlias = Literal["data", "cache", "config"]
"""User directory category passed to ``user_dir``."""

DirLayout: TypeAlias = Literal["platform", "xdg"]
"""User directory layout convention passed to ``user_dir``."""

HostKey: TypeAlias = Literal[
    "linux-arm64",
    "linux-arm64-musl",
    "linux-x64",
    "linux-x64-musl",
    "macos-arm64",
    "macos-x64",
    "windows-arm64",
    "windows-x64",
]
"""Canonical Livery 8-host identifier."""

PlatformName: TypeAlias = Literal["linux", "macos", "windows"]
"""Operating system family of a Livery host."""

ArchName: TypeAlias = Literal["arm64", "x64"]
"""CPU architecture of a Livery host."""

LinuxLibcName: TypeAlias = Literal["glibc", "musl"]
"""Linux C standard library variant."""

PathLike: TypeAlias = str | os.PathLike[str]
"""Filesystem path accepted by ``livery.os`` primitives."""

ReadableBuffer: TypeAlias = "bytes | bytearray | memoryview[int]"
"""Read-only byte buffer accepted by writers and lock tokens."""

WritableBuffer: TypeAlias = "bytearray | memoryview[int]"
"""Mutable byte buffer accepted by ``SharedFile.read_into_at``."""


class OsError(OSError):
    """Cross-platform OS or filesystem error raised by ``livery.os``.

    Subclasses Python's built-in ``OSError`` so standard ``except OSError``
    handlers and ``.errno`` / ``.filename`` / ``.filename2`` attributes work
    alongside the closed ``.code`` contract.

    Attributes:
        code: Closed ``snake_case`` error code matching Rust ``OsError.code()``.
        detail: Formatted diagnostic message from Rust ``OsError``.
    """

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = "io",
        errno: int | None = None,
        filename: str | None = None,
        filename2: str | None = None,
    ) -> None:
        """Create an ``OsError`` with *message*, *code*, and optional OS fields."""
        if errno is not None:
            if filename2 is not None:
                super().__init__(errno, message, filename, None, filename2)
            elif filename is not None:
                super().__init__(errno, message, filename)
            else:
                super().__init__(errno, message)
        else:
            super().__init__(message)
            if filename is not None:
                self.filename = filename
            if filename2 is not None:
                self.filename2 = filename2
        self.code: ErrorCode = code
        self.detail: str = message

    def __repr__(self) -> str:
        """Return an unambiguous representation including ``code`` and OS context."""
        parts = [f"{self.detail!r}", f"code={self.code!r}"]
        if self.errno is not None:
            parts.append(f"errno={self.errno!r}")
        if self.filename is not None:
            parts.append(f"filename={self.filename!r}")
        if self.filename2 is not None:
            parts.append(f"filename2={self.filename2!r}")
        return f"OsError({', '.join(parts)})"

    def __reduce__(
        self,
    ) -> tuple[object, tuple[str, ErrorCode, int | None, str | None, str | None]]:
        """Preserve ``code``, ``errno``, and paths across pickle round-trips."""
        fn1 = str(self.filename) if self.filename is not None else None
        fn2 = str(self.filename2) if self.filename2 is not None else None
        return (_rebuild_os_error, (self.detail, self.code, self.errno, fn1, fn2))


def _rebuild_os_error(
    message: str,
    code: ErrorCode,
    errno: int | None,
    filename: str | None,
    filename2: str | None,
) -> OsError:
    """Fast 5-argument constructor used by ``_native`` and ``pickle``."""
    return OsError(
        message,
        code=code,
        errno=errno,
        filename=filename,
        filename2=filename2,
    )
