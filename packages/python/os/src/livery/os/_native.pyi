"""Type stubs for the compiled Rust extension ``livery.os._native``."""

from __future__ import annotations

from pathlib import Path
from types import TracebackType
from typing import final

from livery.os._errors import (
    ArchName,
    Durability,
    HostKey,
    LinuxLibcName,
    MadeRung,
    PathLike,
    PlatformName,
    ReadableBuffer,
    WriteableBuffer,
)

__all__ = [
    "ALL_HOSTS",
    "DEFAULT_HOSTS",
    "MAX_LOCK_TOKEN_LEN",
    "REFS_MAX_CHUNK_BYTES",
    "AtomicDir",
    "AtomicFile",
    "CloneCache",
    "Host",
    "LockFile",
    "SharedFile",
    "atomic_write",
    "atomic_write_if_absent",
    "clone_file",
    "clone_tree",
    "current_host",
    "open_readonly_shared",
    "process_alive",
    "process_start_time",
    "read_bytes_retry",
    "remove_sealed_all",
    "replace_atomic",
    "resolve_platform_data_dir",
    "resolve_xdg_cache_dir",
    "resolve_xdg_config_dir",
    "resolve_xdg_data_dir",
    "seal_readonly",
    "set_background_qos",
    "unlink_retry",
]

ALL_HOSTS: tuple[HostKey, ...]
"""All eight canonical Livery host identifiers in sorted ASCII order."""

DEFAULT_HOSTS: tuple[HostKey, ...]
"""Default six non-musl Livery host identifiers."""

MAX_LOCK_TOKEN_LEN: int
"""Maximum byte length of a ``LockFile`` owner token (256)."""

REFS_MAX_CHUNK_BYTES: int
"""Maximum byte span per ReFS ``FSCTL_DUPLICATE_EXTENTS_TO_FILE`` chunk (1 GiB)."""

@final
class SharedFile:
    """Shared read-only file handle supporting lock-free random-offset reads."""

    def __new__(cls, path: PathLike) -> SharedFile:
        """Open *path* read-only with concurrent read, write, and delete sharing."""
        ...

    @property
    def path(self) -> Path:
        """Filesystem path used to open this handle."""
        ...

    @property
    def closed(self) -> bool:
        """Whether the underlying OS file handle has been closed."""
        ...

    def read_at(self, offset: int, size: int) -> bytes:
        """Read up to *size* bytes at *offset* without mutating handle state."""
        ...

    def read_exact_at(self, offset: int, size: int) -> bytes:
        """Read *size* bytes starting at *offset*, raising ``OsError`` on short read."""
        ...

    def read_into_at(self, offset: int, buffer: WriteableBuffer) -> int:
        """Read bytes at *offset* into mutable *buffer*, returning byte count."""
        ...

    def read_exact_into_at(self, offset: int, buffer: WriteableBuffer) -> None:
        """Fill mutable *buffer* at *offset*, raising ``OsError`` on short read."""
        ...

    def close(self) -> None:
        """Close the underlying OS file descriptor idempotently."""
        ...

    def __enter__(self) -> SharedFile:
        """Enter context manager returning ``self``."""
        ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_val: BaseException | None = None,
        exc_tb: TracebackType | None = None,
    ) -> bool:
        """Close the handle on exit without suppressing body exceptions."""
        ...

    def __repr__(self) -> str:
        """Return a diagnostic representation of the handle."""
        ...

@final
class AtomicFile:
    """Same-filesystem staged ``.part`` file publishing atomically on commit."""

    def __new__(cls, target: PathLike, *, durability: Durability = "os") -> AtomicFile:
        """Create an exclusively opened sibling ``.part`` staging file for *target*."""
        ...

    @property
    def staging_path(self) -> Path:
        """Temporary sibling ``.part`` staging path."""
        ...

    @property
    def target_path(self) -> Path:
        """Final destination path replaced on commit."""
        ...

    @property
    def closed(self) -> bool:
        """Whether the staging file has already been committed or aborted."""
        ...

    def write(self, data: ReadableBuffer) -> int:
        """Write all bytes in *data* to the staging file, returning ``len(data)``."""
        ...

    def flush(self) -> None:
        """Flush buffered writes to the OS file handle."""
        ...

    def commit(self) -> None:
        """Sync according to ``durability`` and atomically replace ``target_path``."""
        ...

    def commit_if_absent(self) -> bool:
        """Publish via ``hard_link`` only if ``target_path`` does not already exist."""
        ...

    def abort(self) -> None:
        """Close and unlink the uncommitted ``.part`` staging file idempotently."""
        ...

    def __enter__(self) -> AtomicFile:
        """Enter context manager returning ``self``."""
        ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_val: BaseException | None = None,
        exc_tb: TracebackType | None = None,
    ) -> bool:
        """Commit on clean exit if still open, or abort immediately on exception."""
        ...

    def __repr__(self) -> str:
        """Return a diagnostic representation of the staged file."""
        ...

@final
class AtomicDir:
    """Same-filesystem staged ``.part`` directory publishing atomically on commit."""

    def __new__(
        cls,
        target: PathLike,
        *,
        replace: bool = True,
        durability: Durability = "os",
    ) -> AtomicDir:
        """Create a sibling ``.part`` staging directory for *target*."""
        ...

    @property
    def staging_path(self) -> Path:
        """Temporary sibling ``.part`` staging directory path."""
        ...

    @property
    def target_path(self) -> Path:
        """Final destination directory path."""
        ...

    @property
    def closed(self) -> bool:
        """Whether the staging directory has already been committed or aborted."""
        ...

    def commit_new(self) -> None:
        """Publish into ``target_path``, raising ``OsError`` if it already exists."""
        ...

    def commit_replace(self) -> None:
        """Publish into ``target_path``, replacing any existing file or directory."""
        ...

    def abort(self) -> None:
        """Tear down the uncommitted ``.part`` staging directory (even if sealed)."""
        ...

    def __enter__(self) -> AtomicDir:
        """Enter context manager returning ``self``."""
        ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_val: BaseException | None = None,
        exc_tb: TracebackType | None = None,
    ) -> bool:
        """Commit on clean exit if still open, or abort immediately on exception."""
        ...

    def __repr__(self) -> str:
        """Return a diagnostic representation of the staged directory."""
        ...

@final
class CloneCache:
    """Lock-free per-mount capability cache recording device IDs without CoW support."""

    def __init__(self) -> None:
        """Create an empty CoW capability cache."""
        ...

    def is_unsupported(self, dev_id: int) -> bool:
        """Return whether mount *dev_id* is marked as not supporting CoW cloning."""
        ...

    def mark_unsupported(self, dev_id: int) -> None:
        """Record that mount *dev_id* does not support CoW cloning."""
        ...

    def __repr__(self) -> str:
        """Return ``'CloneCache()'``."""
        ...

@final
class LockFile:
    """Cross-process token lockfile with PID-reuse-safe dead-holder recovery."""

    def __new__(
        cls,
        path: PathLike,
        *,
        token: ReadableBuffer | None = None,
        timeout: float = 5.0,
        stale_after: float | None = 30.0,
        initial_backoff: float = 0.002,
        max_backoff: float = 0.05,
    ) -> LockFile:
        """Acquire *path* atomically, recovering abandoned or stale holders."""
        ...

    @staticmethod
    def acquire(
        path: PathLike,
        *,
        token: ReadableBuffer | None = None,
        timeout: float = 5.0,
        stale_after: float | None = 30.0,
        initial_backoff: float = 0.002,
        max_backoff: float = 0.05,
    ) -> LockFile:
        """Acquire *path* atomically, recovering abandoned or stale holders."""
        ...

    @property
    def path(self) -> Path:
        """Locked file path."""
        ...

    @property
    def token(self) -> bytes:
        """Owner token bytes recorded in the lockfile."""
        ...

    @property
    def released(self) -> bool:
        """Whether this lock guard has already been released."""
        ...

    def release(self) -> bool:
        """Release the lockfile if still owned by this guard's token."""
        ...

    def __enter__(self) -> LockFile:
        """Enter context manager returning ``self``."""
        ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_val: BaseException | None = None,
        exc_tb: TracebackType | None = None,
    ) -> bool:
        """Release the lockfile on exit without suppressing body exceptions."""
        ...

    def __repr__(self) -> str:
        """Return a diagnostic representation of the lock guard."""
        ...

@final
class Host:
    """Canonical Livery 8-host target classification."""

    def __new__(cls, key: str) -> Host:
        """Parse canonical Livery host *key*."""
        ...

    @staticmethod
    def parse(key: str) -> Host:
        """Parse canonical Livery host *key*."""
        ...

    @staticmethod
    def detect(*, env_prefix: str | None = None) -> Host:
        """Detect the running machine's canonical host, honoring ``<PREFIX>_HOST``."""
        ...

    @staticmethod
    def from_parts(
        os_name: str,
        arch_name: str,
        *,
        linux_libc: LinuxLibcName | None = None,
    ) -> Host:
        """Classify raw OS, architecture, and optional Linux libc names."""
        ...

    @property
    def key(self) -> HostKey:
        """Canonical host key (for example ``'macos-arm64'``)."""
        ...

    @property
    def platform(self) -> PlatformName:
        """Operating system family (``'linux'``, ``'macos'``, or ``'windows'``)."""
        ...

    @property
    def arch(self) -> ArchName:
        """CPU architecture (``'arm64'`` or ``'x64'``)."""
        ...

    @property
    def linux_libc(self) -> LinuxLibcName | None:
        """Linux libc variant (``'glibc'`` or ``'musl'``), or ``None`` off Linux."""
        ...

    @property
    def is_musl(self) -> bool:
        """Whether this host targets musl Linux."""
        ...

    def __str__(self) -> str:
        """Return the canonical host key."""
        ...

    def __repr__(self) -> str:
        """Return ``Host('<key>')``."""
        ...

    def __hash__(self) -> int:
        """Hash the canonical host key."""
        ...

    def __eq__(self, value: object, /) -> bool:
        """Compare equality with another ``Host``."""
        ...

    def __ne__(self, value: object, /) -> bool:
        """Compare inequality with another ``Host``."""
        ...

def open_readonly_shared(path: PathLike) -> SharedFile:
    """Open *path* read-only with full concurrent read, write, and delete sharing."""
    ...

def atomic_write(
    path: PathLike,
    data: ReadableBuffer,
    *,
    durability: Durability = "os",
) -> None:
    """Atomically write *data* to *path* via a sibling ``.part`` file."""
    ...

def atomic_write_if_absent(
    path: PathLike,
    data: ReadableBuffer,
    *,
    durability: Durability = "os",
) -> bool:
    """Atomically create *path* with *data* if absent, returning whether created."""
    ...

def replace_atomic(src: PathLike, dst: PathLike) -> None:
    """Atomically replace *dst* with *src* on the same filesystem."""
    ...

def read_bytes_retry(path: PathLike) -> bytes:
    """Read all bytes of *path* using a shared handle and Windows lock retries."""
    ...

def unlink_retry(path: PathLike) -> bool:
    """Unlink *path*, returning ``False`` if absent and retrying Windows locks."""
    ...

def clone_file(
    src: PathLike,
    dst: PathLike,
    *,
    writable: bool = True,
    allow_clone: bool | None = None,
    allow_hardlink: bool | None = None,
    allow_copy: bool | None = None,
    cache: CloneCache | None = None,
) -> MadeRung:
    """Materialise file *src* at *dst* using the cheapest allowed rung."""
    ...

def clone_tree(
    src: PathLike,
    dst: PathLike,
    *,
    writable: bool = True,
    allow_clone: bool | None = None,
    allow_hardlink: bool | None = None,
    allow_copy: bool | None = None,
    cache: CloneCache | None = None,
) -> MadeRung:
    """Materialise file or tree *src* at *dst* using the cheapest allowed rung."""
    ...

def seal_readonly(path: PathLike) -> None:
    """Recursively seal *path* read-only without following symlinks."""
    ...

def remove_sealed_all(path: PathLike) -> None:
    """Tear down a sealed file, symlink, or directory tree cleanly."""
    ...

def process_alive(pid: int) -> bool:
    """Return whether OS process *pid* currently exists and has not terminated."""
    ...

def process_start_time(pid: int) -> int | None:
    """Return an incarnation-specific start timestamp for *pid*, or ``None``."""
    ...

def current_host(*, env_prefix: str | None = None) -> HostKey:
    """Detect and return the canonical Livery host key for the running machine."""
    ...

def resolve_platform_data_dir(env_prefix: str, app_name: str) -> Path:
    """Resolve a platform-native data directory honoring ``<PREFIX>_DATA_DIR``."""
    ...

def resolve_xdg_data_dir(env_prefix: str, app_name: str) -> Path:
    """Resolve an XDG data directory honoring ``<PREFIX>_DATA_DIR``."""
    ...

def resolve_xdg_cache_dir(env_prefix: str, app_name: str) -> Path:
    """Resolve an XDG cache directory honoring ``<PREFIX>_CACHE_DIR``."""
    ...

def resolve_xdg_config_dir(env_prefix: str, app_name: str) -> Path:
    """Resolve an XDG config directory honoring ``<PREFIX>_CONFIG_DIR``."""
    ...

def set_background_qos() -> None:
    """Lower the calling worker thread or process to polite background priority."""
    ...
