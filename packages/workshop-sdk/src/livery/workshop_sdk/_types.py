"""CBOR/WIT-serializable value types exchanged across the workshop SDK boundary."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, TypeAlias, cast, final

from livery.workshop_sdk._errors import SdkError
from livery.workshop_sdk._path import normalize_relpath
from livery.workshop_sdk._records import is_value_record

EntryKind: TypeAlias = Literal["file", "dir", "symlink"]
"""Filesystem entry kind reported by [livery.workshop_sdk.DirEntry][]."""

UnitStatus: TypeAlias = Literal["ok", "failed", "skipped"]
"""Execution outcome discriminant of a [livery.workshop_sdk.UnitResult][]."""

LogLevel: TypeAlias = Literal["debug", "info", "warning", "error"]
"""Diagnostic severity accepted by [livery.workshop_sdk.log][]."""

_ENTRY_KINDS: frozenset[str] = frozenset({"file", "dir", "symlink"})
_UNIT_STATUSES: frozenset[str] = frozenset({"ok", "failed", "skipped"})
_LOG_LEVELS: frozenset[str] = frozenset({"debug", "info", "warning", "error"})


def _empty_any_dict() -> dict[str, Any]:
    return {}


def _empty_str_dict() -> dict[str, str]:
    return {}


def _empty_bytes_dict() -> dict[str, bytes]:
    return {}


def _require_mapping(data: object, *, context: str) -> Mapping[str, Any]:
    if not isinstance(data, Mapping):
        raise SdkError(
            f"{context} must be a mapping, got {type(data).__name__}",
            code="invalid_payload",
        )
    for key in data:
        if not isinstance(key, str):
            raise SdkError(
                f"{context} keys must be strings, got {type(key).__name__}",
                code="invalid_payload",
            )
    return cast("Mapping[str, Any]", data)


def _require_field(data: Mapping[str, Any], key: str, *, context: str) -> Any:
    if key not in data:
        raise SdkError(
            f"{context} is missing required field {key!r}",
            code="invalid_payload",
        )
    return data[key]


def _require_str(value: object, *, context: str, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise SdkError(
            f"{context} must be a string, got {type(value).__name__}",
            code="invalid_payload",
        )
    if not allow_empty and not value:
        raise SdkError(f"{context} must be non-empty", code="invalid_payload")
    return value


def _require_bool(value: object, *, context: str) -> bool:
    if not isinstance(value, bool):
        raise SdkError(
            f"{context} must be a bool, got {type(value).__name__}",
            code="invalid_payload",
        )
    return value


def _require_int(value: object, *, context: str, non_negative: bool = False) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise SdkError(
            f"{context} must be an int, got {type(value).__name__}",
            code="invalid_payload",
        )
    if non_negative and value < 0:
        raise SdkError(f"{context} must be >= 0, got {value}", code="invalid_payload")
    return value


def _require_bytes(value: object, *, context: str) -> bytes:
    if not isinstance(value, bytes):
        raise SdkError(
            f"{context} must be bytes, got {type(value).__name__}",
            code="invalid_payload",
        )
    return value


def _require_str_tuple(
    value: object, *, context: str, allow_empty_items: bool = False
) -> tuple[str, ...]:
    if not isinstance(value, (tuple, list)):
        raise SdkError(
            f"{context} must be a tuple or list of strings, got {type(value).__name__}",
            code="invalid_payload",
        )
    return tuple(
        _require_str(
            item,
            context=f"{context}[{idx}]",
            allow_empty=allow_empty_items,
        )
        for idx, item in enumerate(value)
    )


#: The types a copy shares as they are. Exact types only: a subclass takes the
#: path that checks each value.
_ATOMS = frozenset({type(None), bool, int, str, bytes})


_STRINGS = frozenset({str})


class _NeedsCheck(Exception):
    """A value the quick copy does not judge; the checked copy decides."""


def _clone_cbor_value(value: Any, *, context: str) -> Any:
    """Copy *value*, refusing what CBOR cannot hold and naming where it is.

    A host answer can hold tens of millions of values, so the copy first runs
    without the name of each place. Only a value that copy does not judge
    brings the checked copy, which builds the names and refuses.
    """
    try:
        return _clone_plain(value)
    except _NeedsCheck:
        return _clone_checked(value, context=context)


def _clone_plain(value: Any) -> Any:
    """Copy *value*, or raise `_NeedsCheck` at the first value to look at closer."""
    kind = type(value)
    if kind in _ATOMS:
        return value
    if kind is dict:
        if not _STRINGS.issuperset(map(type, value)):
            raise _NeedsCheck
        if _ATOMS.issuperset(map(type, value.values())):
            return value.copy()
        return {
            key: held if type(held) in _ATOMS else _clone_plain(held)
            for key, held in value.items()
        }
    if kind is list or kind is tuple:
        if _ATOMS.issuperset(map(type, value)):
            return list(value)
        return [held if type(held) in _ATOMS else _clone_plain(held) for held in value]
    if (kind is float and math.isfinite(value)) or is_value_record(value):
        return value
    raise _NeedsCheck


def _clone_checked(value: Any, *, context: str) -> Any:
    if value is None or isinstance(value, (bool, int, str, bytes)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SdkError(
                f"{context} float must be finite, got {value!r}",
                code="invalid_payload",
            )
        return value
    if isinstance(value, (list, tuple)):
        return [
            _clone_checked(item, context=f"{context}[{idx}]")
            for idx, item in enumerate(value)
        ]
    if isinstance(value, Mapping):
        mapping = _require_mapping(value, context=context)
        return {
            key: _clone_checked(held, context=f"{context}.{key}")
            for key, held in mapping.items()
        }
    if is_value_record(value):
        return value
    raise SdkError(
        f"{context} contains non-CBOR value of type {type(value).__name__}",
        code="invalid_payload",
    )


def _clone_cbor_mapping(value: object, *, context: str) -> dict[str, Any]:
    mapping = _require_mapping(value, context=context)
    try:
        return {
            key: held if type(held) in _ATOMS else _clone_plain(held)
            for key, held in mapping.items()
        }
    except _NeedsCheck:
        return {
            key: _clone_checked(held, context=f"{context}.{key}")
            for key, held in mapping.items()
        }


def _clone_str_mapping(value: object, *, context: str) -> dict[str, str]:
    mapping = _require_mapping(value, context=context)
    return {
        key: _require_str(val, context=f"{context}.{key}", allow_empty=True)
        for key, val in mapping.items()
    }


def _clone_bytes_mapping(
    value: object, *, context: str, normalize_keys: bool = False
) -> dict[str, bytes]:
    mapping = _require_mapping(value, context=context)
    out: dict[str, bytes] = {}
    for raw_key, val in mapping.items():
        if not raw_key:
            raise SdkError(
                f"{context} keys must be non-empty",
                code="invalid_payload",
            )
        key = normalize_relpath(raw_key) if normalize_keys else raw_key
        if normalize_keys and key == ".":
            raise SdkError(
                f"{context} file path cannot be workspace root '.'",
                code="invalid_path",
            )
        out[key] = _require_bytes(val, context=f"{context}.{raw_key}")
    return out


def validate_log_level(level: object) -> LogLevel:
    """Validate *level* against [livery.workshop_sdk.LogLevel][]."""
    if not isinstance(level, str) or level not in _LOG_LEVELS:
        raise SdkError(
            f"invalid log level: {level!r}",
            code="invalid_payload",
        )
    return cast("LogLevel", level)


@final
@dataclass(frozen=True, slots=True)
class PackageInfo:
    """Serializable descriptor for a discovered workspace member package.

    Attributes:
        path: Workspace-relative directory path (for example ``"packages/ci"``).
        name: Canonical package or distribution name.
        version: Package version string from its native manifest.
        extensions: Active extension names governing this package.
        root_files: Sorted direct file names present in the package directory.
        metadata: Extension-supplied CBOR-serializable package metadata.
    """

    path: str
    name: str
    version: str
    extensions: tuple[str, ...] = ()
    root_files: tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=_empty_any_dict)

    def __post_init__(self) -> None:
        """Normalize ``path`` and defensively copy collection fields."""
        norm_path = normalize_relpath(self.path)
        _require_str(self.name, context="PackageInfo.name")
        _require_str(self.version, context="PackageInfo.version", allow_empty=True)
        exts = _require_str_tuple(self.extensions, context="PackageInfo.extensions")
        roots = _require_str_tuple(self.root_files, context="PackageInfo.root_files")
        meta = _clone_cbor_mapping(self.metadata, context="PackageInfo.metadata")
        object.__setattr__(self, "path", norm_path)
        object.__setattr__(self, "extensions", exts)
        object.__setattr__(self, "root_files", roots)
        object.__setattr__(self, "metadata", meta)

    def to_data(self) -> dict[str, Any]:
        """Serialize to a pure CBOR/WIT-compatible dictionary."""
        return {
            "path": self.path,
            "name": self.name,
            "version": self.version,
            "extensions": list(self.extensions),
            "root_files": list(self.root_files),
            "metadata": _clone_cbor_mapping(
                self.metadata, context="PackageInfo.metadata"
            ),
        }

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> PackageInfo:
        """Construct a ``PackageInfo`` from a CBOR/WIT-decoded mapping."""
        mapping = _require_mapping(data, context="PackageInfo")
        return cls(
            path=_require_field(mapping, "path", context="PackageInfo"),
            name=_require_field(mapping, "name", context="PackageInfo"),
            version=_require_field(mapping, "version", context="PackageInfo"),
            extensions=mapping.get("extensions", ()),
            root_files=mapping.get("root_files", ()),
            metadata=mapping.get("metadata", {}),
        )


@final
@dataclass(frozen=True, slots=True)
class DirEntry:
    """Single entry returned by [livery.workshop_sdk.list_dir][].

    Attributes:
        name: Single-segment entry basename without path separators.
        kind: Entry classification (``"file"``, ``"dir"``, or ``"symlink"``).
        size: Byte size of the file or symlink target, ``0`` for directories.
        executable: Whether the executable permission bit is set on a file.
    """

    name: str
    kind: EntryKind
    size: int = 0
    executable: bool = False

    def __post_init__(self) -> None:
        """Validate entry basename, kind discriminant, size, and executable flag."""
        _require_str(self.name, context="DirEntry.name")
        if (
            self.name in {".", ".."}
            or "/" in self.name
            or "\\" in self.name
            or "\x00" in self.name
        ):
            raise SdkError(
                f"DirEntry.name must be a single basename, got {self.name!r}",
                code="invalid_payload",
            )
        if not isinstance(self.kind, str) or self.kind not in _ENTRY_KINDS:
            raise SdkError(
                f"invalid DirEntry.kind: {self.kind!r}",
                code="invalid_payload",
            )
        _require_int(self.size, context="DirEntry.size", non_negative=True)
        _require_bool(self.executable, context="DirEntry.executable")

    def to_data(self) -> dict[str, Any]:
        """Serialize to a pure CBOR/WIT-compatible dictionary."""
        return {
            "name": self.name,
            "kind": self.kind,
            "size": self.size,
            "executable": self.executable,
        }

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> DirEntry:
        """Construct a ``DirEntry`` from a CBOR/WIT-decoded mapping."""
        mapping = _require_mapping(data, context="DirEntry")
        return cls(
            name=_require_field(mapping, "name", context="DirEntry"),
            kind=_require_field(mapping, "kind", context="DirEntry"),
            size=mapping.get("size", 0),
            executable=mapping.get("executable", False),
        )


@final
@dataclass(frozen=True, slots=True)
class StepInput:
    """Pre-narrowed execution payload delivered by the host to a step guest.

    Attributes:
        target: Workspace-relative package path or ``"."`` for workspace steps.
        units: Assigned unit identifiers for ``scope = "unit"`` steps.
        files: Workspace-relative input file paths selected for this step.
        config: Pre-resolved judged configuration scoped to declared keys.
        fix_mode: Whether the step runs in mutating ``--fix`` mode.
        variant: Active matrix dimension bindings (for example ``{"os": "linux"}``).
    """

    target: str
    units: tuple[str, ...] = ()
    files: tuple[str, ...] = ()
    config: Mapping[str, Any] = field(default_factory=_empty_any_dict)
    fix_mode: bool = False
    variant: Mapping[str, str] = field(default_factory=_empty_str_dict)

    def __post_init__(self) -> None:
        """Validate target, normalize file paths, and clone mappings."""
        norm_target = normalize_relpath(self.target)
        units = _require_str_tuple(self.units, context="StepInput.units")
        raw_files = _require_str_tuple(self.files, context="StepInput.files")
        norm_files = tuple(normalize_relpath(path) for path in raw_files)
        cfg = _clone_cbor_mapping(self.config, context="StepInput.config")
        _require_bool(self.fix_mode, context="StepInput.fix_mode")
        var = _clone_str_mapping(self.variant, context="StepInput.variant")
        object.__setattr__(self, "target", norm_target)
        object.__setattr__(self, "units", units)
        object.__setattr__(self, "files", norm_files)
        object.__setattr__(self, "config", cfg)
        object.__setattr__(self, "variant", var)

    def to_data(self) -> dict[str, Any]:
        """Serialize to a pure CBOR/WIT-compatible dictionary."""
        return {
            "target": self.target,
            "units": list(self.units),
            "files": list(self.files),
            "config": _clone_cbor_mapping(self.config, context="StepInput.config"),
            "fix_mode": self.fix_mode,
            "variant": dict(self.variant),
        }

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> StepInput:
        """Construct a ``StepInput`` from a CBOR/WIT-decoded mapping."""
        mapping = _require_mapping(data, context="StepInput")
        return cls(
            target=_require_field(mapping, "target", context="StepInput"),
            units=mapping.get("units", ()),
            files=mapping.get("files", ()),
            config=mapping.get("config", {}),
            fix_mode=mapping.get("fix_mode", False),
            variant=mapping.get("variant", {}),
        )


@final
@dataclass(frozen=True, slots=True)
class UnitResult:
    """Per-unit verdict, timing, read-set hints, and binary parts returned by a step.

    Attributes:
        unit: Unit identifier matching the scheduled unit.
        status: Execution verdict (``"ok"``, ``"failed"``, or ``"skipped"``).
        duration_ms: Measured execution time in integer milliseconds.
        message: Diagnostic summary on failure or skip, empty when clean.
        reads: Guest-reported fine-grained read hints merged into ``Footprint``.
        parts: Namespaced binary blobs (for example ``{"coverage": cbor_bytes}``).
    """

    unit: str
    status: UnitStatus
    duration_ms: int = 0
    message: str = ""
    reads: Mapping[str, Any] = field(default_factory=_empty_any_dict)
    parts: Mapping[str, bytes] = field(default_factory=_empty_bytes_dict)

    def __post_init__(self) -> None:
        """Validate unit verdict, duration, and binary parts map."""
        _require_str(self.unit, context="UnitResult.unit")
        if not isinstance(self.status, str) or self.status not in _UNIT_STATUSES:
            raise SdkError(
                f"invalid UnitResult.status: {self.status!r}",
                code="invalid_payload",
            )
        _require_int(
            self.duration_ms, context="UnitResult.duration_ms", non_negative=True
        )
        _require_str(self.message, context="UnitResult.message", allow_empty=True)
        reads = _clone_cbor_mapping(self.reads, context="UnitResult.reads")
        parts = _clone_bytes_mapping(self.parts, context="UnitResult.parts")
        object.__setattr__(self, "reads", reads)
        object.__setattr__(self, "parts", parts)

    def to_data(self) -> dict[str, Any]:
        """Serialize to a pure CBOR/WIT-compatible dictionary."""
        return {
            "unit": self.unit,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "message": self.message,
            "reads": _clone_cbor_mapping(self.reads, context="UnitResult.reads"),
            "parts": dict(self.parts),
        }

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> UnitResult:
        """Construct a ``UnitResult`` from a CBOR/WIT-decoded mapping."""
        mapping = _require_mapping(data, context="UnitResult")
        return cls(
            unit=_require_field(mapping, "unit", context="UnitResult"),
            status=_require_field(mapping, "status", context="UnitResult"),
            duration_ms=mapping.get("duration_ms", 0),
            message=mapping.get("message", ""),
            reads=mapping.get("reads", {}),
            parts=mapping.get("parts", {}),
        )


@final
@dataclass(frozen=True, slots=True)
class ExecRequest:
    """Hermetic tool invocation specification passed to [livery.workshop_sdk.exec][].

    Attributes:
        argv: Non-empty command vector whose first entry names a declared tool.
        cwd: Workspace-relative working directory (defaults to ``"."``).
        env: Extra environment variable overrides layered over the hermetic env.
        stdin: Raw standard-input bytes piped to the child process.
        timeout: Optional positive wall-clock timeout in seconds.
    """

    argv: tuple[str, ...]
    cwd: str = "."
    env: Mapping[str, str] = field(default_factory=_empty_str_dict)
    stdin: bytes = b""
    timeout: float | None = None

    def __post_init__(self) -> None:
        """Validate ``argv``, normalize ``cwd``, and validate ``env``/``timeout``."""
        argv = _require_str_tuple(
            self.argv, context="ExecRequest.argv", allow_empty_items=True
        )
        if not argv or not argv[0]:
            raise SdkError(
                "ExecRequest.argv must start with a non-empty tool name",
                code="invalid_payload",
            )
        norm_cwd = normalize_relpath(self.cwd)
        env = _clone_str_mapping(self.env, context="ExecRequest.env")
        _require_bytes(self.stdin, context="ExecRequest.stdin")
        norm_timeout: float | None
        if self.timeout is None:
            norm_timeout = None
        elif isinstance(self.timeout, (int, float)) and not isinstance(
            self.timeout, bool
        ):
            val = float(self.timeout)
            if not math.isfinite(val) or val <= 0.0:
                raise SdkError(
                    f"ExecRequest.timeout must be finite and > 0, got {self.timeout!r}",
                    code="invalid_payload",
                )
            norm_timeout = val
        else:
            raise SdkError(
                "ExecRequest.timeout must be float or None,"
                f" got {type(self.timeout).__name__}",
                code="invalid_payload",
            )
        object.__setattr__(self, "argv", argv)
        object.__setattr__(self, "cwd", norm_cwd)
        object.__setattr__(self, "env", env)
        object.__setattr__(self, "timeout", norm_timeout)

    def to_data(self) -> dict[str, Any]:
        """Serialize to a pure CBOR/WIT-compatible dictionary."""
        return {
            "argv": list(self.argv),
            "cwd": self.cwd,
            "env": dict(self.env),
            "stdin": self.stdin,
            "timeout": self.timeout,
        }

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> ExecRequest:
        """Construct an ``ExecRequest`` from a CBOR/WIT-decoded mapping."""
        mapping = _require_mapping(data, context="ExecRequest")
        return cls(
            argv=_require_field(mapping, "argv", context="ExecRequest"),
            cwd=mapping.get("cwd", "."),
            env=mapping.get("env", {}),
            stdin=mapping.get("stdin", b""),
            timeout=mapping.get("timeout"),
        )


@final
@dataclass(frozen=True, slots=True)
class ExecResult:
    """Completed process result returned by [livery.workshop_sdk.exec][].

    Attributes:
        exit_code: Process exit status (``0`` indicates success).
        stdout: Captured raw standard-output bytes.
        stderr: Captured raw standard-error bytes.
        duration_ms: Process wall-clock duration in integer milliseconds.
    """

    exit_code: int
    stdout: bytes = b""
    stderr: bytes = b""
    duration_ms: int = 0

    def __post_init__(self) -> None:
        """Validate exit code, output byte buffers, and duration."""
        _require_int(self.exit_code, context="ExecResult.exit_code")
        _require_bytes(self.stdout, context="ExecResult.stdout")
        _require_bytes(self.stderr, context="ExecResult.stderr")
        _require_int(
            self.duration_ms, context="ExecResult.duration_ms", non_negative=True
        )

    @property
    def ok(self) -> bool:
        """Whether ``exit_code`` is ``0``."""
        return self.exit_code == 0

    @property
    def stdout_text(self) -> str:
        """``stdout`` decoded as UTF-8 with ``errors="replace"``."""
        return self.stdout.decode("utf-8", errors="replace")

    @property
    def stderr_text(self) -> str:
        """``stderr`` decoded as UTF-8 with ``errors="replace"``."""
        return self.stderr.decode("utf-8", errors="replace")

    def to_data(self) -> dict[str, Any]:
        """Serialize to a pure CBOR/WIT-compatible dictionary."""
        return {
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "duration_ms": self.duration_ms,
        }

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> ExecResult:
        """Construct an ``ExecResult`` from a CBOR/WIT-decoded mapping."""
        mapping = _require_mapping(data, context="ExecResult")
        return cls(
            exit_code=_require_field(mapping, "exit_code", context="ExecResult"),
            stdout=mapping.get("stdout", b""),
            stderr=mapping.get("stderr", b""),
            duration_ms=mapping.get("duration_ms", 0),
        )


@final
@dataclass(frozen=True, slots=True)
class ActionRequest:
    """Data-only ecosystem action invocation delivered to ``ecosystem_action``.

    Attributes:
        action: Named ecosystem action verb (for example ``"lock.sync"``).
        package: Target workspace-relative package path or ``"."``.
        payload: Action-specific CBOR-serializable parameters.
    """

    action: str
    package: str = "."
    payload: Mapping[str, Any] = field(default_factory=_empty_any_dict)

    def __post_init__(self) -> None:
        """Validate ``action``, normalize ``package``, and clone ``payload``."""
        _require_str(self.action, context="ActionRequest.action")
        norm_pkg = normalize_relpath(self.package)
        payload = _clone_cbor_mapping(self.payload, context="ActionRequest.payload")
        object.__setattr__(self, "package", norm_pkg)
        object.__setattr__(self, "payload", payload)

    def to_data(self) -> dict[str, Any]:
        """Serialize to a pure CBOR/WIT-compatible dictionary."""
        return {
            "action": self.action,
            "package": self.package,
            "payload": _clone_cbor_mapping(
                self.payload, context="ActionRequest.payload"
            ),
        }

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> ActionRequest:
        """Construct an ``ActionRequest`` from a CBOR/WIT-decoded mapping."""
        mapping = _require_mapping(data, context="ActionRequest")
        return cls(
            action=_require_field(mapping, "action", context="ActionRequest"),
            package=mapping.get("package", "."),
            payload=mapping.get("payload", {}),
        )


@final
@dataclass(frozen=True, slots=True)
class ActionResult:
    """Outcome and staged file edits returned from ``ecosystem_action``.

    Attributes:
        ok: Whether the requested action succeeded.
        message: Human-readable status or diagnostic summary.
        files_written: Workspace-relative file paths mapped to new file bytes.
        data: Structured CBOR-serializable return payload.
    """

    ok: bool = True
    message: str = ""
    files_written: Mapping[str, bytes] = field(default_factory=_empty_bytes_dict)
    data: Mapping[str, Any] = field(default_factory=_empty_any_dict)

    def __post_init__(self) -> None:
        """Validate flags, normalize output file paths, and clone ``data``."""
        _require_bool(self.ok, context="ActionResult.ok")
        _require_str(self.message, context="ActionResult.message", allow_empty=True)
        files = _clone_bytes_mapping(
            self.files_written,
            context="ActionResult.files_written",
            normalize_keys=True,
        )
        data = _clone_cbor_mapping(self.data, context="ActionResult.data")
        object.__setattr__(self, "files_written", files)
        object.__setattr__(self, "data", data)

    def to_data(self) -> dict[str, Any]:
        """Serialize to a pure CBOR/WIT-compatible dictionary."""
        return {
            "ok": self.ok,
            "message": self.message,
            "files_written": dict(self.files_written),
            "data": _clone_cbor_mapping(self.data, context="ActionResult.data"),
        }

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> ActionResult:
        """Construct an ``ActionResult`` from a CBOR/WIT-decoded mapping."""
        mapping = _require_mapping(data, context="ActionResult")
        return cls(
            ok=mapping.get("ok", True),
            message=mapping.get("message", ""),
            files_written=mapping.get("files_written", {}),
            data=mapping.get("data", {}),
        )


@final
@dataclass(frozen=True, slots=True)
class DeployTarget:
    """Deployment destination specification passed to deployment extensions.

    Attributes:
        name: Logical destination name from ``[[destinations.*]]``.
        provider: Provider identifier (for example ``"cloudflare-r2"``).
        path: Workspace-relative artifact directory path to publish.
        options: Provider-specific judged configuration mapping.
    """

    name: str
    provider: str
    path: str
    options: Mapping[str, Any] = field(default_factory=_empty_any_dict)

    def __post_init__(self) -> None:
        """Validate ``name``/``provider``, normalize ``path``, and clone ``options``."""
        _require_str(self.name, context="DeployTarget.name")
        _require_str(self.provider, context="DeployTarget.provider")
        norm_path = normalize_relpath(self.path)
        opts = _clone_cbor_mapping(self.options, context="DeployTarget.options")
        object.__setattr__(self, "path", norm_path)
        object.__setattr__(self, "options", opts)

    def to_data(self) -> dict[str, Any]:
        """Serialize to a pure CBOR/WIT-compatible dictionary."""
        return {
            "name": self.name,
            "provider": self.provider,
            "path": self.path,
            "options": _clone_cbor_mapping(
                self.options, context="DeployTarget.options"
            ),
        }

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> DeployTarget:
        """Construct a ``DeployTarget`` from a CBOR/WIT-decoded mapping."""
        mapping = _require_mapping(data, context="DeployTarget")
        return cls(
            name=_require_field(mapping, "name", context="DeployTarget"),
            provider=_require_field(mapping, "provider", context="DeployTarget"),
            path=_require_field(mapping, "path", context="DeployTarget"),
            options=mapping.get("options", {}),
        )


@final
@dataclass(frozen=True, slots=True)
class DeployOutcome:
    """Deployment summary returned by a deployment extension.

    Attributes:
        target: Destination name matching [livery.workshop_sdk.DeployTarget][].
        url: Published URL when available, empty otherwise.
        uploaded: Number of objects or assets uploaded.
        skipped: Number of unchanged objects skipped.
        message: Optional human-readable summary.
    """

    target: str
    url: str = ""
    uploaded: int = 0
    skipped: int = 0
    message: str = ""

    def __post_init__(self) -> None:
        """Validate destination name, URL/message strings, and counters."""
        _require_str(self.target, context="DeployOutcome.target")
        _require_str(self.url, context="DeployOutcome.url", allow_empty=True)
        _require_int(self.uploaded, context="DeployOutcome.uploaded", non_negative=True)
        _require_int(self.skipped, context="DeployOutcome.skipped", non_negative=True)
        _require_str(self.message, context="DeployOutcome.message", allow_empty=True)

    def to_data(self) -> dict[str, Any]:
        """Serialize to a pure CBOR/WIT-compatible dictionary."""
        return {
            "target": self.target,
            "url": self.url,
            "uploaded": self.uploaded,
            "skipped": self.skipped,
            "message": self.message,
        }

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> DeployOutcome:
        """Construct a ``DeployOutcome`` from a CBOR/WIT-decoded mapping."""
        mapping = _require_mapping(data, context="DeployOutcome")
        return cls(
            target=_require_field(mapping, "target", context="DeployOutcome"),
            url=mapping.get("url", ""),
            uploaded=mapping.get("uploaded", 0),
            skipped=mapping.get("skipped", 0),
            message=mapping.get("message", ""),
        )
