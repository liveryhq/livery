"""Cross-platform OS and filesystem foundation primitives, compiled in Rust.

Wraps ``livery-os`` via PyO3 with ``pathlib.Path`` ergonomics, ``OSError``
integration ([livery.os.OsError][]), GIL-released blocking I/O, and
free-threaded Python support (``gil_used = false``).

Provides five core primitive groups:

- **Atomic replacement and retries:** [livery.os.atomic_write][],
  [livery.os.atomic_write_if_absent][], [livery.os.AtomicFile][],
  [livery.os.AtomicDir][], [livery.os.replace_atomic][],
  [livery.os.read_bytes_retry][], and [livery.os.unlink_retry][].
- **Shared lock-free random-offset I/O:** [livery.os.SharedFile][] and
  [livery.os.open_readonly_shared][].
- **Four-tier CoW and hardlink materialisation:** [livery.os.clone_file][],
  [livery.os.clone_tree][], and [livery.os.CloneCache][].
- **Sealed read-only trees and safe teardown:** [livery.os.seal_readonly][] and
  [livery.os.remove_sealed_all][].
- **PID-reuse-safe token locks, 8-host discovery, and background QoS:**
  [livery.os.LockFile][], [livery.os.process_alive][],
  [livery.os.process_start_time][], [livery.os.Host][],
  [livery.os.current_host][], [livery.os.resolve_platform_data_dir][],
  [livery.os.resolve_xdg_data_dir][], [livery.os.resolve_xdg_cache_dir][],
  [livery.os.resolve_xdg_config_dir][], and [livery.os.set_background_qos][].
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

from livery.os._errors import (
    ArchName,
    Durability,
    ErrorCode,
    HostKey,
    LinuxLibcName,
    MadeRung,
    OsError,
    PathLike,
    PlatformName,
    ReadableBuffer,
    WriteableBuffer,
)
from livery.os._native import (
    ALL_HOSTS,
    DEFAULT_HOSTS,
    MAX_LOCK_TOKEN_LEN,
    REFS_MAX_CHUNK_BYTES,
    AtomicDir,
    AtomicFile,
    CloneCache,
    Host,
    LockFile,
    SharedFile,
    atomic_write,
    atomic_write_if_absent,
    clone_file,
    clone_tree,
    current_host,
    open_readonly_shared,
    process_alive,
    process_start_time,
    read_bytes_retry,
    remove_sealed_all,
    replace_atomic,
    resolve_platform_data_dir,
    resolve_xdg_cache_dir,
    resolve_xdg_config_dir,
    resolve_xdg_data_dir,
    seal_readonly,
    set_background_qos,
    unlink_retry,
)

__all__ = [
    "ALL_HOSTS",
    "DEFAULT_HOSTS",
    "MAX_LOCK_TOKEN_LEN",
    "REFS_MAX_CHUNK_BYTES",
    "ArchName",
    "AtomicDir",
    "AtomicFile",
    "CloneCache",
    "Durability",
    "ErrorCode",
    "Host",
    "HostKey",
    "LinuxLibcName",
    "LockFile",
    "MadeRung",
    "OsError",
    "PathLike",
    "PlatformName",
    "ReadableBuffer",
    "SharedFile",
    "WriteableBuffer",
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

__version__: str = _distribution_version("livery-os")
"""Installed version of the ``livery-os`` distribution."""
