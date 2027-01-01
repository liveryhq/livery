"""Read TOML files by path, one parse per file state, one audit event per key.

Every TOML file the workshop or an extension reads by path goes through
`open_toml` or `read_toml_file` (``[phases.lint.toml-reads]`` refuses
``tomllib`` elsewhere). `open_toml` caches parsed tables per process by
``(realpath, st_size, st_mtime_ns)`` and wraps raw file opens in
``sys.audit("livery.piece.begin", resolved_path)`` and
``sys.audit("livery.piece.end", resolved_path)``. Traversing keys or calling
`.section(dotted_key)` on the returned `TomlView` emits
``sys.audit("livery.piece.read", resolved_path, dotted_key)``, while root
materialisation (`.to_dict()`, root iteration, `len(view)`) emits
``sys.audit("livery.piece.whole", resolved_path)``, so a test's recorded
reads name every key it used.

[livery.workshop_sdk.read_toml_section][] reads a workspace-relative file
through the bound host instead.
"""

from __future__ import annotations

import os
import sys
import time
import tomllib
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from livery.workshop_sdk._errors import SdkError

TOMLDecodeError = tomllib.TOMLDecodeError
"""Exception raised when TOML text cannot be decoded."""

#: Maximum number of parsed TOML documents retained in the per-process cache.
_MAX_CACHE_ENTRIES = 2048

#: Racy-mtime window (50 ms in nanoseconds) matching Git's racy-git threshold.
_RACY_MTIME_WINDOW_NS = 50_000_000

#: Original unpatched ``Path.read_text`` used to detect test monkeypatches.
_ORIG_PATH_READ_TEXT = Path.read_text

#: Per-process parsed TOML cache keyed by ``(realpath, size, mtime_ns)`` and
#: storing ``(is_racy, raw_bytes, parsed_dict)``.
_TOML_CACHE: dict[tuple[str, int, int], tuple[bool, bytes, dict[str, Any]]] = {}


def _clone_toml_value(value: Any) -> Any:
    """Deep-copy mutable TOML containers; TOML scalars are immutable."""
    if isinstance(value, dict):
        return {k: _clone_toml_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clone_toml_value(v) for v in value]
    return value


def extract_dotted_toml(data: Mapping[str, Any], dotted_key: str) -> tuple[bool, Any]:
    """Resolve *dotted_key* through nested TOML mappings, preferring exact keys."""
    cur: Any = data
    rem = dotted_key
    while rem:
        if not isinstance(cur, Mapping):
            return False, None
        if rem in cur:
            return True, cur[rem]
        head, sep, tail = rem.partition(".")
        if not sep:
            return False, None
        if head in cur:
            cur = cur[head]
            rem = tail
            continue
        matched_key = next(
            (
                k
                for k in sorted(
                    (k for k in cur if isinstance(k, str)),
                    key=len,
                    reverse=True,
                )
                if rem.startswith(f"{k}.")
            ),
            None,
        )
        if matched_key is None:
            return False, None
        cur = cur[matched_key]
        rem = rem[len(matched_key) + 1 :]
    return True, cur


class TomlView(Mapping[str, Any]):
    """Read-only TOML mapping wrapper emitting ``sys.audit("livery.piece.*")``."""

    __slots__ = ("_data", "_prefix", "_resolved_path")

    def __init__(
        self,
        data: dict[str, Any],
        *,
        resolved_path: str | None = None,
        prefix: str = "",
    ) -> None:
        self._data = data
        self._resolved_path = resolved_path
        self._prefix = prefix

    @property
    def path(self) -> Path | None:
        """Resolved filesystem path backing this view, or ``None`` if in-memory."""
        return Path(self._resolved_path) if self._resolved_path is not None else None

    @property
    def prefix(self) -> str:
        """Dotted table path from the document root to this view."""
        return self._prefix

    def _join(self, key: str) -> str:
        return f"{self._prefix}.{key}" if self._prefix else key

    def _emit_read(self, dotted_key: str) -> None:
        if self._resolved_path is not None:
            sys.audit("livery.piece.read", self._resolved_path, dotted_key)

    def _emit_subtable(self, dotted_key: str) -> None:
        if self._resolved_path is not None:
            sys.audit("livery.piece.subtable", self._resolved_path, dotted_key)

    def _emit_whole_or_self(self) -> None:
        if self._resolved_path is not None:
            if self._prefix:
                sys.audit("livery.piece.read", self._resolved_path, self._prefix)
            else:
                sys.audit("livery.piece.whole", self._resolved_path)

    def _wrap(self, dotted_key: str, value: Any) -> Any:
        if isinstance(value, dict):
            self._emit_subtable(dotted_key)
            return TomlView(value, resolved_path=self._resolved_path, prefix=dotted_key)
        self._emit_read(dotted_key)
        return _clone_toml_value(value)

    def __getitem__(self, key: str) -> Any:
        if not isinstance(key, str):
            raise KeyError(key)
        dotted = self._join(key)
        if key not in self._data:
            self._emit_read(dotted)
            raise KeyError(key)
        return self._wrap(dotted, self._data[key])

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        dotted = self._join(key)
        if key not in self._data:
            self._emit_read(dotted)
            return False
        if isinstance(self._data[key], dict):
            self._emit_subtable(dotted)
        else:
            self._emit_read(dotted)
        return True

    def section(self, dotted_key: str, default: Any = None) -> Any:
        """Read *dotted_key* relative to this view and emit ``livery.piece.read``."""
        if not dotted_key:
            return self.to_dict()
        full_key = self._join(dotted_key)
        found, value = extract_dotted_toml(self._data, dotted_key)
        self._emit_read(full_key)
        if not found:
            return default
        return _clone_toml_value(value)

    def to_dict(self) -> dict[str, Any]:
        """Materialise a detached mutable dictionary copy of this table."""
        self._emit_whole_or_self()
        return {k: _clone_toml_value(v) for k, v in self._data.items()}

    def __iter__(self) -> Iterator[str]:
        self._emit_whole_or_self()
        return iter(self._data)

    def __len__(self) -> int:
        self._emit_whole_or_self()
        return len(self._data)

    def __bool__(self) -> bool:
        self._emit_whole_or_self()
        return bool(self._data)

    def __repr__(self) -> str:
        return f"TomlView(path={self._resolved_path!r}, prefix={self._prefix!r})"


def clear_toml_cache() -> None:
    """Clear the per-process parsed TOML cache."""
    _TOML_CACHE.clear()


def parse_toml_text(text: str) -> dict[str, Any]:
    """Parse UTF-8 TOML *text* in memory without touching the filesystem.

    Args:
        text: TOML document text.

    Returns:
        Parsed top-level TOML dictionary.

    Raises:
        SdkError: With ``code="invalid_payload"`` when *text* is not a ``str``.
        TOMLDecodeError: When *text* is not valid TOML syntax.
    """
    if not isinstance(text, str):
        raise SdkError(
            f"parse_toml_text requires a string, got {type(text).__name__}",
            code="invalid_payload",
        )
    return tomllib.loads(text)


def open_toml(path: str | os.PathLike[str]) -> TomlView:
    """Open and parse TOML file *path* as a piecewise-audited `TomlView`."""
    target = Path(path)
    resolved = os.path.realpath(os.fspath(target))
    if Path.read_text is not _ORIG_PATH_READ_TEXT:
        sys.audit("livery.piece.begin", resolved)
        try:
            data = tomllib.loads(target.read_text(encoding="utf-8"))
        finally:
            sys.audit("livery.piece.end", resolved)
        return TomlView(data, resolved_path=resolved)
    st = os.stat(resolved)
    key = (resolved, st.st_size, st.st_mtime_ns)
    sys.audit("livery.piece.begin", resolved)
    try:
        entry = _TOML_CACHE.get(key)
        if entry is None:
            read_started_ns = time.time_ns()
            with open(resolved, "rb") as handle:
                raw = handle.read()
            parsed = tomllib.loads(raw.decode("utf-8"))
            is_racy = (read_started_ns - st.st_mtime_ns) < _RACY_MTIME_WINDOW_NS
            if len(_TOML_CACHE) >= _MAX_CACHE_ENTRIES:
                _TOML_CACHE.clear()
            _TOML_CACHE[key] = (is_racy, raw, parsed)
        else:
            cached_racy, cached_raw, parsed = entry
            if cached_racy:
                read_started_ns = time.time_ns()
                with open(resolved, "rb") as handle:
                    raw = handle.read()
                still_racy = (read_started_ns - st.st_mtime_ns) < _RACY_MTIME_WINDOW_NS
                if raw == cached_raw:
                    if not still_racy:
                        _TOML_CACHE[key] = (False, cached_raw, parsed)
                else:
                    parsed = tomllib.loads(raw.decode("utf-8"))
                    _TOML_CACHE[key] = (still_racy, raw, parsed)
    finally:
        sys.audit("livery.piece.end", resolved)
    return TomlView(parsed, resolved_path=resolved)


def read_toml_file(
    path: str | os.PathLike[str],
    dotted_key: str,
    default: Any = None,
) -> Any:
    """Read *dotted_key* from TOML file *path*, returning *default* when absent.

    Returns *default* when *path* does not exist or *dotted_key* is absent;
    propagates `TOMLDecodeError`, `UnicodeDecodeError`, and non-missing
    `OSError` exceptions.
    """
    try:
        view = open_toml(path)
    except FileNotFoundError:
        return default
    return view.section(dotted_key, default)
