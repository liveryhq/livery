"""Token-verified cross-process lock backed by temp-file + hardlink."""

from __future__ import annotations

import os
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final

from livery.strongroom import cbor
from livery.strongroom._backends._local import read_bytes_retry, unlink_atomic
from livery.strongroom._errors import LockTimeout

_O_BINARY: Final[int] = getattr(os, "O_BINARY", 0)


def _default_pid_alive(pid: int) -> bool:
    from livery.strongroom._store import _PID_ALIVE

    return _PID_ALIVE(pid)


class TokenLock:
    """Cross-process (and optional in-process) token-verified lockfile."""

    def __init__(
        self,
        lock_path: Path,
        *,
        timeout: float = 5.0,
        stale_ns: int = 30_000_000_000,
        thread_lock: threading.Lock | None = None,
        label: str | None = None,
        proc_start: int | None = None,
        proc_start_probe: Callable[[int], int | None] | None = None,
    ) -> None:
        self._lock_path = lock_path
        self._dir = lock_path.parent
        self._timeout = timeout
        self._stale_ns = stale_ns
        self._thread_lock = thread_lock
        self._label = label if label is not None else lock_path.name
        self._proc_start = proc_start
        self._proc_start_probe = proc_start_probe
        self._token: str | None = None

    def __enter__(self) -> TokenLock:
        if self._thread_lock is not None:
            self._thread_lock.acquire()
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            token = secrets.token_hex(16)
            info_map: dict[str, cbor.Value] = {
                "pid": os.getpid(),
                "token": token,
                "at_ns": time.time_ns(),
            }
            if self._proc_start is not None:
                info_map["proc_start"] = self._proc_start
            payload = cbor.encode(info_map)
            deadline = time.monotonic() + self._timeout
            while True:
                tmp = self._dir / f".{self._lock_path.stem}.{token}.lock.tmp"
                fd = os.open(
                    tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY, 0o644
                )
                try:
                    os.write(fd, payload)
                finally:
                    os.close(fd)
                try:
                    os.link(tmp, self._lock_path)
                    unlink_atomic(tmp, missing_ok=True)
                    self._token = token
                    return self
                except FileExistsError:
                    unlink_atomic(tmp, missing_ok=True)
                try:
                    raw = read_bytes_retry(self._lock_path)
                    info = cbor.decode(raw)
                    holder_pid = info.get("pid") if type(info) is dict else None
                    at_ns = info.get("at_ns") if type(info) is dict else None
                    holder_start = (
                        info.get("proc_start") if type(info) is dict else None
                    )
                    dead = type(holder_pid) is int and not _default_pid_alive(
                        holder_pid
                    )
                    if (
                        not dead
                        and self._proc_start_probe is not None
                        and type(holder_pid) is int
                        and type(holder_start) is int
                    ):
                        actual_start = self._proc_start_probe(holder_pid)
                        if actual_start is not None and actual_start != holder_start:
                            dead = True
                    stale = (
                        type(at_ns) is int and (time.time_ns() - at_ns) > self._stale_ns
                    )
                    if (dead or stale) and read_bytes_retry(self._lock_path) == raw:
                        unlink_atomic(self._lock_path, missing_ok=True)
                        continue
                except (FileNotFoundError, cbor.CodecError):
                    continue
                if time.monotonic() >= deadline:
                    raise LockTimeout(f"timed out acquiring {self._label}")
                time.sleep(0.005)
        except BaseException:
            if self._thread_lock is not None:
                self._thread_lock.release()
            raise

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        try:
            if self._token is not None:
                try:
                    raw = read_bytes_retry(self._lock_path)
                    info = cbor.decode(raw)
                    if type(info) is dict and info.get("token") == self._token:
                        unlink_atomic(self._lock_path, missing_ok=True)
                except (FileNotFoundError, cbor.CodecError):
                    pass
        finally:
            self._token = None
            if self._thread_lock is not None:
                self._thread_lock.release()
