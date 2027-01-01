"""In-memory host double for unit-testing guest workshop extensions."""

from __future__ import annotations

from collections.abc import Callable, Collection, Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeAlias, TypeVar, cast, final

from livery.workshop_sdk._errors import SdkError
from livery.workshop_sdk._host import bind_host
from livery.workshop_sdk._path import normalize_relpath, validate_series_name
from livery.workshop_sdk._types import (
    DirEntry,
    ExecRequest,
    ExecResult,
    LogLevel,
    _clone_cbor_mapping,
    _clone_cbor_value,
)

if TYPE_CHECKING:
    from livery.workshop_sdk._packages import Package
    from livery.workshop_sdk._queries import Query

_T = TypeVar("_T")

ExecHandler: TypeAlias = Callable[[ExecRequest], ExecResult]
"""Tool execution callback for [livery.workshop_sdk.testing.MemoryHost][]."""


def _normalize_file_key(relpath: str) -> str:
    norm = normalize_relpath(relpath)
    if norm == ".":
        raise SdkError(
            "MemoryHost file path cannot be workspace root '.'",
            code="invalid_path",
        )
    return norm


@final
class MemoryHost:
    """In-memory [livery.workshop_sdk.HostBindings][] double for fast guest tests.

    Stores workspace files, symlinks, query answers, tool executions, captured
    logs, and telemetry series purely in memory so extension guest functions
    can be tested in microseconds without mounting ``livery-workshop``.

    Attributes:
        files: Mutable mapping of normalized workspace-relative paths to bytes.
        executable_files: Set of normalized file paths marked executable.
        symlinks: Mutable mapping of normalized symlink paths to target strings.
        answers: Mutable mapping of ``(query, normalized_target)`` to answers.
        exec_handler: Optional callback invoked for each ``exec_tool`` request.
        allowed_tools: Optional allowlist of tool names permitted in ``argv[0]``.
        asked: Mutable mapping of an extension query's name to the answer
            ``ask`` returns, which may hold functions.
        answer_payloads: Recorded ``(query, payload)`` pairs in call order.
        exec_requests: Recorded ``ExecRequest`` records in call order.
        logs: Recorded ``(level, message)`` pairs in call order.
        series: Nested ``{series: {row_key: row_dict}}`` in-memory series store.
        series_commits: Recorded ``(series, row_keys, message)`` write audit log.
    """

    def __init__(
        self,
        *,
        files: Mapping[str, bytes | str] | None = None,
        executable_files: Collection[str] = (),
        symlinks: Mapping[str, str] | None = None,
        answers: Mapping[tuple[str, str], Any] | None = None,
        exec_handler: ExecHandler | None = None,
        allowed_tools: Collection[str] | None = None,
        series: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
    ) -> None:
        """Initialize an in-memory host with optional seed state.

        Args:
            files: Initial workspace files as ``bytes`` or UTF-8 ``str`` values.
            executable_files: Paths of files whose executable bit is set.
            symlinks: Initial symbolic links mapped to their target path text.
            answers: Initial ``(query, target)`` answers.
            exec_handler: Callback handling ``exec_tool`` calls; defaults to
                returning ``ExecResult(exit_code=0)``.
            allowed_tools: When provided, restricts ``request.argv[0]`` (by
                basename) to this set and raises ``SdkError(code="tool_denied")``
                otherwise.
            series: Initial telemetry/state series data keyed by series name and
                row key.
        """
        self.files: dict[str, bytes] = {}
        self.executable_files: set[str] = {
            _normalize_file_key(path) for path in executable_files
        }
        if files is not None:
            for path, content in files.items():
                self.put_file(
                    path,
                    content,
                    executable=_normalize_file_key(path) in self.executable_files,
                )
        self.symlinks: dict[str, str] = {}
        if symlinks is not None:
            for path, target in symlinks.items():
                self.symlinks[_normalize_file_key(path)] = target
        self.answers: dict[tuple[str, str], Any] = {}
        self.asked: dict[str, object] = {}
        self.answer_payloads: list[tuple[str, dict[str, Any]]] = []
        if answers is not None:
            for (query, target), value in answers.items():
                self.set_answer(query, value, target=target)
        self.exec_handler: ExecHandler | None = exec_handler
        self.allowed_tools: set[str] | None = (
            set(allowed_tools) if allowed_tools is not None else None
        )
        self.exec_requests: list[ExecRequest] = []
        self.logs: list[tuple[LogLevel, str]] = []
        self.series: dict[str, dict[str, dict[str, Any]]] = {}
        if series is not None:
            for series_name, bucket in series.items():
                checked_series = validate_series_name(series_name)
                self.series[checked_series] = {
                    row_key: _clone_cbor_mapping(
                        row_val,
                        context=f"series[{checked_series!r}].{row_key}",
                    )
                    for row_key, row_val in bucket.items()
                }
        self.series_commits: list[tuple[str, tuple[str, ...], str]] = []

    def put_file(
        self,
        relpath: str,
        content: bytes | str,
        *,
        executable: bool = False,
    ) -> None:
        """Write or overwrite *relpath* in memory with ``bytes`` or UTF-8 ``str``."""
        norm = _normalize_file_key(relpath)
        raw = content.encode("utf-8") if isinstance(content, str) else content
        self.files[norm] = raw
        if executable:
            self.executable_files.add(norm)
        else:
            self.executable_files.discard(norm)

    def remove_file(self, relpath: str) -> None:
        """Delete *relpath* from ``files`` and ``executable_files`` if present."""
        norm = _normalize_file_key(relpath)
        self.files.pop(norm, None)
        self.executable_files.discard(norm)

    def set_answer(self, query: str, value: Any, *, target: str = ".") -> None:
        """Configure the CBOR-serializable *value* returned for ``(query, target)``."""
        norm_target = normalize_relpath(target)
        self.answers[(query, norm_target)] = _clone_cbor_value(
            value, context=f"answers[{query!r}]"
        )

    @contextmanager
    def bind(
        self,
        *,
        store_read: Collection[str] = (),
        store_write: Collection[str] = (),
    ) -> Generator[MemoryHost]:
        """Bind this ``MemoryHost`` via [livery.workshop_sdk.bind_host][]."""
        with bind_host(
            self,
            store_read=store_read,
            store_write=store_write,
        ) as bound:
            yield bound

    def read_file(self, relpath: str) -> bytes | None:
        """Return stored bytes for *relpath*, or ``None`` when absent."""
        norm = _normalize_file_key(relpath)
        return self.files.get(norm)

    def list_dir(self, relpath: str = ".") -> tuple[DirEntry, ...]:
        """Return sorted [livery.workshop_sdk.DirEntry][] items under *relpath*."""
        norm = normalize_relpath(relpath)
        prefix = "" if norm == "." else f"{norm}/"
        entries: dict[str, DirEntry] = {}

        for file_path, blob in self.files.items():
            if prefix and not file_path.startswith(prefix):
                continue
            remainder = file_path[len(prefix) :]
            if "/" in remainder:
                dir_name = remainder.split("/", maxsplit=1)[0]
                entries.setdefault(dir_name, DirEntry(name=dir_name, kind="dir"))
            else:
                entries[remainder] = DirEntry(
                    name=remainder,
                    kind="file",
                    size=len(blob),
                    executable=file_path in self.executable_files,
                )

        for link_path, target in self.symlinks.items():
            if prefix and not link_path.startswith(prefix):
                continue
            remainder = link_path[len(prefix) :]
            if "/" in remainder:
                dir_name = remainder.split("/", maxsplit=1)[0]
                entries.setdefault(dir_name, DirEntry(name=dir_name, kind="dir"))
            else:
                entries[remainder] = DirEntry(
                    name=remainder,
                    kind="symlink",
                    size=len(target.encode("utf-8")),
                    executable=False,
                )

        return tuple(entries[name] for name in sorted(entries))

    def answer(
        self,
        query: str,
        target: str = ".",
        *,
        payload: Mapping[str, Any] | None = None,
    ) -> Any:
        """Return the configured answer for ``(query, target)``, or ``None``.

        A given *payload* is recorded in ``answer_payloads``.
        """
        if payload is not None:
            self.answer_payloads.append((query, dict(payload)))
        norm_target = normalize_relpath(target)
        val = self.answers.get((query, norm_target))
        return _clone_cbor_value(val, context=f"answers[{query!r}]")

    def ask(self, subject: Package | Path, query: Query[_T]) -> _T:
        """Return ``asked[query.name]``, whichever *subject* the question is about.

        Raises:
            KeyError: When the test gave no answer to *query*.
        """
        return cast("_T", self.asked[query.name])

    def exec_tool(self, request: ExecRequest) -> ExecResult:
        """Record *request*, enforce ``allowed_tools``, and invoke ``exec_handler``."""
        tool_name = request.argv[0].rsplit("/", maxsplit=1)[-1]
        if self.allowed_tools is not None and tool_name not in self.allowed_tools:
            raise SdkError(
                f"tool {tool_name!r} is not declared for this step",
                code="tool_denied",
            )
        self.exec_requests.append(request)
        if self.exec_handler is None:
            return ExecResult(exit_code=0)
        return self.exec_handler(request)

    def log(self, level: LogLevel, message: str) -> None:
        """Append ``(level, message)`` to ``logs``."""
        self.logs.append((level, message))

    def read_series(self, series: str) -> tuple[Mapping[str, Any], ...]:
        """Return key-sorted cloned row mappings stored for *series*."""
        checked = validate_series_name(series)
        bucket = self.series.get(checked, {})
        return tuple(
            _clone_cbor_mapping(bucket[key], context=f"series[{checked!r}].{key}")
            for key in sorted(bucket)
        )

    def write_series(
        self,
        series: str,
        rows: Mapping[str, Mapping[str, Any]],
        *,
        message: str,
    ) -> None:
        """Upsert *rows* into *series* and record ``(series, keys, message)``."""
        checked = validate_series_name(series)
        bucket = self.series.setdefault(checked, {})
        for row_key, row_val in rows.items():
            bucket[row_key] = _clone_cbor_mapping(
                row_val,
                context=f"series[{checked!r}].{row_key}",
            )
        self.series_commits.append((checked, tuple(sorted(rows)), message))
