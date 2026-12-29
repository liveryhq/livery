"""Native Windows PE32+ executable trampoline for tool launchers.

On Windows, a ``.cmd`` launcher routes every invocation through ``cmd.exe``,
which interprets ``^`` as an escape character, expands ``%VAR%``, and re-parses
quotes before forwarding ``%*``. Replacing ``.cmd`` with a tiny PE32+ console
executable for native binary targets lets Windows start the target directly
through ``CreateProcessW`` with the caller's raw command-line tail byte-for-byte
unchanged.

Batch targets (``.cmd`` and ``.bat``) stay behind ``.cmd`` wrappers because
``CreateProcessW`` does not execute batch scripts directly without ``cmd.exe``.

Each trampoline binary carries a small trailer appended after the PE image::

    [PE32+ image]
    [UTF-8 target path][NUL][UTF-8 quoted command-line prefix]
    [uint32_le payload_byte_length]
    [4-byte magic: b"LSHM"]
"""

from __future__ import annotations

import functools
import platform
import struct
import subprocess
from collections.abc import Sequence
from pathlib import Path

#: Trailer magic appended at the end of every generated trampoline executable.
TRAILER_MAGIC: bytes = b"LSHM"

#: Target suffixes that still require a ``.cmd`` wrapper on Windows.
SCRIPT_SUFFIXES: tuple[str, ...] = (".cmd", ".bat")

_STUB_PATHS: dict[str, Path] = {
    "x64": Path(__file__).with_name("_trampoline_x64.exe"),
    "arm64": Path(__file__).with_name("_trampoline_arm64.exe"),
}

_ARCH_ALIASES: dict[str, str] = {
    "x64": "x64",
    "windows-x64": "x64",
    "amd64": "x64",
    "x86_64": "x64",
    "arm64": "arm64",
    "windows-arm64": "arm64",
    "aarch64": "arm64",
}


def is_script_target(target: Path) -> bool:
    """Whether *target* is a Windows batch script that still needs a ``.cmd`` shim."""
    return target.suffix.lower() in SCRIPT_SUFFIXES


def format_command_prefix(target: Path, args: Sequence[str] = ()) -> str:
    """Format *target* and leading *args* as a Windows ``CreateProcessW`` prefix."""
    head = f'"{target}"'
    if not args:
        return head
    return f"{head} {subprocess.list2cmdline(args)}"


def _resolve_arch(arch: str) -> str:
    if not arch:
        machine = platform.machine().lower()
        return "arm64" if machine in ("arm64", "aarch64") else "x64"
    resolved = _ARCH_ALIASES.get(arch.lower())
    if resolved is None:
        raise ValueError(f"Unsupported Windows trampoline architecture: {arch!r}")
    return resolved


@functools.lru_cache(maxsize=2)
def _stub_bytes(arch: str) -> bytes:
    return _STUB_PATHS[arch].read_bytes()


def write_trampoline(
    dest: Path, target: Path, args: Sequence[str] = (), *, arch: str = ""
) -> Path:
    """Write a native Windows ``.exe`` trampoline at *dest* forwarding to *target*.

    Any existing symlink or file at *dest* is unlinked before writing so the
    write never follows an existing link. Returns *dest*.
    """
    resolved_arch = _resolve_arch(arch)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_symlink() or dest.exists():
        dest.unlink()
    prefix = format_command_prefix(target, args)
    payload = str(target).encode("utf-8") + b"\x00" + prefix.encode("utf-8")
    footer = struct.pack("<I", len(payload)) + TRAILER_MAGIC
    dest.write_bytes(_stub_bytes(resolved_arch) + payload + footer)
    return dest


def read_trampoline(path: Path) -> tuple[str, str] | None:
    """Read ``(target, command_prefix)`` from a trampoline at *path*, or ``None``."""
    data = path.read_bytes()
    if len(data) < 12 or data[-4:] != TRAILER_MAGIC:
        return None
    (payload_len,) = struct.unpack_from("<I", data, len(data) - 8)
    if payload_len == 0 or payload_len > len(data) - 8:
        return None
    payload = data[len(data) - 8 - payload_len : len(data) - 8]
    sep = payload.find(b"\x00")
    if sep <= 0 or sep + 1 >= len(payload):
        return None
    try:
        target = payload[:sep].decode("utf-8")
        prefix = payload[sep + 1 :].decode("utf-8")
    except UnicodeDecodeError:
        return None
    return target, prefix
