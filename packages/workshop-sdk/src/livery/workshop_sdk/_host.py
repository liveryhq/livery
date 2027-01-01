"""Host capability protocol and ``contextvars``-scoped guest functions."""

from __future__ import annotations

from collections.abc import Collection, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from importlib.metadata import entry_points
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, final

from livery.workshop_sdk._errors import SdkError
from livery.workshop_sdk._path import normalize_relpath, validate_series_name
from livery.workshop_sdk._types import (
    DirEntry,
    ExecRequest,
    ExecResult,
    LogLevel,
    _clone_cbor_mapping,
    _clone_cbor_value,
    validate_log_level,
)

if TYPE_CHECKING:
    from livery.workshop_sdk._packages import Package
    from livery.workshop_sdk._queries import Query

_H = TypeVar("_H", bound="HostBindings")
_T = TypeVar("_T")

HOST_ENTRY_POINTS = "livery.workshop_sdk.hosts"
"""The entry point group a distribution names its host under.

The entry is a function that takes a workspace's root and returns a
context manager that binds the host; `open_host` calls it.
"""


class HostBindings(Protocol):
    """Host capability provider bound by the workshop runtime or a test harness."""

    def read_file(self, relpath: str) -> bytes | None:
        """Return raw bytes for normalized *relpath*, or ``None`` when absent."""
        ...

    def list_dir(self, relpath: str) -> tuple[DirEntry, ...]:
        """Return sorted directory entries at normalized *relpath*."""
        ...

    def answer(
        self, query: str, target: str, *, payload: Mapping[str, Any] | None = None
    ) -> Any:
        """Answer declarative or host-mediated *query* for normalized *target*."""
        ...

    def ask(self, subject: Package | Path, query: Query[_T]) -> _T:
        """The installed extensions' answer to *query* about *subject*."""
        ...

    def exec_tool(self, request: ExecRequest) -> ExecResult:
        """Execute a hermetic tool process described by *request*."""
        ...

    def log(self, level: LogLevel, message: str) -> None:
        """Emit a structured diagnostic *message* at *level*."""
        ...

    def read_series(self, series: str) -> tuple[Mapping[str, Any], ...]:
        """Return data rows stored in telemetry/state *series*."""
        ...

    def write_series(
        self,
        series: str,
        rows: Mapping[str, Mapping[str, Any]],
        *,
        message: str,
    ) -> None:
        """Persist keyed data *rows* to telemetry/state *series* with *message*."""
        ...


@final
@dataclass(frozen=True, slots=True)
class _BoundHostContext:
    host: HostBindings
    store_read: frozenset[str]
    store_write: frozenset[str]


_ACTIVE_CONTEXT: ContextVar[_BoundHostContext | None] = ContextVar(
    "livery_workshop_sdk_host_context",
    default=None,
)


def is_host_bound() -> bool:
    """Return whether a workshop host is currently bound in ``contextvars``."""
    return _ACTIVE_CONTEXT.get() is not None


def bound_host() -> HostBindings | None:
    """The workshop host bound in the current context, or ``None``."""
    ctx = _ACTIVE_CONTEXT.get()
    return None if ctx is None else ctx.host


def _require_context() -> _BoundHostContext:
    ctx = _ACTIVE_CONTEXT.get()
    if ctx is None:
        raise SdkError(
            "no workshop host is bound in the current context;"
            " wrap guest calls in bind_host()",
            code="unbound_host",
        )
    return ctx


@contextmanager
def bind_host(
    host: _H,
    *,
    store_read: Collection[str] = (),
    store_write: Collection[str] = (),
) -> Generator[_H]:
    """Bind *host* and declared series capabilities in ``contextvars``.

    Bindings nest cleanly and always restore the previous host token on exit.

    Args:
        host: Host capability implementation satisfying
            [livery.workshop_sdk.HostBindings][].
        store_read: Telemetry/state series names declared in
            ``[capabilities] store-read``.
        store_write: Telemetry/state series names declared in
            ``[capabilities] store-write``.

    Yields:
        The bound *host* instance.

    Raises:
        SdkError: With ``code="invalid_payload"`` when any declared series name
            is malformed.
    """
    allowed_read = frozenset(validate_series_name(name) for name in store_read)
    allowed_write = frozenset(validate_series_name(name) for name in store_write)
    token = _ACTIVE_CONTEXT.set(
        _BoundHostContext(
            host=host,
            store_read=allowed_read,
            store_write=allowed_write,
        )
    )
    try:
        yield host
    finally:
        _ACTIVE_CONTEXT.reset(token)


@contextmanager
def open_host(root: Path) -> Generator[None]:
    """Keep the bound host, or bind the installed one for the workspace at *root*.

    The workshop binds a host before it calls an extension, so only code
    that something else starts needs this: a plugin another program loads
    in a process of its own, or a thread that did not copy the context.

    Args:
        root: The workspace the host answers about.

    Raises:
        SdkError: With ``code="unbound_host"`` when no host is bound and no
            installed distribution provides one.
    """
    if is_host_bound():
        yield
        return
    for entry in entry_points(group=HOST_ENTRY_POINTS):
        with entry.load()(root):
            yield
        return
    raise SdkError(
        "no workshop host is bound and none is installed;"
        " install livery-workshop beside this extension",
        code="unbound_host",
    )


def read_file(relpath: str) -> bytes | None:
    """Read raw bytes of workspace-relative *relpath* from the bound host VFS.

    Args:
        relpath: Workspace-relative file path using ``/`` separators.

    Returns:
        File contents as ``bytes``, or ``None`` when *relpath* does not exist.

    Raises:
        SdkError: With ``code="unbound_host"`` when no host is bound, or
            ``code="invalid_path"`` when *relpath* is invalid or refers to
            ``"."``.
    """
    ctx = _require_context()
    norm = normalize_relpath(relpath)
    if norm == ".":
        raise SdkError(
            "read_file requires a file path, not workspace root '.'",
            code="invalid_path",
        )
    return ctx.host.read_file(norm)


def read_text(relpath: str) -> str | None:
    """Read UTF-8 text of workspace-relative *relpath* from the bound host VFS.

    Args:
        relpath: Workspace-relative file path using ``/`` separators.

    Returns:
        Decoded UTF-8 file text, or ``None`` when *relpath* does not exist.

    Raises:
        SdkError: With ``code="unbound_host"`` when no host is bound,
            ``code="invalid_path"`` when *relpath* is invalid, or
            ``code="invalid_payload"`` when the file contains invalid UTF-8.
    """
    raw = read_file(relpath)
    if raw is None:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SdkError(
            f"file {relpath!r} is not valid UTF-8: {exc}",
            code="invalid_payload",
        ) from exc


def list_dir(relpath: str = ".") -> tuple[DirEntry, ...]:
    """List directory entries at workspace-relative *relpath*.

    Args:
        relpath: Workspace-relative directory path (defaults to ``"."``).

    Returns:
        Tuple of [livery.workshop_sdk.DirEntry][] records.

    Raises:
        SdkError: With ``code="unbound_host"`` when no host is bound, or
            ``code="invalid_path"`` when *relpath* escapes the workspace.
    """
    ctx = _require_context()
    norm = normalize_relpath(relpath)
    return tuple(ctx.host.list_dir(norm))


def answer(
    query: str, target: str = ".", *, payload: Mapping[str, Any] | None = None
) -> Any:
    """Request the CBOR-serializable answer for *query* on *target*.

    Args:
        query: Non-empty query identifier (for example ``"python.module-roots"``).
        target: Workspace-relative package path or ``"."`` for workspace queries.
        payload: CBOR-serializable arguments of a host operation. It is data,
            never read as a path, and no refusal repeats its values.

    Returns:
        Cloned CBOR-serializable query answer returned by the host.

    Raises:
        SdkError: With ``code="unbound_host"`` when no host is bound,
            ``code="invalid_path"`` when *target* is invalid, or
            ``code="invalid_payload"`` when *query* is empty, or when *payload*
            or the host answer is not CBOR-serializable.
    """
    ctx = _require_context()
    if not isinstance(query, str) or not query:
        raise SdkError(
            f"query name must be a non-empty string: {query!r}",
            code="invalid_payload",
        )
    norm_target = normalize_relpath(target)
    data = (
        None
        if payload is None
        else _clone_cbor_mapping(payload, context=f"answer({query!r}) payload")
    )
    raw = ctx.host.answer(query, norm_target, payload=data)
    return _clone_cbor_value(raw, context=f"answer({query!r})")


def ask(subject: Package | Path, query: Query[_T]) -> _T:
    """Ask the installed extensions *query* about *subject*.

    The answer comes as the extensions gave it, combined by the rule the
    query declares. It may hold functions and objects, which `answer`
    does not pass on.

    Args:
        subject: The package the question is about, or the workspace's
            root for a question about the workspace.
        query: The question, typed by its answer.

    Raises:
        SdkError: With ``code="unbound_host"`` when no host is bound.
    """
    return _require_context().host.ask(subject, query)


def exec_tool(request: ExecRequest) -> ExecResult:
    """Execute a declared tool in the step's hermetic environment.

    Args:
        request: Validated [livery.workshop_sdk.ExecRequest][] value record.

    Returns:
        [livery.workshop_sdk.ExecResult][] capturing exit code, outputs, and
        duration.

    Raises:
        SdkError: With ``code="unbound_host"`` when no host is bound,
            ``code="invalid_payload"`` when *request* is not an ``ExecRequest``,
            or ``"tool_denied"`` / ``"exec_failed"`` / ``"exec_timeout"`` from
            the host.
    """
    ctx = _require_context()
    if not isinstance(request, ExecRequest):
        raise SdkError(
            f"exec_tool requires an ExecRequest, got {type(request).__name__}",
            code="invalid_payload",
        )
    return ctx.host.exec_tool(request)


def exec(request: ExecRequest) -> ExecResult:
    """Execute a declared tool via [livery.workshop_sdk.exec_tool][].

    Args:
        request: Validated [livery.workshop_sdk.ExecRequest][] value record.

    Returns:
        [livery.workshop_sdk.ExecResult][] from the bound host.
    """
    return exec_tool(request)


def log(level: LogLevel, message: str) -> None:
    """Emit a structured diagnostic *message* at *level* to the bound host.

    Args:
        level: Severity level (``"debug"``, ``"info"``, ``"warning"``, or
            ``"error"``).
        message: Diagnostic text message.

    Raises:
        SdkError: With ``code="unbound_host"`` when no host is bound, or
            ``code="invalid_payload"`` when *level* or *message* is invalid.
    """
    ctx = _require_context()
    checked_level = validate_log_level(level)
    if not isinstance(message, str):
        raise SdkError(
            f"log message must be a string, got {type(message).__name__}",
            code="invalid_payload",
        )
    ctx.host.log(checked_level, message)


def read_series(series: str) -> tuple[Mapping[str, Any], ...]:
    """Read data rows from a capability-gated telemetry or state *series*.

    Args:
        series: Logical series identifier declared in ``store-read``.

    Returns:
        Tuple of cloned CBOR-serializable row dictionaries.

    Raises:
        SdkError: With ``code="unbound_host"`` when no host is bound,
            ``code="invalid_payload"`` when *series* is malformed, or
            ``code="capability_denied"`` when *series* was not granted in
            ``store_read``.
    """
    ctx = _require_context()
    checked = validate_series_name(series)
    if checked not in ctx.store_read:
        raise SdkError(
            f"series {checked!r} is not declared in [capabilities] store-read",
            code="capability_denied",
        )
    rows = ctx.host.read_series(checked)
    return tuple(
        _clone_cbor_mapping(row, context=f"series[{checked!r}][{idx}]")
        for idx, row in enumerate(rows)
    )


def write_series(
    series: str,
    rows: Mapping[str, Mapping[str, Any]],
    *,
    message: str,
) -> None:
    """Write keyed data *rows* to a capability-gated telemetry or state *series*.

    Args:
        series: Logical series identifier declared in ``store-write``.
        rows: Non-empty row keys mapped to CBOR-serializable row mappings.
        message: Non-empty commit/audit message describing the write.

    Raises:
        SdkError: With ``code="unbound_host"`` when no host is bound,
            ``code="invalid_payload"`` when *series*, *rows*, or *message* is
            malformed, or ``code="capability_denied"`` when *series* was not
            granted in ``store_write``.
    """
    ctx = _require_context()
    checked = validate_series_name(series)
    if not isinstance(message, str) or not message.strip():
        raise SdkError(
            "write_series requires a non-empty message",
            code="invalid_payload",
        )
    if not isinstance(rows, Mapping):
        raise SdkError(
            f"write_series rows must be a mapping, got {type(rows).__name__}",
            code="invalid_payload",
        )
    cloned_rows: dict[str, dict[str, Any]] = {}
    for row_key, row_val in rows.items():
        if not isinstance(row_key, str) or not row_key:
            raise SdkError(
                f"write_series row keys must be non-empty strings: {row_key!r}",
                code="invalid_payload",
            )
        cloned_rows[row_key] = _clone_cbor_mapping(
            row_val, context=f"write_series[{checked!r}].{row_key}"
        )
    if checked not in ctx.store_write:
        raise SdkError(
            f"series {checked!r} is not declared in [capabilities] store-write",
            code="capability_denied",
        )
    ctx.host.write_series(checked, cloned_rows, message=message)
