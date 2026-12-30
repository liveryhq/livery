"""Local filesystem tier backend and durable sync helper."""

from __future__ import annotations

import builtins
import contextlib
import os
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final

from livery.strongroom._errors import IntegrityError, MissingObject
from livery.strongroom._formats._policy import DurabilityMode
from livery.strongroom._tier import (
    Grant,
    ObjectMeta,
    TierCapabilities,
    validate_tier_key,
)

_O_BINARY: Final[int] = getattr(os, "O_BINARY", 0)
_WIN_RETRY_ATTEMPTS: Final[int] = 60
_sleep_fn: Callable[[float], None] = time.sleep


def _retry_delay(attempt: int) -> float:
    return min(0.05, 0.002 * (1.5**attempt))


def unlink_atomic(path: Path, *, missing_ok: bool = True) -> None:
    """Unlink *path*, retrying transient Windows sharing `PermissionError`s."""
    for attempt in range(_WIN_RETRY_ATTEMPTS):
        try:
            path.unlink(missing_ok=missing_ok)
            return
        except PermissionError:
            if attempt + 1 >= _WIN_RETRY_ATTEMPTS:
                raise
            _sleep_fn(_retry_delay(attempt))


def replace_atomic(src: Path, dst: Path) -> None:
    """Replace *dst* with *src*, retrying transient Windows `PermissionError`s."""
    for attempt in range(_WIN_RETRY_ATTEMPTS):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt + 1 >= _WIN_RETRY_ATTEMPTS:
                with contextlib.suppress(OSError):
                    unlink_atomic(src, missing_ok=True)
                raise
            _sleep_fn(_retry_delay(attempt))


def read_bytes_retry(path: Path) -> bytes:
    """Read *path* bytes, retrying transient Windows sharing `PermissionError`s."""
    for attempt in range(_WIN_RETRY_ATTEMPTS):
        try:
            return path.read_bytes()
        except PermissionError:
            if attempt + 1 >= _WIN_RETRY_ATTEMPTS:
                raise
            _sleep_fn(_retry_delay(attempt))
    raise AssertionError("unreachable")  # pragma: no cover


def _default_fullfsync(fd: int) -> None:
    if sys.platform == "darwin":
        import fcntl

        ioctl_fn: Callable[[int, int, int], int] = getattr(fcntl, "fcntl")  # noqa: B009
        fullfsync_cmd = int(getattr(fcntl, "F_FULLFSYNC", 51))
        ioctl_fn(fd, fullfsync_cmd, 0)
        return
    os.fsync(fd)


_fullfsync_fn: Callable[[int], None] = _default_fullfsync
_pread_fn: Callable[[int, int, int], bytes] | None = getattr(os, "pread", None)


def durable_sync_fd(fd: int, durability: DurabilityMode) -> None:
    """Flush file descriptor *fd* according to *durability* policy."""
    if durability in ("none", "os"):
        return
    try:
        _fullfsync_fn(fd)
    except OSError:
        os.fsync(fd)


class LocalTierBackend:
    """Filesystem-backed `TierBackend` with atomic writes and `os.pread` slicing."""

    def __init__(
        self,
        root: Path,
        *,
        network_fs: bool = False,
        durability: DurabilityMode = "os",
    ) -> None:
        self.root = root
        self.durability: DurabilityMode = durability
        self.capabilities: TierCapabilities = TierCapabilities(
            random_read=True,
            conditional_put=True,
            list_prefix=True,
            local_path=True,
            network_fs=network_fs,
        )

    def _target(self, key: str) -> Path:
        validate_tier_key(key)
        return self.root / Path(*key.split("/"))

    def get(self, key: str, *, grant: Grant | None = None) -> bytes:
        del grant
        target = self._target(key)
        try:
            return read_bytes_retry(target)
        except FileNotFoundError:
            raise MissingObject(f"object {key!r} is absent") from None

    def get_range(
        self,
        key: str,
        offset: int,
        length: int,
        *,
        grant: Grant | None = None,
    ) -> bytes:
        del grant
        if offset < 0 or length < 0:
            raise ValueError("offset and length must be non-negative")
        target = self._target(key)
        try:
            fd = os.open(target, os.O_RDONLY | _O_BINARY)
        except FileNotFoundError:
            raise MissingObject(f"object {key!r} is absent") from None
        try:
            if length == 0:
                return b""
            if _pread_fn is not None:
                data = _pread_fn(fd, length, offset)
            else:
                os.lseek(fd, offset, os.SEEK_SET)
                data = os.read(fd, length)
        finally:
            os.close(fd)
        if len(data) != length:
            raise IntegrityError(
                f"short range read for {key!r} at {offset}: {len(data)} != {length}"
            )
        return data

    def get_ranges(
        self,
        key: str,
        ranges: Sequence[tuple[int, int]],
        *,
        grant: Grant | None = None,
    ) -> builtins.list[bytes]:
        return [
            self.get_range(key, offset, length, grant=grant)
            for offset, length in ranges
        ]

    def head(self, key: str, *, grant: Grant | None = None) -> ObjectMeta:
        del grant
        target = self._target(key)
        try:
            info = target.stat()
        except FileNotFoundError:
            raise MissingObject(f"object {key!r} is absent") from None
        return ObjectMeta(key=key, size=info.st_size)

    def list(
        self, prefix: str = "", *, grant: Grant | None = None
    ) -> builtins.list[ObjectMeta]:
        del grant
        if prefix:
            validate_tier_key(prefix.rstrip("/"))
        if not self.root.exists():
            return []
        found: list[ObjectMeta] = []
        for entry in sorted(self.root.rglob("*"), key=lambda p: p.as_posix()):
            if not entry.is_file() or (
                entry.name.startswith(".") and entry.name.endswith(".part")
            ):
                continue
            rel = entry.relative_to(self.root).as_posix()
            if rel.startswith(prefix):
                try:
                    size = entry.stat().st_size
                except FileNotFoundError:
                    continue
                found.append(ObjectMeta(key=rel, size=size))
        return sorted(found, key=lambda meta: meta.key)

    def place_file(
        self,
        src_tmp: Path,
        key: str,
        *,
        if_none_match: bool = False,
    ) -> bool:
        """Atomically move a synced staging file *src_tmp* into *key*."""
        target = self._target(key)
        if if_none_match and target.is_file():
            if target.stat().st_size == src_tmp.stat().st_size:
                unlink_atomic(src_tmp, missing_ok=True)
                return False
            replace_atomic(src_tmp, target)
            return True
        target.parent.mkdir(parents=True, exist_ok=True)
        if if_none_match:
            try:
                os.link(src_tmp, target)
            except FileExistsError:
                unlink_atomic(src_tmp, missing_ok=True)
                return False
            except PermissionError:
                if target.is_file():
                    unlink_atomic(src_tmp, missing_ok=True)
                    return False
                with contextlib.suppress(OSError):
                    unlink_atomic(src_tmp, missing_ok=True)
                raise
            unlink_atomic(src_tmp, missing_ok=True)
            return True
        replace_atomic(src_tmp, target)
        return True

    def put(
        self,
        key: str,
        data: bytes,
        *,
        if_none_match: bool = False,
        grant: Grant | None = None,
    ) -> bool:
        del grant
        target = self._target(key)
        if if_none_match and target.is_file() and target.stat().st_size == len(data):
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.part")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY, 0o644)
        try:
            view = memoryview(data)
            written = 0
            while written < len(data):
                written += os.write(fd, view[written:])
            durable_sync_fd(fd, self.durability)
        finally:
            os.close(fd)
        return self.place_file(tmp, key, if_none_match=if_none_match)

    def delete(self, key: str, *, grant: Grant | None = None) -> None:
        del grant
        unlink_atomic(self._target(key), missing_ok=True)

    def path(self, key: str) -> Path | None:
        target = self._target(key)
        return target if target.exists() else None
