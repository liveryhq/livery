"""Env: lightweight per-project or named environments over the shared store.

An environment is a small directory holding:

- ``state.cbor``: single deterministic-CBOR state file (`STATE_SCHEMA = 1`)
  storing the path-independent fingerprint ``fp``, pre-merged ``env`` and
  ``paths`` hot header, ``host``, sorted managed ``links``, optional
  ``stubs`` freshness state, ``lock_sha``, per-tool ``receipts``, and
  optional ``lock_path`` / ``config_path``.
- ``bin/``: links or Windows PE32+ trampolines to every `link`-mode tool's
  executables under the machine-wide [livery.toolroom.Home][].

Readers read ``state.cbor`` fully into memory and close the handle
immediately (no ``mmap``). Writers write a sibling temporary file and
atomically replace ``state.cbor`` with ``os.replace``. Removing an
environment deletes its managed links and ``state.cbor``; cached versions
under `Home.tools` stay intact for every other environment on the machine.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shlex
import shutil
import sys
import uuid
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, ClassVar, Literal

from livery.strongroom import Source, cbor
from livery.toolroom._catalogue import (
    Catalogue,
    CatalogueError,
    installer_of,
    runtime_of,
)
from livery.toolroom._engine import (
    Ensured,
    Progress,
    StoreError,
    SupplyRequest,
    _system_deployment,
    find_in_env_bin,
    silent,
)
from livery.toolroom._errors import ToolroomError
from livery.toolroom._home import Home
from livery.toolroom._lock import LOCK_FILE, Lock
from livery.toolroom._record import (
    DOWNLOAD_KINDS,
    HOSTS,
    MODES,
    RUNTIMES,
    Deployment,
    default_mode,
    host_key,
    version_key,
)
from livery.toolroom._requirement import Constraint, Requirement

DEFAULT_ENV_DIR = ".toolroom"
"""Default project environment directory name, beside ``.venv/``."""

ENV_STATE = "state.cbor"
"""Single deterministic-CBOR environment state file inside `.toolroom/`."""

STATE_SCHEMA = 1
"""Schema version of `.toolroom/state.cbor`."""

_LEGACY_META_FILES = ("toolroom.json", "stubs.json")
_LEGACY_BIN_FILES = (".links.json",)
_LEGACY_DIRS = ("receipts",)
_SHA256_BYTES = 32


class EnvError(ToolroomError):
    """An environment operation that cannot proceed; the message names why."""

    CODES: ClassVar[tuple[str, ...]] = (
        "conflicting_targets",
        "deployment_mismatch",
        "env_not_found",
        "glibc_incompatible",
        "invalid_mode",
        "invalid_state",
        "missing_digest",
        "missing_lock_entry",
        "supply_failed",
        "unsupported_host",
    )


def _exe(name: str) -> str:
    """*name* as this platform spells an executable."""
    return f"{name}.exe" if sys.platform == "win32" else name


def _digest_to_bytes(value: str, *, where: str = "digest") -> bytes:
    """Encode ``"sha256:<64hex>"`` (or ``""``) as raw 32-byte digest (or ``b""``)."""
    if not value:
        return b""
    prefix, sep, hex_part = value.partition(":")
    if sep != ":" or prefix != "sha256" or len(hex_part) != _SHA256_BYTES * 2:
        raise EnvError(
            f"{where}: expected 'sha256:<64 lowercase hex>', got {value!r}",
            code="invalid_state",
        )
    try:
        raw = bytes.fromhex(hex_part)
    except ValueError:
        raise EnvError(
            f"{where}: invalid hex in digest {value!r}",
            code="invalid_state",
        ) from None
    if len(raw) != _SHA256_BYTES:
        raise EnvError(
            f"{where}: expected {_SHA256_BYTES}-byte digest, got {len(raw)} bytes",
            code="invalid_state",
        )
    return raw


def _bytes_to_digest(value: object, *, where: str = "digest") -> str:
    """Decode raw 32-byte CBOR ``bstr`` to ``"sha256:<64hex>"``."""
    if not isinstance(value, bytes) or len(value) != _SHA256_BYTES:
        got = (
            f"bytes({len(value)})" if isinstance(value, bytes) else type(value).__name__
        )
        raise EnvError(
            f"{where}: expected {_SHA256_BYTES}-byte CBOR bstr, got {got}",
            code="invalid_state",
        )
    return f"sha256:{value.hex()}"


def _normalize_entry_points(entries: Iterable[str]) -> tuple[str, ...]:
    """Return sorted unique executable basenames."""
    return tuple(sorted({Path(entry).name for entry in entries if entry}))


@dataclass(frozen=True)
class Stamp:
    """File-stat identity of a host, env, or system executable.

    Attributes:
        path: Absolute filesystem path of the executable.
        size: File size in bytes (unsigned 64-bit integer).
        mtime_ns: Modification time in nanoseconds (unsigned 64-bit integer).
    """

    path: str
    size: int
    mtime_ns: int

    def to_cbor(self) -> dict[str, str | int]:
        """Return the CBOR map representation with native integer fields."""
        return {"path": self.path, "size": self.size, "mtime_ns": self.mtime_ns}

    def to_display(self) -> dict[str, str | int]:
        """Return a JSON-serializable display mapping."""
        return {"path": self.path, "size": self.size, "mtime_ns": self.mtime_ns}

    @classmethod
    def from_cbor(cls, value: object, *, where: str = "stamp") -> Stamp:
        """Decode and validate a `Stamp` from a CBOR map.

        Raises:
            EnvError: with code ``"invalid_state"`` when the map shape or
                field types are invalid.
        """
        if not isinstance(value, dict):
            raise EnvError(
                f"{where}: expected CBOR map for stamp, got {type(value).__name__}",
                code="invalid_state",
            )
        expected = {"path", "size", "mtime_ns"}
        actual = set(value)
        if actual != expected:
            raise EnvError(
                f"{where}: stamp keys {sorted(actual)} do not match expected"
                f" {sorted(expected)}",
                code="invalid_state",
            )
        path = value["path"]
        size = value["size"]
        mtime_ns = value["mtime_ns"]
        if not isinstance(path, str) or not path:
            raise EnvError(
                f"{where}.path: expected non-empty string, got {path!r}",
                code="invalid_state",
            )
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise EnvError(
                f"{where}.size: expected non-negative integer, got {size!r}",
                code="invalid_state",
            )
        if isinstance(mtime_ns, bool) or not isinstance(mtime_ns, int) or mtime_ns < 0:
            raise EnvError(
                f"{where}.mtime_ns: expected non-negative integer, got {mtime_ns!r}",
                code="invalid_state",
            )
        return cls(path=path, size=size, mtime_ns=mtime_ns)


@dataclass(frozen=True)
class ToolReceipt:
    """What an environment provisioned for one tool inside `.toolroom/state.cbor`.

    Attributes:
        tool: The tool's name.
        version: The exact version provisioned.
        host: The host key it was provisioned for.
        kind: The installer kind (always in `KINDS`).
        mode: How it reached PATH, one of [livery.toolroom.MODES][].
        digest: Canonical ``"sha256:<64hex>"`` deployment or graph digest;
            encoded as raw 32-byte CBOR ``bstr`` and omitted when empty.
        tool_dir: Where the tool lives on disk.
        paths: Absolute directories added to PATH in `path` mode.
        env: Environment variables exported on activation.
        entry_points: Sorted unique executable basenames regardless of mode.
        source: ``"store"``, ``"host"``, or ``"env"``.
        answered: Version string printed by a probed host, env, or system binary.
        stamp: Stat identity of a host, env, or system executable.
        tree: Optional Strongroom unpacked content-tree digest
            (``"sha256:<64hex>"``); encoded as raw 32-byte CBOR ``bstr`` and
            omitted when empty.
    """

    tool: str
    version: str
    host: str
    kind: str
    mode: str
    digest: str = ""
    tool_dir: str = ""
    paths: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    entry_points: tuple[str, ...] = ()
    source: str = "store"
    answered: str = ""
    stamp: Stamp | None = None
    tree: str = ""

    def to_cbor(self) -> dict[str, cbor.Value]:
        """Encode the receipt as a CBOR map omitting empty defaults."""
        doc: dict[str, cbor.Value] = {
            "host": self.host,
            "kind": self.kind,
            "mode": self.mode,
            "tool": self.tool,
            "version": self.version,
        }
        if self.digest:
            doc["digest"] = _digest_to_bytes(
                self.digest, where=f"receipts.{self.tool}.digest"
            )
        if self.tree:
            doc["tree"] = _digest_to_bytes(
                self.tree, where=f"receipts.{self.tool}.tree"
            )
        if self.tool_dir:
            doc["tool_dir"] = self.tool_dir
        if self.paths:
            doc["paths"] = list(self.paths)
        if self.env:
            doc["env"] = dict(sorted(self.env.items()))
        if self.entry_points:
            doc["entry_points"] = list(_normalize_entry_points(self.entry_points))
        if self.source and self.source != "store":
            doc["source"] = self.source
        if self.answered:
            doc["answered"] = self.answered
        if self.stamp is not None:
            doc["stamp"] = self.stamp.to_cbor()
        return doc

    def to_display(self) -> dict[str, Any]:
        """Return a JSON-serializable display dict rendering digests as hex."""
        doc: dict[str, Any] = {
            "tool": self.tool,
            "version": self.version,
            "host": self.host,
            "kind": self.kind,
            "mode": self.mode,
            "source": self.source,
        }
        if self.digest:
            doc["digest"] = self.digest
        if self.tree:
            doc["tree"] = self.tree
        if self.tool_dir:
            doc["tool_dir"] = self.tool_dir
        if self.paths:
            doc["paths"] = list(self.paths)
        if self.env:
            doc["env"] = dict(sorted(self.env.items()))
        if self.entry_points:
            doc["entry_points"] = list(_normalize_entry_points(self.entry_points))
        if self.answered:
            doc["answered"] = self.answered
        if self.stamp is not None:
            doc["stamp"] = self.stamp.to_display()
        return doc

    @classmethod
    def from_cbor(
        cls, value: object, *, tool: str = "", where: str = "receipt"
    ) -> ToolReceipt:
        """Decode and validate a `ToolReceipt` from a CBOR map."""
        if not isinstance(value, dict):
            raise EnvError(
                f"{where}: expected CBOR map for receipt, got {type(value).__name__}",
                code="invalid_state",
            )
        rec_tool = value.get("tool") or tool
        if not isinstance(rec_tool, str) or not rec_tool:
            raise EnvError(
                f"{where}.tool: expected non-empty string, got {rec_tool!r}",
                code="invalid_state",
            )
        for req_key in ("version", "host", "kind", "mode"):
            raw = value.get(req_key)
            if not isinstance(raw, str):
                raise EnvError(
                    f"{where}.{req_key}: expected string, got {raw!r}",
                    code="invalid_state",
                )
        digest = (
            _bytes_to_digest(value["digest"], where=f"{where}.digest")
            if "digest" in value
            else ""
        )
        tree = (
            _bytes_to_digest(value["tree"], where=f"{where}.tree")
            if "tree" in value
            else ""
        )
        tool_dir = value.get("tool_dir", "")
        if not isinstance(tool_dir, str):
            raise EnvError(
                f"{where}.tool_dir: expected string, got {type(tool_dir).__name__}",
                code="invalid_state",
            )
        raw_paths = value.get("paths", [])
        if not isinstance(raw_paths, list) or not all(
            isinstance(item, str) for item in raw_paths
        ):
            raise EnvError(
                f"{where}.paths: expected list of strings, got {raw_paths!r}",
                code="invalid_state",
            )
        raw_env = value.get("env", {})
        if not isinstance(raw_env, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw_env.items()
        ):
            raise EnvError(
                f"{where}.env: expected map of string to string, got {raw_env!r}",
                code="invalid_state",
            )
        raw_entries = value.get("entry_points", [])
        if not isinstance(raw_entries, list) or not all(
            isinstance(item, str) for item in raw_entries
        ):
            raise EnvError(
                f"{where}.entry_points: expected list of strings, got {raw_entries!r}",
                code="invalid_state",
            )
        source = value.get("source", "store")
        if not isinstance(source, str) or not source:
            raise EnvError(
                f"{where}.source: expected non-empty string, got {source!r}",
                code="invalid_state",
            )
        answered = value.get("answered", "")
        if not isinstance(answered, str):
            raise EnvError(
                f"{where}.answered: expected string, got {type(answered).__name__}",
                code="invalid_state",
            )
        stamp = (
            Stamp.from_cbor(value["stamp"], where=f"{where}.stamp")
            if "stamp" in value
            else None
        )
        return cls(
            tool=rec_tool,
            version=value["version"],
            host=value["host"],
            kind=value["kind"],
            mode=value["mode"],
            digest=digest,
            tool_dir=tool_dir,
            paths=tuple(raw_paths),
            env=dict(sorted(raw_env.items())),
            entry_points=_normalize_entry_points(raw_entries),
            source=source,
            answered=answered,
            stamp=stamp,
            tree=tree,
        )


@dataclass(frozen=True)
class Materialised:
    """What one provisioning pass did to one tool.

    Attributes:
        receipt: The receipt written, or `None` when the tool could not
            be supplied and *strict* was off.
        installed: Whether the store installed it on this call.
        failure: Why the tool could not be supplied; empty when it was.
        note: Extra status note (for example why a host copy was passed
            over for the store's version); empty otherwise.
    """

    receipt: ToolReceipt | None
    installed: bool
    failure: str = ""
    note: str = ""


def mode_of(
    modes: Mapping[str, str] | None,
    name: str,
    kind: str,
    declared: str = "",
    *,
    paths: tuple[str, ...] = (),
    where: str = "[toolroom] modes",
) -> str:
    """The mode *name* materialises in: explicit override, record's, or kind's.

    Raises:
        EnvError: with code ``"invalid_mode"`` when the resolved mode is not
            one of `MODES`.
    """
    chosen = (modes or {}).get(name, declared) or default_mode(kind, paths)
    if chosen not in MODES:
        raise EnvError(
            f"{where} names {chosen!r} for {name}; the modes are {', '.join(MODES)}",
            code="invalid_mode",
        )
    return str(chosen)


def system_base_paths(
    host: str, environ: Mapping[str, str] | None = None
) -> tuple[str, ...]:
    """Return the closed minimal system base PATH entries for *host*.

    Raises:
        EnvError: with code ``"unsupported_host"`` when *host* is outside `HOSTS`.
    """
    if host.startswith(("linux-", "macos-")):
        return ("/usr/bin", "/bin", "/usr/sbin", "/sbin")
    if host.startswith("windows-"):
        source = os.environ if environ is None else environ
        system_root = (
            source.get("SystemRoot") or source.get("SYSTEMROOT") or "C:\\Windows"
        )
        return (
            f"{system_root}\\System32",
            system_root,
            f"{system_root}\\System32\\Wbem",
            f"{system_root}\\System32\\WindowsPowerShell\\v1.0",
        )
    raise EnvError(
        f"cannot compute system base PATH for host {host!r};"
        f" expected one of {', '.join(HOSTS)}",
        code="unsupported_host",
    )


def _entry_in_dirs(
    name: str, directories: tuple[Path, ...], *, is_windows: bool
) -> bool:
    """Whether *name* exists as a file in any directory in *directories*."""
    names = (
        (name, f"{name}.exe", f"{name}.cmd")
        if is_windows and not Path(name).suffix
        else (name,)
    )
    return any(
        (directory / candidate).is_file()
        for directory in directories
        for candidate in names
    )


def receipt_gap(
    tool: str,
    receipt: ToolReceipt,
    extra_bin: Path | Iterable[Path] | None = None,
) -> str:
    """Validate what *receipt* claims strictly by mode with no ambient PATH lookup."""
    if extra_bin is None:
        bins: tuple[Path, ...] = ()
    elif isinstance(extra_bin, Path):
        bins = (extra_bin,)
    else:
        bins = tuple(extra_bin)
    is_windows = sys.platform == "win32" or receipt.host.startswith("windows-")
    if receipt.stamp is not None:
        current = _stamp(Path(receipt.stamp.path))
        if current is None:
            label = "env binary" if receipt.source == "env" else "stamped binary"
            return f"MISSING ({label} {receipt.stamp.path} is not there)"
        if (
            current.size != receipt.stamp.size
            or current.mtime_ns != receipt.stamp.mtime_ns
        ):
            label = "env binary" if receipt.source == "env" else "stamped binary"
            return (
                f"MISSING ({label} {receipt.stamp.path} changed since receipt"
                " was written)"
            )
    if receipt.mode == "link":
        for name in receipt.entry_points:
            if not _entry_in_dirs(name, bins, is_windows=is_windows):
                return f"MISSING (the receipt names {name}, which does not run in bin)"
    elif receipt.mode == "path":
        path_dirs = tuple(map(Path, receipt.paths))
        for spelled in receipt.paths:
            if not Path(spelled).is_dir():
                return f"MISSING (the receipt's path {spelled} is not there)"
        for name in receipt.entry_points:
            if not _entry_in_dirs(name, path_dirs, is_windows=is_windows):
                return (
                    f"MISSING (the receipt names {name}, which does not run in paths)"
                )
    elif receipt.mode == "none" and receipt.stamp is None:
        if receipt.source == "env":
            if not receipt.tool_dir or not Path(receipt.tool_dir).is_dir():
                return (
                    f"MISSING (env directory {receipt.tool_dir or '(unset)'}"
                    " is not there)"
                )
            if find_in_env_bin(Path(receipt.tool_dir), tool) is None:
                return f"MISSING ({tool} is not in {receipt.tool_dir})"
        elif receipt.tool_dir and not Path(receipt.tool_dir).is_dir():
            return f"MISSING (the store no longer holds {receipt.tool_dir})"
    for key, value in sorted(receipt.env.items()):
        named = Path(value)
        if named.is_absolute() and not named.exists():
            return f"MISSING ({key} names {value}, which is not there)"
    return ""


def _stamp(found: Path) -> Stamp | None:
    """The stat identity of *found*, or ``None`` if it cannot be statted."""
    try:
        info = found.stat()
    except OSError:
        return None
    return Stamp(path=str(found), size=info.st_size, mtime_ns=info.st_mtime_ns)


def _runtimes_first(
    wanted: tuple[str, ...], lock: Lock, catalogue: Catalogue
) -> tuple[str, ...]:
    """*wanted* with each runtime, installer, and base ahead of dependents."""
    needed: list[str] = []
    for name in wanted:
        listed = catalogue.listed(name)
        for dep in (runtime_of(listed), installer_of(listed), listed.extends):
            if dep and dep not in needed:
                needed.append(dep)
    if not needed:
        return wanted
    rest = tuple(name for name in wanted if name not in needed)
    return (*(dep for dep in needed if dep in lock.tools), *rest)


def _ps_quote(value: str) -> str:
    """Single-quote *value* for PowerShell."""
    return "'" + value.replace("'", "''") + "'"


def _posix_path_entry(entry: str) -> str:
    r"""Convert a Windows drive path ``C:\foo`` to MSYS ``/c/foo`` for POSIX PATH."""
    if (
        len(entry) >= 3
        and entry[0].isalpha()
        and entry[1] == ":"
        and entry[2] in ("\\", "/")
    ):
        rest = entry[2:].replace("\\", "/")
        return f"/{entry[0].lower()}{rest}"
    if len(entry) == 2 and entry[0].isalpha() and entry[1] == ":":
        return f"/{entry[0].lower()}"
    return entry


def _fingerprint(host: str, receipts: Mapping[str, ToolReceipt]) -> bytes:
    """Compute the path-independent SHA-256 fingerprint of *host* and *receipts*."""
    tools_map: dict[str, cbor.Value] = {}
    for name in sorted(receipts):
        rec = receipts[name]
        entry: dict[str, cbor.Value] = {
            "kind": rec.kind,
            "mode": rec.mode,
            "version": rec.version,
        }
        if rec.answered:
            entry["answered"] = rec.answered
        if rec.digest:
            entry["digest"] = _digest_to_bytes(
                rec.digest, where=f"receipts.{name}.digest"
            )
        if rec.entry_points:
            entry["entry_points"] = list(_normalize_entry_points(rec.entry_points))
        if rec.source and rec.source != "store":
            entry["source"] = rec.source
        tools_map[name] = entry
    return hashlib.sha256(cbor.encode({"host": host, "tools": tools_map})).digest()


def _merge_emission(
    bin_dir: Path, receipts: Mapping[str, ToolReceipt]
) -> tuple[list[str], dict[str, str]]:
    """Fold ``paths`` and ``env`` strictly in sorted tool-name ASCII order."""
    ordered = [receipts[name] for name in sorted(receipts)]
    paths: list[str] = []
    env: dict[str, str] = {}
    if any(rec.mode == "link" for rec in ordered):
        paths.append(str(bin_dir))
    for rec in ordered:
        if rec.mode == "path":
            for entry in rec.paths:
                if entry not in paths:
                    paths.append(entry)
        for key in sorted(rec.env):
            env[key] = rec.env[key]
    return paths, dict(sorted(env.items()))


def _read_state_bytes(path: Path) -> bytes | None:
    """Read *path* completely and close its handle immediately (no mmap)."""
    try:
        with path.open("rb") as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def _legacy_previous_links(bin_dir: Path) -> tuple[str, ...]:
    """Read managed link names from a legacy ``.links.json`` file, if present."""
    manifest = bin_dir / ".links.json"
    if manifest.is_symlink() or not manifest.is_file():
        return ()
    with contextlib.suppress(OSError, ValueError):
        raw = json.loads(manifest.read_text(encoding="utf-8"))
        if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
            return tuple(raw)
    return ()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write *data* atomically via a sibling temp file, skipping identical bytes."""
    existing = _read_state_bytes(path)
    if existing == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with tmp.open("wb") as handle:
            handle.write(data)
            handle.flush()
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _validate_stubs_map(value: object, *, where: str) -> dict[str, Any]:
    """Validate the optional ``stubs`` sub-document inside `state.cbor`."""
    if not isinstance(value, dict):
        raise EnvError(
            f"{where}: expected CBOR map for stubs, got {type(value).__name__}",
            code="invalid_state",
        )
    digest = value.get("digest", b"")
    if digest != b"" and (
        not isinstance(digest, bytes) or len(digest) != _SHA256_BYTES
    ):
        raise EnvError(
            f"{where}.digest: expected {_SHA256_BYTES}-byte CBOR bstr,"
            f" got {type(digest).__name__}",
            code="invalid_state",
        )
    targets = value.get("targets", {})
    if not isinstance(targets, dict):
        raise EnvError(
            f"{where}.targets: expected CBOR map, got {type(targets).__name__}",
            code="invalid_state",
        )
    return (
        {"digest": digest, "targets": dict(targets)}
        if digest
        else {"targets": dict(targets)}
    )


@dataclass(frozen=True)
class Env:
    """A tool environment at *directory*, backed by the machine's shared store.

    Attributes:
        directory: Root directory of the environment (for example
            ``<project>/.toolroom`` or ``<home>/envs/<name>``).
    """

    directory: Path

    @classmethod
    def for_project(cls, root: Path) -> Env:
        """The default project environment under *root*: ``<root>/.toolroom``."""
        return cls(root / DEFAULT_ENV_DIR)

    @classmethod
    def named(cls, home: Home, name: str) -> Env:
        """A named environment under *home*'s ``envs/`` directory."""
        return cls(home.env_dir(name))

    @property
    def bin_dir(self) -> Path:
        """Directory holding linked executables and Windows trampolines."""
        return self.directory / "bin"

    @property
    def state_path(self) -> Path:
        """Single deterministic-CBOR state file inside this environment."""
        return self.directory / ENV_STATE

    def _clean_legacy_files(self) -> bool:
        """Remove any leftover legacy files or directories inside this environment."""
        removed = False
        for filename in _LEGACY_META_FILES:
            legacy = self.directory / filename
            if legacy.is_file() or legacy.is_symlink():
                legacy.unlink()
                removed = True
        for filename in _LEGACY_BIN_FILES:
            legacy = self.directory / "bin" / filename
            if legacy.is_file() or legacy.is_symlink():
                legacy.unlink()
                removed = True
        for dirname in _LEGACY_DIRS:
            legacy = self.directory / dirname
            if legacy.is_dir():
                shutil.rmtree(legacy)
                removed = True
        return removed

    def state(self) -> dict[str, Any]:
        """Read and validate ``state.cbor``; return ``{}`` when absent.

        Reads the entire file into memory and closes the handle immediately.

        Raises:
            EnvError: with code ``"invalid_state"`` when ``state.cbor`` cannot
                be decoded or does not match `STATE_SCHEMA`.
        """
        raw = _read_state_bytes(self.state_path)
        if raw is None:
            return {}
        try:
            data = cbor.decode(raw)
        except cbor.CodecError as error:
            raise EnvError(
                f"{self.state_path}: corrupt CBOR state ({error})",
                code="invalid_state",
            ) from None
        if not isinstance(data, dict):
            raise EnvError(
                f"{self.state_path}: expected CBOR map at root,"
                f" got {type(data).__name__}",
                code="invalid_state",
            )
        schema = data.get("schema")
        if isinstance(schema, bool) or schema != STATE_SCHEMA:
            raise EnvError(
                f"{self.state_path}: unsupported state schema {schema!r};"
                f" expected {STATE_SCHEMA}",
                code="invalid_state",
            )
        if "fp" in data and (
            not isinstance(data["fp"], bytes) or len(data["fp"]) != _SHA256_BYTES
        ):
            raise EnvError(
                f"{self.state_path}: field 'fp' must be a {_SHA256_BYTES}-byte bstr",
                code="invalid_state",
            )
        if "lock_sha" in data and (
            not isinstance(data["lock_sha"], bytes)
            or len(data["lock_sha"]) != _SHA256_BYTES
        ):
            raise EnvError(
                f"{self.state_path}: field 'lock_sha' must be a"
                f" {_SHA256_BYTES}-byte bstr",
                code="invalid_state",
            )
        if "receipts" in data and not isinstance(data["receipts"], dict):
            raise EnvError(
                f"{self.state_path}: field 'receipts' must be a CBOR map",
                code="invalid_state",
            )
        if "links" in data and (
            not isinstance(data["links"], list)
            or not all(isinstance(item, str) for item in data["links"])
        ):
            raise EnvError(
                f"{self.state_path}: field 'links' must be a list of strings",
                code="invalid_state",
            )
        if "paths" in data and (
            not isinstance(data["paths"], list)
            or not all(isinstance(item, str) for item in data["paths"])
        ):
            raise EnvError(
                f"{self.state_path}: field 'paths' must be a list of strings",
                code="invalid_state",
            )
        if "env" in data and (
            not isinstance(data["env"], dict)
            or not all(
                isinstance(k, str) and isinstance(v, str)
                for k, v in data["env"].items()
            )
        ):
            raise EnvError(
                f"{self.state_path}: field 'env' must be a string-to-string map",
                code="invalid_state",
            )
        if "stubs" in data:
            _validate_stubs_map(data["stubs"], where=f"{self.state_path}.stubs")
        return dict(data)

    def fingerprint(self) -> bytes | None:
        """Return the raw 32-byte path-independent fingerprint, or ``None``."""
        data = self.state()
        fp = data.get("fp")
        if isinstance(fp, bytes) and len(fp) == _SHA256_BYTES:
            return fp
        return None

    def receipts(self) -> dict[str, ToolReceipt]:
        """Every receipt recorded in ``state.cbor``, sorted by tool name."""
        data = self.state()
        raw_receipts = data.get("receipts", {})
        found: dict[str, ToolReceipt] = {}
        for name in sorted(raw_receipts):
            found[name] = ToolReceipt.from_cbor(
                raw_receipts[name],
                tool=str(name),
                where=f"{self.state_path}.receipts.{name}",
            )
        return found

    def metadata(self) -> dict[str, str]:
        """``host``, ``lock``, ``config``, and ``lock_sha`` from ``state.cbor``."""
        data = self.state()
        if not data:
            return {}
        out: dict[str, str] = {}
        if isinstance(data.get("host"), str) and data["host"]:
            out["host"] = data["host"]
        if isinstance(data.get("lock_path"), str) and data["lock_path"]:
            out["lock"] = data["lock_path"]
        if isinstance(data.get("config_path"), str) and data["config_path"]:
            out["config"] = data["config_path"]
        lock_sha = data.get("lock_sha")
        if isinstance(lock_sha, bytes) and len(lock_sha) == _SHA256_BYTES:
            out["lock_sha"] = f"sha256:{lock_sha.hex()}"
        return out

    def stubs_state(self) -> dict[str, Any]:
        """Return the optional ``stubs`` sub-document from ``state.cbor``, or ``{}``."""
        data = self.state()
        stubs = data.get("stubs")
        if stubs is None:
            return {}
        return _validate_stubs_map(stubs, where=f"{self.state_path}.stubs")

    def write_stubs_state(self, stubs_doc: Mapping[str, Any] | None) -> None:
        """Atomically update ``stubs`` inside ``state.cbor``, keeping other fields."""
        existing = self.state()
        normalized: dict[str, Any] | None = None
        if stubs_doc is not None:
            checked = _validate_stubs_map(stubs_doc, where=f"{self.state_path}.stubs")
            if checked.get("targets"):
                normalized = checked
        if normalized is None and not existing.get("receipts"):
            if self.state_path.is_file():
                self.state_path.unlink()
            self._clean_legacy_files()
            return
        doc = dict(existing)
        doc["schema"] = STATE_SCHEMA
        if normalized is not None:
            doc["stubs"] = normalized
        else:
            doc.pop("stubs", None)
        _atomic_write_bytes(self.state_path, cbor.encode(doc))
        self._clean_legacy_files()

    def write_receipts(
        self,
        receipts: Mapping[str, ToolReceipt] | Iterable[ToolReceipt],
        *,
        host: str = "",
        links: Iterable[str] = (),
        lock_sha: bytes = b"",
        lock_path: str = "",
        config_path: str = "",
    ) -> None:
        """Atomically write ``state.cbor`` preserving any existing ``stubs`` entry."""
        if isinstance(receipts, Mapping):
            rec_map = {str(k): v for k, v in sorted(receipts.items())}
        else:
            rec_map = {
                rec.tool: rec for rec in sorted(receipts, key=lambda item: item.tool)
            }
        try:
            existing = self.state()
        except EnvError:
            existing = {}
        eff_host = (
            host
            or (
                existing["host"]
                if isinstance(existing.get("host"), str) and existing["host"]
                else ""
            )
            or (next(iter(rec_map.values())).host if rec_map else host_key())
        )
        paths, env = _merge_emission(self.bin_dir, rec_map)
        doc: dict[str, cbor.Value] = {
            "fp": _fingerprint(eff_host, rec_map),
            "env": env,
            "host": eff_host,
            "links": sorted(set(links)),
            "paths": paths,
            "schema": STATE_SCHEMA,
            "receipts": {name: rec_map[name].to_cbor() for name in sorted(rec_map)},
        }
        if "stubs" in existing:
            doc["stubs"] = existing["stubs"]
        if lock_sha:
            if len(lock_sha) != _SHA256_BYTES:
                raise EnvError(
                    f"lock_sha: expected {_SHA256_BYTES} bytes, got {len(lock_sha)}",
                    code="invalid_state",
                )
            doc["lock_sha"] = lock_sha
        if lock_path:
            doc["lock_path"] = lock_path
        if config_path:
            doc["config_path"] = config_path
        _atomic_write_bytes(self.state_path, cbor.encode(doc))
        self._clean_legacy_files()

    def clear_receipts(self) -> bool:
        """Remove ``state.cbor`` and managed ``bin/`` links, keeping user files."""
        return self.remove()

    def _fresh_cached_receipt(
        self,
        name: str,
        *,
        expected_source: str,
        expected_version: str = "",
        expected_mode: str = "",
        env_bin: Path | None = None,
        min_version: str = "",
        constraints: tuple[Constraint, ...] = (),
        held: Mapping[str, ToolReceipt] | None = None,
    ) -> ToolReceipt | None:
        """Return *name*'s cached receipt when its file stat stamp still holds."""
        if held is None:
            try:
                held = self.receipts()
            except EnvError:
                return None
        receipt = held.get(name)
        if receipt is None:
            return None
        if receipt.source != expected_source or receipt.stamp is None:
            return None
        if expected_mode and receipt.mode != expected_mode:
            return None
        stamped = Path(receipt.stamp.path)
        if expected_source == "env":
            if env_bin is None or stamped.parent != env_bin:
                return None
            if expected_version and receipt.version != expected_version:
                return None
        if _stamp(stamped) != receipt.stamp:
            return None
        if min_version and (
            not receipt.answered
            or not Constraint(">=", min_version).satisfied_by(receipt.answered)
        ):
            return None
        if constraints and any(
            not c.satisfied_by(receipt.answered) for c in constraints
        ):
            return None
        return receipt

    def _fresh_host_receipt(
        self,
        name: str,
        min_version: str = "",
        constraints: tuple[Constraint, ...] = (),
        *,
        expected_mode: str = "",
        held: Mapping[str, ToolReceipt] | None = None,
    ) -> ToolReceipt | None:
        """*name*'s receipt when a host copy served and the same file still stands."""
        return self._fresh_cached_receipt(
            name,
            expected_source="host",
            expected_mode=expected_mode,
            min_version=min_version,
            constraints=constraints,
            held=held,
        )

    def _fresh_env_receipt(
        self,
        name: str,
        expected_version: str,
        env_bin: Path | None,
        min_version: str,
        constraints: tuple[Constraint, ...] = (),
        *,
        held: Mapping[str, ToolReceipt] | None = None,
    ) -> ToolReceipt | None:
        """*name*'s receipt when an env copy served and still matches on disk."""
        return self._fresh_cached_receipt(
            name,
            expected_source="env",
            expected_version=expected_version,
            env_bin=env_bin,
            min_version=min_version,
            constraints=constraints,
            held=held,
        )

    def emission(self) -> tuple[tuple[str, ...], dict[str, str]]:
        """PATH entries and environment variables read from ``state.cbor`` header."""
        data = self.state()
        if not data:
            return (), {}
        paths = tuple(str(entry) for entry in data.get("paths", ()))
        env = {str(k): str(v) for k, v in sorted(data.get("env", {}).items())}
        return paths, env

    def emit(
        self,
        shell: Literal["posix", "windows"] = "posix",
        *,
        isolated: bool = False,
        environ: Mapping[str, str] | None = None,
    ) -> str:
        """Render shell commands that activate this environment on *shell*."""
        data = self.state()
        paths = tuple(str(entry) for entry in data.get("paths", ()))
        env = {str(k): str(v) for k, v in sorted(data.get("env", {}).items())}
        lines: list[str] = []
        if isolated:
            host = (
                data["host"]
                if isinstance(data.get("host"), str) and data["host"]
                else host_key()
            )
            full_paths = (*paths, *system_base_paths(host, environ))
            if shell == "posix":
                joined = ":".join(_posix_path_entry(p) for p in full_paths)
                lines.append(f"export PATH={shlex.quote(joined)}")
            else:
                joined = ";".join(full_paths)
                lines.append(f"$env:PATH = {_ps_quote(joined)}")
        elif shell == "posix":
            if paths:
                joined = ":".join(_posix_path_entry(p) for p in paths)
                lines.append(f'export PATH={shlex.quote(joined)}:"$PATH"')
        else:
            if paths:
                joined = ";".join(paths)
                lines.append(f'$env:PATH = {_ps_quote(joined)} + ";" + $env:PATH')
        if shell == "posix":
            for key, value in sorted(env.items()):
                lines.append(f"export {key}={shlex.quote(value)}")
        else:
            for key, value in sorted(env.items()):
                lines.append(f"$env:{key} = {_ps_quote(value)}")
        return "\n".join(lines) + ("\n" if lines else "")

    def create(
        self,
        lock: Lock,
        catalogue: Catalogue,
        *,
        home: Home,
        sources: Iterable[Source] = (),
        offline: bool = False,
        strict: bool = True,
        strict_sources: bool = False,
        modes: Mapping[str, str] | None = None,
        modes_where: str = "[toolroom] modes",
        floors: Mapping[str, tuple[str, str]] | None = None,
        requirements: Iterable[Requirement] = (),
        names: tuple[str, ...] = (),
        lock_path: Path | None = None,
        config_path: Path | None = None,
        env_bin: Path | None = None,
        host: str = "",
        host_glibc: str | None = None,
        progress: Progress = silent,
    ) -> tuple[Materialised, ...]:
        """Provision *lock* into this env, writing links and atomic ``state.cbor``.

        Idempotent: repeated calls reuse already-cached store views,
        unchanged stat stamps for `host`, `env`, and `system` tools, and
        leave ``state.cbor`` untouched when bytes already match. When *names*
        is empty (full bundle), receipts for tools no longer in *lock* are
        pruned.

        Raises:
            EnvError: when a requested tool is absent from *lock* or not
                locked for this host, when a mode override is invalid, or
                when a required tool cannot be supplied under ``strict=True``.
        """
        import livery.toolroom as _env

        store = _env.Store(
            home,
            host=host,
            sources=tuple(sources),
            offline=offline,
            strict_sources=strict_sources,
            progress=progress,
        )
        host = store.host
        here = lock.on_host(host)
        wanted = names or here
        for name in wanted:
            if name not in lock.tools:
                raise EnvError(
                    f"{name} is not in {LOCK_FILE}; the lock holds"
                    f" {', '.join(sorted(lock.tools)) or 'nothing'}",
                    code="missing_lock_entry",
                )
            if name not in here:
                raise EnvError(
                    f"{name} is locked for {', '.join(lock.tools[name].on)} and not"
                    f" for this host ({host}); the sites require it there alone",
                    code="missing_lock_entry",
                )

        try:
            prior_state = self.state()
            prior_receipts = self.receipts()
        except EnvError:
            prior_state = {}
            prior_receipts = {}
        previous_links = (
            tuple(str(x) for x in prior_state["links"])
            if "links" in prior_state
            else _legacy_previous_links(self.bin_dir)
        )

        floor_map = floors or {}
        req_constraints: dict[str, list[Constraint]] = {}
        constraint_sites: dict[str, list[str]] = {}
        for req in requirements:
            if req.constraints and req.on((host,)):
                req_constraints.setdefault(req.name, []).extend(req.constraints)
                if req.site:
                    constraint_sites.setdefault(req.name, []).append(
                        f"{req} ({req.site})"
                    )
        done_by_name: dict[str, Materialised] = {}
        linked: list[tuple[ToolReceipt, Ensured]] = []
        if names:
            expanded = list(wanted)
            wanted_set = set(expanded)
            for candidate in here:
                if candidate in wanted_set or candidate not in prior_receipts:
                    continue
                cand_listed = catalogue.tools.get(candidate)
                if cand_listed is not None and cand_listed.extends in wanted_set:
                    expanded.append(candidate)
                    wanted_set.add(candidate)
            wanted = tuple(expanded)
        wanted = _runtimes_first(wanted, lock, catalogue)
        overlays_for_base: dict[str, list[str]] = {}
        for name in wanted:
            ext_listed = catalogue.listed(name)
            if ext_listed.extends:
                ext_mode = mode_of(
                    modes, name, ext_listed.kind, ext_listed.mode, where=modes_where
                )
                if ext_mode != "none":
                    raise EnvError(
                        f"{modes_where}.{name} = {ext_mode!r}: {name} extends"
                        f" {ext_listed.extends} and only supports mode 'none'",
                        code="invalid_mode",
                    )
                overlays_for_base.setdefault(ext_listed.extends, []).append(name)
        tool_exes: dict[str, Path] = {}
        requests: list[SupplyRequest] = []
        pending_meta: dict[str, tuple[str, str, Deployment | None, str]] = {}
        exclude_bins = (self.bin_dir,)

        for name in wanted:
            locked = lock.tools[name]
            listed = catalogue.listed(name)
            tool_constraints = tuple(dict.fromkeys(req_constraints.get(name, ())))
            floor, site = listed.min_version, ""
            asked = (
                floor_map.get(name) if (listed.kind == "system" or locked.env) else None
            )
            if asked is not None and (
                not floor or version_key(asked[0]) > version_key(floor)
            ):
                floor, site = asked
            note = ""
            if locked.env:
                fresh_env = self._fresh_env_receipt(
                    name,
                    locked.version,
                    env_bin,
                    floor,
                    tool_constraints,
                    held=prior_receipts,
                )
                if fresh_env is not None:
                    done_by_name[name] = Materialised(fresh_env, False)
                    continue
                pending_meta[name] = (floor, site, None, "")
                requests.append(
                    SupplyRequest(
                        name,
                        "env",
                        locked.version,
                        None,
                        package=listed.package,
                        min_version=floor,
                        env_bin=env_bin,
                        constraints=tool_constraints,
                    )
                )
                continue
            if locked.allow_host and name not in overlays_for_base:
                asked = floor_map.get(name)
                host_floor = asked[0] if asked is not None else listed.min_version
                host_mode = mode_of(modes, name, "system", "", where=modes_where)
                fresh = self._fresh_host_receipt(
                    name,
                    min_version=host_floor,
                    constraints=tool_constraints,
                    expected_mode=host_mode,
                    held=prior_receipts,
                )
                if fresh is not None:
                    if (name in RUNTIMES or name == "uv") and fresh.stamp is not None:
                        tool_exes[name] = Path(fresh.stamp.path)
                    if fresh.mode == "link" and fresh.entry_points:
                        linked.append(
                            (
                                fresh,
                                Ensured(
                                    name,
                                    fresh.version,
                                    False,
                                    Path(fresh.tool_dir),
                                    _system_deployment(fresh.entry_points),
                                    None,
                                    fresh.answered,
                                ),
                            )
                        )
                    done_by_name[name] = Materialised(fresh, False)
                    continue
                declared_entries: tuple[str, ...] = ()
                if listed.kind in DOWNLOAD_KINDS:
                    try:
                        dep_info = catalogue.deployment(name, locked.version, host)
                        declared_entries = dep_info.entry_points
                    except CatalogueError:
                        declared_entries = ()
                try:
                    served = store.supply(
                        name,
                        "system",
                        locked.version,
                        None,
                        package=listed.package,
                        min_version=host_floor,
                        constraints=tool_constraints,
                        version_args=listed.version_args,
                        exclude_path_dirs=exclude_bins,
                        entry_points=declared_entries,
                    )
                except StoreError as error:
                    note = f"{error}; the store's {locked.version} serves"
                else:
                    found_name = (
                        served.deployment.entry_points[0]
                        if served.deployment.entry_points
                        else _exe(name)
                    )
                    found = served.tool_dir / found_name
                    if name in RUNTIMES or name == "uv":
                        tool_exes[name] = found
                    host_paths = (str(served.tool_dir),) if host_mode == "path" else ()
                    receipt = ToolReceipt(
                        name,
                        locked.version,
                        host,
                        listed.kind,
                        host_mode,
                        tool_dir=str(served.tool_dir),
                        paths=host_paths,
                        entry_points=_normalize_entry_points((found_name,)),
                        source="host",
                        answered=served.answered,
                        stamp=_stamp(found),
                    )
                    if host_mode == "link":
                        linked.append((receipt, served))
                    done_by_name[name] = Materialised(receipt, False)
                    continue
            if listed.kind == "system":
                sys_mode = mode_of(
                    modes, name, listed.kind, listed.mode, where=modes_where
                )
                fresh_sys = self._fresh_cached_receipt(
                    name,
                    expected_source="store",
                    expected_mode=sys_mode,
                    min_version=floor,
                    constraints=tool_constraints,
                    held=prior_receipts,
                )
                if fresh_sys is not None:
                    if fresh_sys.mode == "link" and fresh_sys.entry_points:
                        linked.append(
                            (
                                fresh_sys,
                                Ensured(
                                    name,
                                    fresh_sys.version,
                                    False,
                                    Path(fresh_sys.tool_dir),
                                    _system_deployment(fresh_sys.entry_points),
                                    None,
                                    fresh_sys.answered,
                                ),
                            )
                        )
                    done_by_name[name] = Materialised(fresh_sys, False)
                    continue
            deployment: Deployment | None = None
            if listed.kind in DOWNLOAD_KINDS:
                try:
                    deployment = catalogue.deployment(name, locked.version, host)
                except CatalogueError as error:
                    reason = f"{name} {locked.version}: not locked for {host}: {error}"
                    if strict and not locked.optional:
                        raise EnvError(reason, code="missing_lock_entry") from None
                    done_by_name[name] = Materialised(None, False, reason)
                    continue
                expected = locked.hosts.get(host)
                actual = deployment.digest()
                if expected is None:
                    reason = (
                        f"{name} {locked.version}: {LOCK_FILE} pins no deployment"
                        f" digest for {host}; run `fm toolroom.lock` or"
                        " `toolroom lock`"
                    )
                    if strict and not locked.optional:
                        raise EnvError(reason, code="missing_digest")
                    done_by_name[name] = Materialised(None, False, reason)
                    continue
                if actual != expected:
                    reason = (
                        f"{name} {locked.version}: catalogue deployment for {host}"
                        f" is {actual}, but {LOCK_FILE} pins {expected}; refused"
                        " (run `fm toolroom.lock` or `toolroom lock` to update"
                        " the pin)"
                    )
                    if strict:
                        raise EnvError(reason, code="deployment_mismatch")
                    done_by_name[name] = Materialised(None, False, reason)
                    continue
                if host in ("linux-x64", "linux-arm64") and deployment.min_glibc:
                    from livery.toolroom._record import glibc_version, version_tuple

                    detected_glibc = (
                        glibc_version() if host_glibc is None else host_glibc
                    )
                    if detected_glibc:
                        req_t = version_tuple(deployment.min_glibc)
                        det_t = version_tuple(detected_glibc)
                        width = max(len(req_t), len(det_t))
                        det_pad = (*det_t, *(0,) * (width - len(det_t)))
                        req_pad = (*req_t, *(0,) * (width - len(req_t)))
                        if det_pad < req_pad:
                            reason = (
                                f"{name} {locked.version}: {host} deployment requires"
                                f" glibc >= {deployment.min_glibc}, but this host"
                                f" has glibc {detected_glibc}"
                            )
                            if strict and not locked.optional:
                                raise EnvError(reason, code="glibc_incompatible")
                            done_by_name[name] = Materialised(None, False, reason)
                            continue
            pending_meta[name] = (floor, site, deployment, note)
            graph_file = (
                home.materialize_graph(locked.graph)
                if locked.graph is not None
                else None
            )
            requests.append(
                SupplyRequest(
                    name,
                    listed.kind,
                    locked.version,
                    deployment,
                    package=listed.package,
                    min_version=floor,
                    runtime=listed.runtime,
                    runtime_exe=tool_exes.get(runtime_of(listed)),
                    installer_exe=tool_exes.get(installer_of(listed)),
                    graph=graph_file,
                    constraints=tool_constraints,
                    version_args=listed.version_args,
                    exclude_path_dirs=exclude_bins,
                    materialize_view=not (
                        bool(listed.extends) or name in overlays_for_base
                    ),
                )
            )

        from livery.toolroom._engine import SupplyResult

        supplied = {result.name: result for result in store.supply_many(requests)}
        for base_name, ext_names in overlays_for_base.items():
            base_res = supplied.get(base_name)
            if (
                base_res is None
                or base_res.ensured is None
                or base_res.ensured.tree is None
            ):
                continue
            if any(
                (en not in supplied or supplied[en].ensured is None)
                and strict
                and not lock.tools[en].optional
                for en in ext_names
            ):
                continue
            valid_overlays = [
                (en, res.ensured)
                for en in ext_names
                if (res := supplied.get(en)) is not None and res.ensured is not None
            ]
            if valid_overlays:
                merged_ensured = store.overlay_ensured(
                    base_res.ensured, [ov for _, ov in valid_overlays]
                )
                supplied[base_name] = SupplyResult(base_name, merged_ensured)
                for en, ov_ens in valid_overlays:
                    supplied[en] = SupplyResult(
                        en,
                        replace(ov_ens, tool_dir=merged_ensured.tool_dir),
                    )
            else:
                store._populate_view(
                    base_res.ensured.name,
                    base_res.ensured.version,
                    base_res.ensured.tree,
                    base_res.ensured.tool_dir,
                )
        done: list[Materialised] = []
        for name in wanted:
            already = done_by_name.get(name)
            if already is not None:
                done.append(already)
                continue
            locked = lock.tools[name]
            listed = catalogue.listed(name)
            floor, site, deployment, note = pending_meta[name]
            outcome = supplied[name]
            if outcome.ensured is None:
                reason = outcome.error
                if site and f"floor {floor}" in reason:
                    reason = f"{reason}; {site} requires {name}>={floor}"
                elif "does not satisfy" in reason and (
                    csites := constraint_sites.get(name)
                ):
                    reason = f"{reason}; required by {', '.join(dict.fromkeys(csites))}"
                if strict and not locked.optional:
                    raise EnvError(reason, code="supply_failed")
                done.append(Materialised(None, False, reason))
                continue
            ensured = outcome.ensured
            if locked.env:
                found_name = ensured.deployment.entry_points[0]
                found_exe = ensured.tool_dir / found_name
                receipt = ToolReceipt(
                    name,
                    ensured.version,
                    host,
                    listed.kind,
                    "none",
                    tool_dir=str(ensured.tool_dir),
                    entry_points=_normalize_entry_points((found_name,)),
                    source="env",
                    answered=ensured.answered,
                    stamp=_stamp(found_exe),
                )
                done.append(Materialised(receipt, False, note=note))
                continue
            mode = mode_of(
                modes,
                name,
                listed.kind,
                listed.mode,
                paths=deployment.paths if deployment is not None else (),
                where=modes_where,
            )
            entry_points = _normalize_entry_points(ensured.deployment.entry_points)
            recorded_digest = (
                str(deployment.digest())
                if deployment is not None
                else (str(locked.graph.digest) if locked.graph is not None else "")
            )
            sys_stamp: Stamp | None = None
            if listed.kind == "system" and ensured.deployment.entry_points:
                sys_stamp = _stamp(
                    ensured.tool_dir / ensured.deployment.entry_points[0]
                )
            receipt = ToolReceipt(
                name,
                locked.version,
                host,
                listed.kind,
                mode,
                digest=recorded_digest,
                tool_dir=str(ensured.tool_dir),
                paths=tuple(str(p) for p in ensured.paths) if mode == "path" else (),
                env=dict(sorted(ensured.env.items())),
                entry_points=entry_points,
                answered=ensured.answered,
                stamp=sys_stamp,
                tree=str(ensured.tree) if ensured.tree is not None else "",
            )
            if mode == "link":
                linked.append((receipt, ensured))
            done.append(Materialised(receipt, ensured.installed, note=note))

        made_links: tuple[Path, ...] = ()
        if linked or self.bin_dir.is_dir():
            made_links = store.link(
                [
                    ensured
                    for _, ensured in sorted(linked, key=lambda pair: pair[0].tool)
                ],
                self.bin_dir,
                previous=previous_links,
            )
            self._clean_legacy_files()
            if not made_links and self.bin_dir.is_dir():
                with contextlib.suppress(OSError):
                    self.bin_dir.rmdir()

        if not names:
            next_receipts = {
                made.receipt.tool: made.receipt
                for made in done
                if made.receipt is not None
            }
        else:
            next_receipts = dict(prior_receipts)
            for made in done:
                if made.receipt is not None:
                    next_receipts[made.receipt.tool] = made.receipt

        lock_sha = (
            hashlib.sha256(lock_path.read_bytes()).digest()
            if lock_path is not None and lock_path.is_file()
            else hashlib.sha256(lock.to_toml().encode("utf-8")).digest()
        )
        self.write_receipts(
            next_receipts,
            host=host,
            links=[path.name for path in made_links],
            lock_sha=lock_sha,
            lock_path=str(lock_path.resolve()) if lock_path is not None else "",
            config_path=str(config_path.resolve()) if config_path is not None else "",
        )
        home.write_root_lease(self.directory, host, next_receipts)
        return tuple(done)

    refresh = create

    def check(
        self,
        lock: Lock,
        *,
        host: str = "",
        required: Collection[str] = (),
        extra_bin: Path | None = None,
    ) -> dict[str, str]:
        """Verify receipts against *lock* and disk; empty value means healthy."""
        target_host = host or host_key()
        names = tuple(required) if required else lock.on_host(target_host)
        held = self.receipts()
        results: dict[str, str] = {}
        for name in names:
            if name not in lock.tools:
                results[name] = f"not locked in {LOCK_FILE}"
                continue
            locked = lock.tools[name]
            receipt = held.get(name)
            if receipt is None:
                results[name] = f"no receipt for {locked.version}"
                continue
            if locked.env and receipt.source != "env":
                results[name] = f"receipt is from {receipt.source}, lock requires env"
                continue
            if not locked.env and receipt.source == "env":
                results[name] = "receipt is from env, lock requires store"
                continue
            if receipt.version != locked.version:
                results[name] = f"receipt {receipt.version}, lock {locked.version}"
                continue
            if receipt.stamp is not None:
                current = _stamp(Path(receipt.stamp.path))
                if current is not None and (
                    current.size != receipt.stamp.size
                    or current.mtime_ns != receipt.stamp.mtime_ns
                ):
                    if receipt.source == "env":
                        results[name] = "env binary changed since receipt was written"
                    else:
                        results[name] = (
                            f"stamped binary {receipt.stamp.path} changed since"
                            " receipt was written"
                        )
                    continue
            if receipt.source not in ("host", "env"):
                expected = locked.hosts.get(receipt.host)
                if expected is not None and str(expected) != receipt.digest:
                    rec_disp = f"{receipt.digest[:19]}..." if receipt.digest else "none"
                    results[name] = (
                        f"DRIFT: the deployment of {locked.version} on"
                        f" {receipt.host} disagrees with {LOCK_FILE}"
                        f" (receipt {rec_disp}, lock {str(expected)[:19]}...)"
                    )
                    continue
                if (
                    locked.graph is not None
                    and str(locked.graph.digest) != receipt.digest
                ):
                    rec_disp = f"{receipt.digest[:19]}..." if receipt.digest else "none"
                    results[name] = (
                        f"DRIFT: the graph of {locked.version} on"
                        f" {receipt.host} disagrees with {LOCK_FILE}"
                        f" (receipt {rec_disp},"
                        f" lock {str(locked.graph.digest)[:19]}...)"
                    )
                    continue
            if receipt.tool_dir and not Path(receipt.tool_dir).is_dir():
                results[name] = (
                    f"MISSING (the store no longer holds {receipt.tool_dir})"
                )
                continue
            check_bins = (
                (self.bin_dir, extra_bin) if extra_bin is not None else (self.bin_dir,)
            )
            if gap := receipt_gap(name, receipt, check_bins):
                results[name] = gap
                continue
            results[name] = ""
        return results

    def remove(self, *, home: Home | None = None) -> bool:
        """Delete managed links, ``state.cbor``, and legacy files; keep cached views."""
        existed = False
        links: tuple[str, ...] = ()
        try:
            state = self.state()
        except EnvError:
            state = {}
        if state:
            links = tuple(str(x) for x in state.get("links", ()))
        if self.bin_dir.is_dir():
            for link_name in links:
                candidate = self.bin_dir / link_name
                if candidate.is_symlink() or candidate.is_file():
                    candidate.unlink()
                    existed = True
        if self._clean_legacy_files():
            existed = True
        if self.state_path.is_file() or self.state_path.is_symlink():
            self.state_path.unlink()
            existed = True
        if self.bin_dir.is_dir():
            try:
                self.bin_dir.rmdir()
                existed = True
            except OSError:
                pass
        if self.directory.is_dir():
            try:
                self.directory.rmdir()
                existed = True
            except OSError:
                pass
        if home is not None and home.remove_root_lease(self.directory):
            existed = True
        return existed
