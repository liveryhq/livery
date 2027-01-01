"""Pure-stdlib runtime observer hook for recording what a test item reads.

Loaded into every Python process of an observed test item through a
``.pth`` file (`PTH_NAME`) installed in the environment's ``site-packages``.
When `OBSERVER_VARIABLE` is unset the ``.pth`` file imports nothing and
costs a single environment lookup. When armed, `start()` attaches a
coarse `sys.addaudithook` (file opens, directory listings, subprocess
spawns) and an `atexit` flush that records imported first-party modules
and top-level import names without importing ``pathlib``, ``dataclasses``,
``importlib.metadata``, ``livery.workshop``, or ``pytest``.
"""

from __future__ import annotations

import atexit
import gc
import json
import os
import sys
import threading

TYPE_CHECKING = False
if TYPE_CHECKING:
    import importlib.metadata
    from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
    from pathlib import Path, PureWindowsPath
    from types import FrameType
    from typing import Any

    from livery.workshop import PieceDigester

#: Environment variable that arms the observer in a test item process and
#: every Python child process that inherits the environment. Holds the
#: path to the JSON configuration file for the current item.
OBSERVER_VARIABLE = "LIVERY_OBSERVER"

#: ``.pth`` filename installed into ``site-packages``. Starts with ``z1_``
#: so Python's ``site`` processes editable ``livery_*.pth`` entries first.
PTH_NAME = "z1_livery_pytest_observer.pth"

#: Single-line ``.pth`` payload: one ``os.getenv`` lookup when unarmed.
PTH_CONTENT = (
    f'import os; os.getenv("{OBSERVER_VARIABLE}") and '
    '__import__("livery.extensions.pytest._observer", fromlist=["start"]).start()\n'
)

#: Repository-internal directories and ephemeral files ignored by the observer.
_DEFAULT_ENV_DIR = ".toolroom"
_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".workshop",
        ".venv",
        "__pycache__",
        ".DS_Store",
        "fm-gate.json",
        "htmlcov",
    }
)


def _is_ignored_entry(name: str) -> bool:
    """Whether path component *name* is an ephemeral VCS, cache, or profile entry."""
    return (
        name in _IGNORED_DIRS
        or (name.startswith(".") and name.endswith("_cache"))
        or name == ".coverage"
        or name.startswith(".coverage.")
        or name.startswith("fm-profile")
    )


def _is_always_ignored_relative(relative: str) -> bool:
    """Whether *relative* lives under a VCS or internal tool dir never tracked."""
    return any(part in _IGNORED_DIRS for part in relative.split("/"))


#: Original unpatched ``os.stat`` / ``os.lstat`` callables used internally by
#: the observer so its own path checks never recurse through the probe wrapper.
_ORIG_STAT = os.stat
_ORIG_LSTAT = os.lstat


#: Config filenames that pytest's own upward discovery probes before tests run.
_PYTEST_CONFIG_NAMES: frozenset[str] = frozenset(
    {"pyproject.toml", "pytest.toml", "pytest.ini", "setup.cfg", "tox.ini"}
)

#: Host platform captured at import time so monkeypatching ``os.name`` in a
#: test cannot redirect audit-hook path construction to the wrong OS flavor.
_HOST_IS_NT = os.name == "nt"

_LOCAL = threading.local()
_ACTIVE = False


class _Installed:
    """What the installed distributions' own records say, read in one pass.

    Attributes:
        by_top: Each top-level import name, to the ``(norm_dist, version)``
            pairs that provide it.
        graph: Each ``norm_dist``, to its version and what it requires directly.
        by_file: Each installed file's resolved path, to the
            ``(norm_dist, version)`` that owns it. Modules in a shared PEP 420
            namespace (such as ``livery.*``) resolve to their own distribution
            here, where their top-level name is the same for all.
    """

    __slots__ = ("by_file", "by_top", "graph")

    def __init__(
        self,
        *,
        by_top: dict[str, tuple[tuple[str, str], ...]],
        graph: dict[str, tuple[str, tuple[str, ...]]],
        by_file: dict[str, tuple[str, str]],
    ) -> None:
        self.by_top = by_top
        self.graph = graph
        self.by_file = by_file


#: What `_installed` read, once for the process, and the lock it is read under.
#: The runner's threads finish their first files together and all ask at once:
#: one reads, and the others wait for it instead of reading the same records.
_INSTALLED: _Installed | None = None
_INSTALLED_LOCK = threading.Lock()


class _Paused:
    """Context manager suspending observer recording on the current thread."""

    def __enter__(self) -> None:
        self._prev = bool(getattr(_LOCAL, "busy", False))
        _LOCAL.busy = True

    def __exit__(self, *_exc: object) -> None:
        _LOCAL.busy = self._prev


def paused() -> _Paused:
    """Temporarily pause observer audit recording on the current thread."""
    return _Paused()


def ensure_pth(site_packages: Path | None = None) -> Path:
    """Idempotently install `PTH_NAME` into *site_packages* (or active purelib)."""
    from pathlib import Path

    if site_packages is not None:
        target_dir = site_packages
    else:
        import sysconfig

        target_dir = Path(sysconfig.get_path("purelib"))
    target = target_dir / PTH_NAME
    if target.is_file() and target.read_text(encoding="utf-8") == PTH_CONTENT:
        return target
    target_dir.mkdir(parents=True, exist_ok=True)
    tmp = target_dir / f".{PTH_NAME}.{os.getpid()}.tmp"
    tmp.write_text(PTH_CONTENT, encoding="utf-8")
    os.replace(tmp, target)
    return target


def _strip_windows_prefix(text: str) -> str:
    r"""Remove Windows extended-length ``\\?\`` or ``//?/`` prefixes."""
    for prefix in ("\\\\?\\UNC\\", "//?/UNC/", "\\\\?\\unc\\", "//?/unc/"):
        if text.startswith(prefix):
            return "\\\\" + text[len(prefix) :]
    for prefix in ("\\\\?\\", "//?/"):
        if text.startswith(prefix):
            return text[len(prefix) :]
    return text


def _looks_windows(text: str) -> bool:
    """Whether *text* carries a Windows drive letter or extended prefix."""
    return text.startswith(("\\\\?\\", "//?/", "\\\\")) or (
        len(text) >= 2 and text[1] == ":" and text[0].isalpha()
    )


def _is_ignored_relative(relative: str) -> bool:
    """Whether *relative* (POSIX) lives under an ignored cache, profile, or VCS path."""
    return any(_is_ignored_entry(part) for part in relative.split("/"))


def _resolve_with_junctions(path: Path) -> Path:
    """Resolve *path* (treating symlinks and Windows junctions alike).

    Works even when the final component(s) do not exist yet by resolving
    the longest existing ancestor and re-appending the missing tail.
    """
    is_junction = getattr(os.path, "isjunction", None)
    tail: list[str] = []
    probe = path
    while probe != probe.parent:
        exists = (
            probe.exists()
            or probe.is_symlink()
            or (callable(is_junction) and bool(is_junction(probe)))
        )
        if exists:
            break
        tail.append(probe.name)
        probe = probe.parent
    resolved = probe.resolve(strict=False)
    for part in reversed(tail):
        resolved = resolved.parent if part == ".." else resolved / part
    return resolved


def _relative_from_parts(
    path_parts: tuple[str, ...],
    root_parts: tuple[str, ...],
    *,
    case_insensitive: bool,
    allow_root: bool,
) -> str | None:
    """Relative POSIX path from *root_parts* to *path_parts*, or ``None``."""
    if len(path_parts) < len(root_parts):
        return None
    head = path_parts[: len(root_parts)]
    if case_insensitive:
        matched = [p.lower() for p in head] == [p.lower() for p in root_parts]
    else:
        matched = head == root_parts
    if not matched:
        return None
    tail = path_parts[len(root_parts) :]
    if not tail:
        return "." if allow_root else None
    rel_posix = "/".join(tail)
    return None if _is_ignored_relative(rel_posix) else rel_posix


def _win_norm_parts(path: PureWindowsPath) -> tuple[str, ...]:
    """Normalize a `PureWindowsPath`'s components, folding ``..`` segments."""
    norm: list[str] = []
    for idx, part in enumerate(p for p in path.parts if p not in ("", "\\", "/")):
        if idx == 0:
            norm.append(part.rstrip("\\/").lower())
        elif part == "..":
            if len(norm) > 1:
                norm.pop()
        else:
            norm.append(part)
    return tuple(norm)


def normalize_repo_path(
    raw: str | bytes | os.PathLike[str] | os.PathLike[bytes],
    root: Path,
    *,
    windows: bool | None = None,
    real_case: Callable[[Path], Path] | None = None,
    allow_root: bool = False,
) -> str | None:
    r"""Normalize *raw* to a canonical POSIX path relative to *root*, or ``None``.

    Drops Windows ``\\?\`` prefixes, compares drive letters and paths
    case-insensitively on Windows, treats Windows junctions like symlinks,
    recovers on-disk case when present, and returns ``None`` for paths
    outside *root* or under ignored cache/VCS directories.
    """
    from pathlib import PosixPath, PureWindowsPath, WindowsPath

    text = os.fsdecode(raw)
    if not text:
        return None
    is_win = (
        windows
        if windows is not None
        else (_HOST_IS_NT or _looks_windows(text) or _looks_windows(str(root)))
    )
    cleaned = _strip_windows_prefix(text)
    root_text = _strip_windows_prefix(str(root))

    if is_win and not _HOST_IS_NT:
        win_root = PureWindowsPath(root_text)
        win_raw = PureWindowsPath(cleaned)
        if not win_raw.is_absolute():
            win_raw = win_root / win_raw
        return _relative_from_parts(
            _win_norm_parts(win_raw),
            _win_norm_parts(win_root),
            case_insensitive=True,
            allow_root=allow_root,
        )

    host_path = WindowsPath if _HOST_IS_NT else PosixPath
    candidate = host_path(cleaned)
    if not candidate.is_absolute():
        candidate = host_path.cwd() / candidate
    resolved_root = _resolve_with_junctions(host_path(root_text))
    resolved_path = _resolve_with_junctions(candidate)
    if real_case is not None:
        resolved_path = real_case(resolved_path)
    return _relative_from_parts(
        resolved_path.parts,
        resolved_root.parts,
        case_insensitive=is_win,
        allow_root=allow_root,
    )


def _is_pytest_config_search() -> bool:
    """Whether the current call stack is pytest's own upward config discovery."""
    frame: FrameType | None = sys._getframe(2)
    depth = 0
    while frame is not None and depth < 14:
        filename = frame.f_code.co_filename.replace("\\", "/").lower()
        if "/_pytest/config/" in filename or "/iniconfig/" in filename:
            return True
        frame = frame.f_back
        depth += 1
    return False


def _is_importlib_path_cache() -> bool:
    """Whether the current call stack is a framework directory scan.

    Python's import machinery lists every ``sys.path`` / ``pythonpath`` entry
    when populating ``FileFinder._fill_cache`` and when ``importlib.metadata``
    scans for entry points (``FastPath.children``), pytest descends the
    repository tree via ``_pytest.pathlib.scandir`` while collecting a test
    file, and coverage.py calls ``os.listdir`` on every ancestor directory in
    ``coverage.files.actual_path`` to recover on-disk case on Windows.
    Recording those probes would place ``.``, ``packages``, and every
    workspace ``src/`` and ``tests/`` directory in every test item's ``dirs``
    read-set so adding or deleting any file anywhere invalidates all items.
    Actual imported files are still recorded by ``_on_open`` and ``flush()``,
    and explicit ``os.listdir`` / ``os.scandir`` calls from test or
    production code are still recorded.
    """
    frame: FrameType | None = sys._getframe(2)
    depth = 0
    while frame is not None and depth < 6:
        code = frame.f_code
        filename = code.co_filename.replace("\\", "/").lower()
        if code.co_name == "_fill_cache" and "importlib._bootstrap" in filename:
            return True
        if "/importlib/metadata/" in filename or "/importlib_metadata/" in filename:
            return True
        if code.co_name == "scandir" and (
            filename.endswith("/_pytest/pathlib.py") or filename == "_pytest/pathlib.py"
        ):
            return True
        if code.co_name == "actual_path" and (
            filename.endswith("/coverage/files.py") or filename == "coverage/files.py"
        ):
            return True
        frame = frame.f_back
        depth += 1
    return False


def _matches_python_basename(name: str) -> bool:
    """Whether *name* matches a Python interpreter executable basename."""
    low = name.lower().removesuffix(".exe")
    for prefix in ("pythonw", "python", "pypy"):
        if low.startswith(prefix):
            rest = low[len(prefix) :]
            if not rest:
                return True
            parts = rest.split(".")
            if len(parts[-1]) > 1 and parts[-1].endswith("t"):
                parts[-1] = parts[-1][:-1]
            return all(part.isdigit() for part in parts)
    return False


def _is_python_executable(cmd: str) -> bool:
    """Whether *cmd* names a Python interpreter executable."""
    if _matches_python_basename(os.path.basename(cmd)):
        return True
    try:
        return os.path.samefile(cmd, sys.executable)
    except OSError:
        return False


def _resolve_executable(cmd: str, cwd: Any = None, env: Any = None) -> str:
    """Resolve *cmd* to its un-dereferenced absolute path, or ``""`` if absent."""
    import shutil

    if os.path.sep in cmd or (os.path.altsep and os.path.altsep in cmd):
        if os.path.isabs(cmd):
            candidate = cmd
        else:
            if isinstance(cwd, (str, bytes, os.PathLike)):
                base_dir = os.fsdecode(cwd)
            else:
                try:
                    base_dir = os.getcwd()
                except OSError:
                    return ""
            candidate = os.path.join(base_dir, cmd)
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)
        if _HOST_IS_NT:
            found_win = shutil.which(candidate)
            if found_win:
                return os.path.abspath(found_win)
        return ""
    path_arg: str | None = None
    if isinstance(env, dict):
        for key, value in env.items():
            name = os.fsdecode(key) if isinstance(key, (str, bytes)) else str(key)
            if name.upper() == "PATH" if _HOST_IS_NT else name == "PATH":
                path_arg = (
                    os.fsdecode(value)
                    if isinstance(value, (str, bytes))
                    else str(value)
                )
                break
    try:
        found = shutil.which(cmd, path=path_arg)
    except OSError:
        return ""
    if not found:
        return ""
    if os.path.isabs(found):
        return os.path.normpath(found)
    try:
        return os.path.abspath(found)
    except OSError:
        return found


def _executable_exists(cmd: str) -> bool:
    """Whether *cmd* resolves to an existing executable on disk or PATH."""
    return bool(_resolve_executable(cmd))


def _env_has_observer(env: Any) -> bool:
    """Whether a subprocess *env* mapping preserves `OBSERVER_VARIABLE`."""
    if not isinstance(env, dict):
        return True
    for key, value in env.items():
        name = os.fsdecode(key) if isinstance(key, (str, bytes)) else str(key)
        if name.upper() == OBSERVER_VARIABLE:
            return bool(value)
    return False


def _is_framework_stat_probe(*, max_depth: int = 12) -> bool:
    """Whether the immediate caller of a missing-path stat probe is a framework.

    Skips thin stdlib path wrapper frames (``posixpath``, ``ntpath``,
    ``genericpath``, ``pathlib``, ``os``) to inspect the actual caller: if
    that caller belongs to ``importlib``, ``_pytest``, ``pluggy``,
    ``iniconfig``, ``coverage``, ``site``, ``pkgutil``, or ``linecache``,
    the missing-file probe is internal framework machinery rather than user
    or test code.
    """
    frame: FrameType | None = sys._getframe(2)
    depth = 0
    while frame is not None and depth < max_depth:
        filename = frame.f_code.co_filename.replace("\\", "/").lower()
        if (
            filename
            in (
                "<frozen posixpath>",
                "<frozen ntpath>",
                "<frozen genericpath>",
                "<frozen os>",
            )
            or filename.endswith(
                (
                    "/posixpath.py",
                    "/ntpath.py",
                    "/genericpath.py",
                    "/os.py",
                    "/shutil.py",
                    "/pathlib.py",
                    "/pathlib/__init__.py",
                    "/pathlib/_local.py",
                    "/pathlib/_abc.py",
                    "/_observer.py",
                )
            )
            or "/pathlib/" in filename
        ):
            frame = frame.f_back
            depth += 1
            continue
        return (
            "importlib._bootstrap" in filename
            or "/importlib/" in filename
            or "/importlib_metadata/" in filename
            or "/_pytest/" in filename
            or "/pluggy/" in filename
            or "/iniconfig/" in filename
            or "/coverage/" in filename
            or filename in ("<frozen site>", "<frozen zipimport>")
            or filename.endswith(("/site.py", "/pkgutil.py", "/linecache.py"))
            or "zipimport" in filename
        )
    return False


def _is_importlib_bytecode_write() -> bool:
    """Whether the current write originates from Python or pytest's ``.pyc`` writer."""
    frame: FrameType | None = sys._getframe(2)
    depth = 0
    while frame is not None and depth < 14:
        filename = frame.f_code.co_filename.replace("\\", "/").lower()
        if (
            "importlib._bootstrap_external" in filename
            or "/_pytest/assertion/rewrite.py" in filename
        ):
            return True
        frame = frame.f_back
        depth += 1
    return False


def _is_allowed_write_relative(relative: str) -> bool:
    """Whether a write under *relative* targets a runner cache or virtualenv."""
    parts = relative.split("/")
    first = parts[0]
    if first in (".workshop", ".venv", _DEFAULT_ENV_DIR):
        return True
    if ".pytest_cache" in parts:
        return True
    return "__pycache__" in parts and _is_importlib_bytecode_write()


def _prune_sys_path(
    root_cmp: str,
    root_prefix_cmp: str,
    allowed_prefixes: list[str],
) -> None:
    """Drop ``sys.path`` entries inside *root_cmp* outside *allowed_prefixes*."""
    sep = os.sep
    norm_allowed: list[tuple[str, str]] = []
    for raw in allowed_prefixes:
        if not raw:
            continue
        real = os.path.realpath(_strip_windows_prefix(raw))
        cmp = real.lower() if _HOST_IS_NT else real
        prefix = cmp if cmp.endswith(sep) else cmp + sep
        norm_allowed.append((cmp, prefix))
    if not norm_allowed:
        return
    kept: list[str] = []
    for entry in sys.path:
        if not entry:
            kept.append(entry)
            continue
        real = os.path.realpath(_strip_windows_prefix(entry))
        cmp = real.lower() if _HOST_IS_NT else real
        if cmp == root_cmp or cmp.startswith(root_prefix_cmp):
            rel = (
                ""
                if cmp == root_cmp
                else real[len(root_prefix_cmp) :].replace("\\", "/")
            )
            first = rel.split("/", 1)[0]
            if first in (".venv", _DEFAULT_ENV_DIR, ".workshop"):
                kept.append(entry)
                continue
            if not any(cmp == a or cmp.startswith(ap) for a, ap in norm_allowed):
                continue
        kept.append(entry)
    sys.path[:] = kept


class _ProcessObserver:
    """In-process audit collector for one observed Python process."""

    def __init__(
        self, root: str | os.PathLike[str], out_dir: str | os.PathLike[str]
    ) -> None:
        self.root = os.path.realpath(_strip_windows_prefix(os.fspath(root)))
        sep = os.sep
        self._root_prefix = self.root if self.root.endswith(sep) else self.root + sep
        self._root_cmp = self.root.lower() if _HOST_IS_NT else self.root
        self._root_prefix_cmp = (
            self._root_prefix.lower() if _HOST_IS_NT else self._root_prefix
        )
        self.out_dir = os.fspath(out_dir)
        out_real = os.path.realpath(_strip_windows_prefix(self.out_dir))
        self._out_prefix_cmp = (
            (out_real if out_real.endswith(sep) else out_real + sep).lower()
            if _HOST_IS_NT
            else (out_real if out_real.endswith(sep) else out_real + sep)
        )
        self.pid = os.getpid()
        self.ppid = os.getppid()
        self.files: set[str] = set()
        self.absent: set[str] = set()
        self.dirs: set[str] = set()
        self.pieces: set[tuple[str, str]] = set()
        self._piece_subtables: set[tuple[str, str]] = set()
        self._piece_opened: set[str] = set()
        self._piece_whole: set[str] = set()
        self.file_stats: dict[str, list[int]] = {}
        self.native_tools: set[str] = set()
        self.spawned_python_children = 0
        self.lost_child_hook = False
        self.forked = False
        self.mutated_files: set[str] = set()
        self.writes: set[str] = set()
        self.env_keys: set[str] = set()
        self.spawned_tools: set[tuple[str, str]] = set()
        self._seen_open: set[str] = set()
        self._seen_absent: set[str] = set()
        #: Missing paths outside the root, or in a directory no read-set
        #: names. A test can ask for the same few under its temporary
        #: directory thousands of times, and each answer costs a walk of the
        #: stack and a look at the disk.
        self._seen_outside: set[str] = set()
        self._seen_dir: set[str] = set()
        self._dir_cache: dict[str, str] = {}
        self._lock = threading.Lock()

    def _normalize_with_resolved(
        self, text: str, *, allow_root: bool
    ) -> tuple[str | None, str]:
        """Return ``(repo_relative_or_None, realpath)`` using cached parent dirs."""
        cleaned = _strip_windows_prefix(text)
        if not os.path.isabs(cleaned):
            cleaned = os.path.join(os.getcwd(), cleaned)
        parent_str, name = os.path.split(cleaned)
        if (
            ".." not in cleaned
            and name not in ("", ".", "..")
            and not os.path.islink(cleaned)
        ):
            parent_resolved = self._dir_cache.get(parent_str)
            if parent_resolved is None:
                parent_resolved = os.path.realpath(parent_str)
                with self._lock:
                    self._dir_cache[parent_str] = parent_resolved
            resolved = os.path.join(parent_resolved, name)
        else:
            resolved = os.path.realpath(cleaned)
        cmp = resolved.lower() if _HOST_IS_NT else resolved
        if cmp.startswith(self._out_prefix_cmp):
            return None, resolved
        if cmp == self._root_cmp:
            return ("." if allow_root else None), resolved
        if not cmp.startswith(self._root_prefix_cmp):
            return None, resolved
        rel = resolved[len(self._root_prefix) :].replace("\\", "/")
        return (None if _is_always_ignored_relative(rel) else rel), resolved

    def _normalize(self, text: str, *, allow_root: bool) -> str | None:
        """Fast path-to-repo-relative normalization using cached parent resolutions."""
        rel, _resolved = self._normalize_with_resolved(text, allow_root=allow_root)
        return rel

    def _normalize_write_target(self, raw_path: Any) -> str | None:
        """Repo-relative path for a write/mutation under ``self.root``, or ``None``.

        Excludes only the runner's own caches and virtualenvs (``.workshop``,
        ``.pytest_cache``, ``.venv``, ``.toolroom``, and Python's own ``.pyc``
        writes under ``__pycache__``) plus ``self.out_dir``.
        """
        if not isinstance(raw_path, (str, bytes, os.PathLike)):
            return None
        text = os.fsdecode(raw_path)
        if not text or (text[0] == "<" and text[-1] == ">"):
            return None
        cleaned = _strip_windows_prefix(text)
        if not os.path.isabs(cleaned):
            cleaned = os.path.join(os.getcwd(), cleaned)
        parent_str, name = os.path.split(cleaned)
        if (
            ".." not in cleaned
            and name not in ("", ".", "..")
            and not os.path.islink(cleaned)
        ):
            parent_resolved = self._dir_cache.get(parent_str)
            if parent_resolved is None:
                parent_resolved = os.path.realpath(parent_str)
                with self._lock:
                    self._dir_cache[parent_str] = parent_resolved
            resolved = os.path.join(parent_resolved, name)
        else:
            resolved = os.path.realpath(cleaned)
        cmp = resolved.lower() if _HOST_IS_NT else resolved
        if cmp.startswith(self._out_prefix_cmp):
            return None
        if cmp == self._root_cmp:
            return "."
        if not cmp.startswith(self._root_prefix_cmp):
            return None
        rel = resolved[len(self._root_prefix) :].replace("\\", "/")
        if _is_allowed_write_relative(rel):
            return None
        return rel

    def _record_write(self, raw_path: Any) -> None:
        rel = self._normalize_write_target(raw_path)
        if rel is not None:
            with self._lock:
                self.writes.add(rel)

    def write_alive(self) -> None:
        """Record that this process loaded the observer hook at startup."""
        flag = os.path.join(self.out_dir, f"alive-{self.pid}-{self.ppid}.flag")
        try:
            with open(flag, "w", encoding="utf-8") as handle:
                handle.write("1")
        except OSError:
            pass

    def mark_forked(self) -> None:
        """Record that this process called ``os.fork`` (or ``os.forkpty``)."""
        prev_busy = getattr(_LOCAL, "busy", False)
        _LOCAL.busy = True
        try:
            with self._lock:
                self.forked = True
            flag = os.path.join(self.out_dir, f"forked-{os.getpid()}.flag")
            try:
                with open(flag, "w", encoding="utf-8") as handle:
                    handle.write("1")
            except OSError:
                pass
        finally:
            _LOCAL.busy = prev_busy

    def audit(self, event: str, args: tuple[Any, ...]) -> None:
        """`sys.addaudithook` callback recording reads, listings, forks, and spawns."""
        if getattr(_LOCAL, "busy", False):
            return
        _LOCAL.busy = True
        try:
            if event == "open":
                self._on_open(args)
            elif event == "livery.piece.begin":
                self._on_piece_begin(args)
            elif event == "livery.piece.end":
                self._on_piece_end()
            elif event == "livery.piece.read":
                self._on_piece_entry(args, self.pieces)
            elif event == "livery.piece.subtable":
                self._on_piece_entry(args, self._piece_subtables)
            elif event == "livery.piece.whole":
                self._on_piece_whole(args)
            elif event in ("os.listdir", "os.scandir"):
                self._on_listdir(args)
            elif event in (
                "os.mkdir",
                "os.rmdir",
                "os.remove",
                "os.truncate",
                "os.utime",
                "shutil.rmtree",
            ):
                if args:
                    self._record_write(args[0])
            elif event in ("os.rename", "os.replace"):
                if len(args) >= 1:
                    self._record_write(args[0])
                if len(args) >= 2:
                    self._record_write(args[1])
            elif event in ("os.symlink", "os.link"):
                if len(args) >= 2:
                    self._record_write(args[1])
            elif event == "subprocess.Popen":
                self._on_popen(args)
            elif event in ("os.fork", "os.forkpty"):
                self.mark_forked()
        finally:
            _LOCAL.busy = False

    def _record_file_stat(
        self,
        rel: str,
        resolved: str,
        *,
        may_write: bool,
        whole_file: bool,
    ) -> None:
        stat_pair: list[int] | None = None
        try:
            st = _ORIG_STAT(resolved)
        except OSError:
            st = None
        if st is not None:
            stat_pair = [st.st_size, st.st_mtime_ns]
        with self._lock:
            if whole_file:
                self.files.add(rel)
            else:
                self._piece_opened.add(rel)
            if stat_pair is not None:
                prev = self.file_stats.get(rel)
                if prev is None:
                    self.file_stats[rel] = stat_pair
                elif prev != stat_pair:
                    self.mutated_files.add(rel)
            if may_write and rel in self.file_stats:
                self.mutated_files.add(rel)

    def _on_piece_begin(self, args: tuple[Any, ...]) -> None:
        _LOCAL.piece_depth = int(getattr(_LOCAL, "piece_depth", 0)) + 1
        if not args or not isinstance(args[0], (str, bytes, os.PathLike)):
            return
        text = os.fsdecode(args[0])
        if not text:
            return
        rel, resolved = self._normalize_with_resolved(text, allow_root=False)
        if rel is not None:
            self._record_file_stat(rel, resolved, may_write=False, whole_file=False)

    def _on_piece_end(self) -> None:
        depth = int(getattr(_LOCAL, "piece_depth", 0))
        _LOCAL.piece_depth = depth - 1 if depth > 0 else 0

    def _on_piece_entry(
        self, args: tuple[Any, ...], target: set[tuple[str, str]]
    ) -> None:
        if len(args) < 2 or not isinstance(args[0], (str, bytes, os.PathLike)):
            return
        piece = args[1]
        if not isinstance(piece, str) or not piece:
            return
        text = os.fsdecode(args[0])
        if not text:
            return
        rel = self._normalize(text, allow_root=False)
        if rel is not None:
            with self._lock:
                target.add((rel, piece))

    def _on_piece_whole(self, args: tuple[Any, ...]) -> None:
        if not args or not isinstance(args[0], (str, bytes, os.PathLike)):
            return
        text = os.fsdecode(args[0])
        if not text:
            return
        rel = self._normalize(text, allow_root=False)
        if rel is not None:
            with self._lock:
                self._piece_whole.add(rel)

    def _on_open(self, args: tuple[Any, ...]) -> None:
        raw_path, mode = args[0], args[1]
        if not isinstance(raw_path, (str, bytes, os.PathLike)):
            return
        text = os.fsdecode(raw_path)
        if not text or (text[0] == "<" and text[-1] == ">"):
            return
        is_abs = os.path.isabs(text)
        write_only = False
        may_write = False
        if isinstance(mode, str) and mode:
            if mode[0] in ("w", "a", "x"):
                may_write = True
                write_only = "+" not in mode
            elif "+" in mode:
                may_write = True
        elif mode is None:
            # Raw os.open(..., dir_fd=...) fires with mode=None and a bare
            # relative entry name whose base directory is not in the audit args.
            if not is_abs:
                return
            flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
            if flags & (os.O_WRONLY | os.O_CREAT | os.O_TRUNC):
                may_write = True
                write_only = not (flags & os.O_RDWR)
            elif flags & os.O_RDWR:
                may_write = True
        if write_only:
            self._record_write(text)
            rel_w = self._normalize(text, allow_root=False)
            if rel_w is not None and rel_w in self.file_stats:
                with self._lock:
                    self.mutated_files.add(rel_w)
            return
        if may_write:
            self._record_write(text)
        if int(getattr(_LOCAL, "piece_depth", 0)) > 0 and not may_write:
            rel, resolved = self._normalize_with_resolved(text, allow_root=False)
            if rel is not None:
                self._record_file_stat(rel, resolved, may_write=False, whole_file=False)
            return
        key = text if is_abs else f"{os.getcwd()}\0{text}"
        if key in self._seen_open:
            if may_write:
                rel_rw = self._normalize(text, allow_root=False)
                if rel_rw is not None and rel_rw in self.file_stats:
                    with self._lock:
                        self.mutated_files.add(rel_rw)
            return
        if (
            os.path.basename(text) in _PYTEST_CONFIG_NAMES
            and _is_pytest_config_search()
        ):
            return
        with self._lock:
            self._seen_open.add(key)
        rel, resolved = self._normalize_with_resolved(text, allow_root=False)
        if rel is not None:
            self._record_file_stat(rel, resolved, may_write=may_write, whole_file=True)

    def _on_stat_miss(self, raw_path: Any) -> None:
        """Record a missing-path existence probe under ``self.root``."""
        if getattr(_LOCAL, "busy", False):
            return
        if not isinstance(raw_path, (str, bytes, os.PathLike)):
            return
        _LOCAL.busy = True
        try:
            text = os.fsdecode(raw_path)
            if not text:
                return
            key = text if os.path.isabs(text) else f"{os.getcwd()}\0{text}"
            if key in self._seen_absent or key in self._seen_outside:
                return
            if _is_framework_stat_probe():
                return
            rel = self._normalize(text, allow_root=False)
            with self._lock:
                if rel is None:
                    self._seen_outside.add(key)
                else:
                    self._seen_absent.add(key)
                    self.absent.add(rel)
        finally:
            _LOCAL.busy = False

    def _on_listdir(self, args: tuple[Any, ...]) -> None:
        raw_path = args[0] if args and args[0] is not None else os.getcwd()
        if not isinstance(raw_path, (str, bytes, os.PathLike)):
            return
        text = os.fsdecode(raw_path)
        if not text:
            return
        if _is_importlib_path_cache():
            return
        key = text if os.path.isabs(text) else f"{os.getcwd()}\0{text}"
        if key in self._seen_dir:
            return
        with self._lock:
            self._seen_dir.add(key)
        rel = self._normalize(text, allow_root=True)
        if rel is not None:
            with self._lock:
                self.dirs.add(rel)

    def _on_popen(self, args: tuple[Any, ...]) -> None:
        executable, argv, _cwd, env = args[0], args[1], args[2], args[3]
        cmd = ""
        if isinstance(executable, (str, bytes, os.PathLike)):
            cmd = os.fsdecode(executable)
        if not cmd and isinstance(argv, (list, tuple)) and argv:
            first = argv[0]
            if isinstance(first, (str, bytes, os.PathLike)):
                cmd = os.fsdecode(first)
        elif not cmd and isinstance(argv, str):
            stripped = argv.lstrip()
            if stripped.startswith('"'):
                end = stripped.find('"', 1)
                cmd = stripped[1:end] if end > 1 else stripped[1:]
            else:
                cmd = stripped.split(None, 1)[0] if stripped else ""
        if not cmd:
            return
        if _is_python_executable(cmd):
            if not _resolve_executable(cmd, _cwd, env):
                return
            lost = not _env_has_observer(env)
            with self._lock:
                self.spawned_python_children += 1
                if lost:
                    self.lost_child_hook = True
            return
        tool = os.path.basename(cmd).lower().removesuffix(".exe")
        resolved_cmd = _resolve_executable(cmd, _cwd, env)
        if not resolved_cmd:
            has_sep = os.path.sep in cmd or bool(
                os.path.altsep and os.path.altsep in cmd
            )
            if has_sep or not _resolve_executable(tool, _cwd, env):
                return
        with self._lock:
            self.native_tools.add(tool)
            if resolved_cmd:
                self.spawned_tools.add((tool, resolved_cmd))

    def flush(self) -> None:
        """Scan loaded modules and write this process's trace without metadata I/O."""
        _LOCAL.busy = True
        try:
            first_party_roots: set[str] = set()
            imported_tops: set[str] = set()
            external_files: set[str] = set()
            for mod_name, mod in list(sys.modules.items()):
                top = mod_name.split(".", 1)[0]
                mod_file = getattr(mod, "__file__", None)
                if isinstance(mod_file, str) and mod_file:
                    rel, resolved = self._normalize_with_resolved(
                        mod_file, allow_root=False
                    )
                    if rel is not None:
                        self.files.add(rel)
                        first_party_roots.add(top)
                        continue
                    external_files.add(resolved)
                imported_tops.add(top)
            for rel, sub in sorted(self._piece_subtables):
                if not any(
                    p_rel == rel and (p == sub or p.startswith(f"{sub}."))
                    for p_rel, p in self.pieces
                ):
                    self.pieces.add((rel, sub))
            files_with_pieces = {p_rel for p_rel, _ in self.pieces}
            for rel in self._piece_whole:
                self.files.add(rel)
            for rel in self._piece_opened:
                if rel not in files_with_pieces:
                    self.files.add(rel)
            payload = {
                "absent": sorted(self.absent),
                "dirs": sorted(self.dirs),
                "env-keys": sorted(self.env_keys),
                "external-module-files": sorted(external_files),
                "file-stats": dict(sorted(self.file_stats.items())),
                "files": sorted(self.files),
                "forked": self.forked,
                "imported-tops": sorted(imported_tops - first_party_roots),
                "lost-child-hook": self.lost_child_hook,
                "mutated-files": sorted(self.mutated_files),
                "native-tools": sorted(self.native_tools),
                "pid": self.pid,
                "pieces": [[rel, piece] for rel, piece in sorted(self.pieces)],
                "ppid": self.ppid,
                "spawned-python-children": self.spawned_python_children,
                "spawned-tools": [
                    [tool, path] for tool, path in sorted(self.spawned_tools)
                ],
                "writes": sorted(self.writes),
            }
            target = os.path.join(self.out_dir, f"proc-{self.pid}-{self.ppid}.json")
            tmp = os.path.join(self.out_dir, f".proc-{self.pid}-{self.ppid}.tmp")
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, sort_keys=True)
            os.replace(tmp, target)
        finally:
            _LOCAL.busy = False


def _install_stat_hooks(observers: Sequence[_ProcessObserver]) -> None:
    """Wrap ``os.stat``, ``os.lstat``, and ``os.path`` existence probes.

    On Windows, Python 3.12+ binds ``ntpath.{exists,lexists,isfile,isdir}`` to
    native ``nt._path_*`` C helpers that bypass ``os.stat`` and ``os.lstat``,
    so wrapping ``os.path`` probes captures ``Path.exists()``/``is_file()``/
    ``is_dir()`` misses uniformly across POSIX and Windows.
    """

    def missed(path: Any) -> None:
        for observer in observers:
            observer._on_stat_miss(path)

    orig_stat = _ORIG_STAT
    orig_lstat = _ORIG_LSTAT
    orig_exists = os.path.exists
    orig_lexists = os.path.lexists
    orig_isfile = os.path.isfile
    orig_isdir = os.path.isdir

    def _observed_stat(
        path: Any,
        *,
        dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> os.stat_result:
        try:
            return orig_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        except FileNotFoundError:
            if dir_fd is None:
                missed(path)
            raise

    def _observed_lstat(path: Any, *, dir_fd: int | None = None) -> os.stat_result:
        try:
            return orig_lstat(path, dir_fd=dir_fd)
        except FileNotFoundError:
            if dir_fd is None:
                missed(path)
            raise

    def _wrap_probe(fn: Any, *, check_exists: Any | None = None) -> Any:
        def _observed(path: Any) -> bool:
            found = bool(fn(path))
            if not found and (check_exists is None or not check_exists(path)):
                missed(path)
            return found

        _observed.__name__ = fn.__name__
        _observed.__doc__ = fn.__doc__
        return _observed

    _observed_stat.__name__ = orig_stat.__name__
    _observed_stat.__doc__ = orig_stat.__doc__
    _observed_lstat.__name__ = orig_lstat.__name__
    _observed_lstat.__doc__ = orig_lstat.__doc__
    os.__dict__["stat"] = _observed_stat
    os.__dict__["lstat"] = _observed_lstat
    os.path.__dict__["exists"] = _wrap_probe(orig_exists)
    os.path.__dict__["lexists"] = _wrap_probe(orig_lexists)
    os.path.__dict__["isfile"] = _wrap_probe(orig_isfile, check_exists=orig_exists)
    os.path.__dict__["isdir"] = _wrap_probe(orig_isdir, check_exists=orig_exists)


def _install_environ_hooks(
    observer: _ProcessObserver, declared_env: frozenset[str]
) -> None:
    """Wrap `os._Environ` lookups to record reads of declared `[tests] env` keys."""
    if not declared_env:
        return
    environ_cls = type(os.environ)
    orig_getitem = environ_cls.__getitem__
    orig_get = environ_cls.get
    orig_contains = environ_cls.__contains__
    by_lookup: dict[str, str] = (
        {name.upper(): name for name in declared_env}
        if _HOST_IS_NT
        else {name: name for name in declared_env}
    )

    def _record_key(key: object) -> None:
        if getattr(_LOCAL, "busy", False):
            return
        if isinstance(key, str):
            probe = key.upper() if _HOST_IS_NT else key
        elif isinstance(key, bytes):
            decoded = key.decode("utf-8", errors="surrogateescape")
            probe = decoded.upper() if _HOST_IS_NT else decoded
        else:
            return
        canonical = by_lookup.get(probe)
        if canonical is not None:
            with observer._lock:
                observer.env_keys.add(canonical)

    def _observed_getitem(self: Any, key: Any) -> Any:
        _record_key(key)
        return orig_getitem(self, key)

    def _observed_get(self: Any, key: Any, default: Any = None) -> Any:
        _record_key(key)
        return orig_get(self, key, default)

    def _observed_contains(self: Any, key: object) -> bool:
        _record_key(key)
        return orig_contains(self, key)

    _observed_getitem.__name__ = orig_getitem.__name__
    _observed_get.__name__ = orig_get.__name__
    _observed_contains.__name__ = orig_contains.__name__
    for attr_name, hook_fn in (
        ("__getitem__", _observed_getitem),
        ("get", _observed_get),
        ("__contains__", _observed_contains),
    ):
        setattr(environ_cls, attr_name, hook_fn)


def _read_configs(path: str) -> list[dict[str, Any]]:
    """The configuration at *path*, then that of each run around it.

    A test that starts a run of its own gives the children a
    configuration for that run, and `outer` in it names the test's own.
    Empty when the one at *path* cannot arm an observer.
    """
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    while path and path not in seen:
        seen.add(path)
        try:
            with open(path, encoding="utf-8") as handle:
                config = json.load(handle)
        except (OSError, ValueError):
            break
        if (
            not isinstance(config, dict)
            or not isinstance(config.get("root"), str)
            or not isinstance(config.get("out"), str)
            or not os.path.isdir(config["out"])
        ):
            break
        found.append(config)
        outer = config.get("outer")
        path = outer if isinstance(outer, str) else ""
    return found


def _strings(value: object) -> list[str]:
    """The non-empty strings of *value* when it is a list; empty otherwise."""
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, str) and entry]


def start() -> bool:
    """Arm the observer for this process when `OBSERVER_VARIABLE` is set.

    A process inside a run that a test started reports to both: to its own
    run, and to the test, whose reads include everything it starts.
    """
    global _ACTIVE
    if _ACTIVE:
        return False
    configs = _read_configs(os.environ.get(OBSERVER_VARIABLE, "").strip())
    if not configs:
        return False
    observers = [_ProcessObserver(config["root"], config["out"]) for config in configs]
    if allowed := _strings(configs[0].get("allowed_repo_prefixes")):
        _prune_sys_path(observers[0]._root_cmp, observers[0]._root_prefix_cmp, allowed)
    _ACTIVE = True
    # Registered first, so it runs last. The interpreter's last act is to
    # search everything still loaded for cycles to free, which takes tenths of
    # a second in a pytest process, and the process is about to give it all back.
    atexit.register(gc.freeze)
    for observer in observers:
        observer.write_alive()
    _install_stat_hooks(observers)
    for observer, config in zip(observers, configs, strict=True):
        if hasattr(os, "register_at_fork"):
            os.register_at_fork(before=observer.mark_forked)
        _install_environ_hooks(
            observer, frozenset(_strings(config.get("declared_env")))
        )
        sys.addaudithook(observer.audit)
        atexit.register(observer.flush)
    return True


class RawReads:
    """Collected reads across a test item's process tree, ready for `ItemReadSet`."""

    __slots__ = (
        "absent",
        "dirs",
        "dists",
        "env_keys",
        "files",
        "native_tools",
        "pieces",
        "spawned_tools",
        "unrecorded",
        "writes",
    )

    def __init__(
        self,
        *,
        files: dict[str, str],
        absent: tuple[str, ...],
        dirs: dict[str, str],
        dists: dict[str, str],
        native_tools: tuple[str, ...],
        unrecorded: bool,
        pieces: dict[tuple[str, str], str] | None = None,
        writes: tuple[str, ...] = (),
        env_keys: tuple[str, ...] = (),
        spawned_tools: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self.files = files
        self.absent = absent
        self.dirs = dirs
        self.dists = dists
        self.native_tools = native_tools
        self.unrecorded = unrecorded
        self.pieces: dict[tuple[str, str], str] = {} if pieces is None else pieces
        self.writes = writes
        self.env_keys = env_keys
        self.spawned_tools = spawned_tools


def _parse_requirement_name(requirement: str) -> str:
    """Normalized distribution name from a ``Requires-Dist`` string, or ``""``."""
    head, sep, marker = requirement.partition(";")
    if sep and ("extra ==" in marker or "extra==" in marker):
        return ""
    name = head.strip().split("[", 1)[0]
    for stop in (" ", "\t", "<", ">", "=", "!", "~", "@", ","):
        name = name.split(stop, 1)[0]
    return name.lower().replace("_", "-")


def _expand_dist_closure(
    initial: dict[str, str],
    graph: dict[str, tuple[str, tuple[str, ...]]],
) -> dict[str, str]:
    """Return *initial* plus every installed transitive dependency in *graph*."""
    resolved = dict(initial)
    frontier = list(initial)
    while frontier:
        current = frontier.pop()
        entry = graph.get(current)
        if entry is None:
            continue
        for dep in entry[1]:
            if dep in resolved:
                continue
            dep_entry = graph.get(dep)
            if dep_entry is not None:
                resolved[dep] = dep_entry[0]
                frontier.append(dep)
    return resolved


def _installed() -> _Installed:
    """What is installed, read once however many threads ask."""
    global _INSTALLED
    with _INSTALLED_LOCK:
        if _INSTALLED is None:
            _INSTALLED = _read_installed()
        return _INSTALLED


def _read_installed() -> _Installed:
    """Read every installed distribution's records, each record once.

    An environment holds tens of thousands of files in a few thousand
    directories, so each directory is resolved once and no file is asked
    whether it exists: a listed file that is missing is never looked up.
    """
    import importlib.metadata

    tops: dict[str, dict[str, str]] = {}
    graph: dict[str, tuple[str, tuple[str, ...]]] = {}
    by_file: dict[str, tuple[str, str]] = {}
    for dist in importlib.metadata.distributions():
        name = dist.name
        if not name:
            continue
        norm = name.lower().replace("_", "-")
        version = dist.version
        listed = _listed_files(dist)
        for top in _top_names(dist, listed):
            tops.setdefault(top, {}).setdefault(norm, version)
        requires = {
            dep
            for raw in (dist.requires or ())
            if (dep := _parse_requirement_name(raw)) and dep != norm
        }
        graph[norm] = (version, tuple(sorted(requires)))
        for raw in _installed_files(dist, listed):
            key = raw.lower() if _HOST_IS_NT else raw
            by_file.setdefault(key, (norm, version))
    return _Installed(
        by_top={top: tuple(pairs.items()) for top, pairs in tops.items()},
        graph=graph,
        by_file=by_file,
    )


def _listed_files(dist: importlib.metadata.Distribution) -> list[str] | None:
    """The files *dist*'s ``RECORD`` lists, as it spells them; None without one."""
    import csv

    record = dist.read_text("RECORD")
    if record is None:
        return None
    return [row[0] for row in csv.reader(record.splitlines()) if row]


def _top_names(
    dist: importlib.metadata.Distribution, listed: list[str] | None
) -> set[str]:
    """The names *dist* lets a program import: declared, or taken from its files.

    `importlib.metadata.packages_distributions` answers the same, and asks the
    disk about every file of every distribution to do so.
    """
    import inspect

    declared = dist.read_text("top_level.txt")
    if declared:
        return set(declared.split())
    names = listed if listed is not None else [str(name) for name in dist.files or ()]
    found: set[str] = set()
    for name in names:
        top, folder, _ = name.replace("\\", "/").partition("/")
        found.add(top if folder else inspect.getmodulename(top) or top)
    return {name for name in found if "." not in name}


def _installed_files(
    dist: importlib.metadata.Distribution, listed: list[str] | None
) -> Iterator[str]:
    """Each file of *dist*, as the absolute path its directory resolves to.

    *listed* is what its ``RECORD`` lists, and None when it has none.

    An installer that links each file into the environment instead of
    copying it makes the file itself a link, so then each file is
    resolved on its own.
    """
    if listed is None:
        for entry in dist.files or ():
            yield os.path.realpath(str(dist.locate_file(entry)))
        return
    base = str(dist.locate_file(""))
    # A script the installer writes is never a link, so the metadata file,
    # which comes from the wheel as the modules do, answers for them all.
    linked = any(
        os.path.islink(os.path.join(base, name))
        for name in listed
        if name.endswith(".dist-info/METADATA")
    )
    folders: dict[str, str] = {}
    for name in listed:
        head, tail = os.path.split(name)
        folder = folders.get(head)
        if folder is None:
            folder = folders[head] = os.path.realpath(os.path.join(base, head))
        path = os.path.join(folder, tail)
        yield os.path.realpath(path) if linked else path


def _lookup_external_dist(
    path: str, by_file: dict[str, tuple[str, str]]
) -> tuple[str, str] | None:
    """Resolve an external module file path via *by_file* (handling ``.pyc`` too)."""
    norm = os.path.realpath(path)
    key = norm.lower() if _HOST_IS_NT else norm
    hit = by_file.get(key)
    if hit is not None:
        return hit
    parent, filename = os.path.split(norm)
    if os.path.basename(parent) == "__pycache__" and filename.endswith(".pyc"):
        stem = filename.split(".", 1)[0]
        source = os.path.join(os.path.dirname(parent), f"{stem}.py")
        src_key = source.lower() if _HOST_IS_NT else source
        return by_file.get(src_key)
    return None


def _dir_digest(
    root: Path,
    relative: str,
    *,
    tracked: Collection[str] | None = None,
) -> str:
    """Delegate directory-listing digests to `livery.workshop.dir_listing_digest`."""
    from livery.workshop import dir_listing_digest

    return dir_listing_digest(root, relative, tracked=tracked)


def _normalize_relpath(raw: str) -> str:
    """Normalise a relative path without stripping leading dots from dotfiles."""
    norm = raw.replace("\\", "/")
    while norm.startswith(("./", "/")):
        norm = norm[2:] if norm.startswith("./") else norm[1:]
    return "" if norm == "." else norm


def collect_raw_reads(
    out_dir: Path,
    root: Path,
    item: str,
    *,
    digesters: Mapping[str, PieceDigester] | None = None,
) -> RawReads:
    """Merge every process trace in *out_dir* into one `RawReads` for *item*."""
    import hashlib

    from livery.workshop import (
        digest_piece,
        tracked_repo_paths,
        workspace_piece_digesters,
    )

    procs: list[dict[str, Any]] = []
    alive_pids: set[int] = set()
    proc_pids: set[int] = set()
    corrupt_trace = False
    for flag in sorted(out_dir.glob("alive-*-*.flag"), key=lambda p: p.as_posix()):
        parts = flag.stem.split("-")
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            alive_pids.add(int(parts[1]))
    for trace in sorted(out_dir.glob("proc-*-*.json"), key=lambda p: p.as_posix()):
        try:
            data = json.loads(trace.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            corrupt_trace = True
            continue
        if isinstance(data, dict):
            procs.append(data)
            pid = int(data.get("pid", 0))
            if pid:
                proc_pids.add(pid)
        else:
            corrupt_trace = True

    all_files: set[str] = set()
    all_absent: set[str] = set()
    all_dirs: set[str] = set()
    all_pieces: set[tuple[str, str]] = set()
    all_dists: dict[str, str] = {}
    all_tops: set[str] = set()
    all_external_files: set[str] = set()
    all_tools: set[str] = set()
    all_spawned_tools: set[tuple[str, str]] = set()
    all_env_keys: set[str] = set()
    all_mutated: set[str] = set()
    all_writes: set[str] = set()
    recorded_stats: dict[str, tuple[int, int]] = {}
    unrecorded = (not procs) or corrupt_trace or any(out_dir.glob("forked*.flag"))
    total_spawned = 0
    for proc in procs:
        all_files.update(str(p) for p in proc.get("files", ()))
        all_absent.update(str(p) for p in proc.get("absent", ()))
        all_dirs.update(str(d) for d in proc.get("dirs", ()))
        raw_pieces = proc.get("pieces")
        if isinstance(raw_pieces, list):
            for entry in raw_pieces:
                if (
                    isinstance(entry, list)
                    and len(entry) == 2
                    and isinstance(entry[0], str)
                    and isinstance(entry[1], str)
                ):
                    all_pieces.add((entry[0], entry[1]))
        raw_tops = proc.get("imported-tops")
        if isinstance(raw_tops, list):
            all_tops.update(str(t) for t in raw_tops)
        raw_ext = proc.get("external-module-files")
        if isinstance(raw_ext, list):
            all_external_files.update(str(p) for p in raw_ext)
        raw_mut = proc.get("mutated-files")
        if isinstance(raw_mut, list):
            all_mutated.update(str(p) for p in raw_mut)
        raw_writes = proc.get("writes")
        if isinstance(raw_writes, list):
            all_writes.update(str(p) for p in raw_writes)
        raw_stats = proc.get("file-stats")
        if isinstance(raw_stats, dict):
            for rel_key, raw_pair in raw_stats.items():
                if (
                    isinstance(raw_pair, list)
                    and len(raw_pair) == 2
                    and isinstance(raw_pair[0], int)
                    and isinstance(raw_pair[1], int)
                ):
                    pair = (raw_pair[0], raw_pair[1])
                    key_str = str(rel_key)
                    prev = recorded_stats.get(key_str)
                    if prev is None:
                        recorded_stats[key_str] = pair
                    elif prev != pair:
                        all_mutated.add(key_str)
        all_tools.update(str(t) for t in proc.get("native-tools", ()))
        raw_env_keys = proc.get("env-keys")
        if isinstance(raw_env_keys, list):
            all_env_keys.update(k for k in raw_env_keys if isinstance(k, str))
        raw_spawned = proc.get("spawned-tools")
        if isinstance(raw_spawned, list):
            for entry in raw_spawned:
                if (
                    isinstance(entry, list)
                    and len(entry) == 2
                    and isinstance(entry[0], str)
                    and isinstance(entry[1], str)
                ):
                    all_spawned_tools.add((entry[0], entry[1]))
        if proc.get("lost-child-hook") or proc.get("forked"):
            unrecorded = True
        total_spawned += int(proc.get("spawned-python-children", 0))

    if all_external_files:
        by_file = _installed().by_file
        for ext_file in sorted(all_external_files):
            hit = _lookup_external_dist(ext_file, by_file)
            if hit is not None:
                all_dists.setdefault(hit[0], hit[1])
    if all_tops:
        by_top = _installed().by_top
        for top in sorted(all_tops):
            for norm, ver in by_top.get(top, ()):
                all_dists.setdefault(norm, ver)
    if all_dists:
        all_dists = _expand_dist_closure(all_dists, _installed().graph)

    # Every process that started (alive flag) must also have flushed a proc
    # trace, and every spawned Python child must have completed and flushed.
    if alive_pids - proc_pids:
        unrecorded = True
    if total_spawned > 0 and len(proc_pids) < 1 + total_spawned:
        unrecorded = True

    tracked_files, tracked_dirs = tracked_repo_paths(root)
    norm_item = _normalize_relpath(item)
    all_files.add(norm_item)

    if any(
        rel == norm_item or rel in tracked_files or not _is_ignored_relative(rel)
        for rel in all_mutated
    ):
        unrecorded = True

    present_files: dict[str, str] = {}
    absent_files: set[str] = set()
    for rel in sorted(all_files):
        if rel != norm_item and rel not in tracked_files and _is_ignored_relative(rel):
            continue
        full = root / rel
        if full.is_file():
            try:
                st = full.stat()
                content = full.read_bytes()
            except OSError:
                unrecorded = True
                continue
            expected_stat = recorded_stats.get(rel)
            if (
                expected_stat is not None
                and (st.st_size, st.st_mtime_ns) != expected_stat
            ):
                unrecorded = True
            present_files[rel] = hashlib.sha256(content).hexdigest()
        elif not full.exists():
            if rel in recorded_stats:
                unrecorded = True
            else:
                absent_files.add(rel)

    piece_digests: dict[tuple[str, str], str] = {}
    if all_pieces:
        resolved_digesters = (
            workspace_piece_digesters(root) if digesters is None else digesters
        )
        checked_piece_stats: set[str] = set()
        for rel, piece_name in sorted(all_pieces):
            if rel in present_files or rel in absent_files:
                continue
            if rel not in tracked_files and _is_ignored_relative(rel):
                continue
            digested = digest_piece(root, rel, piece_name, digesters=resolved_digesters)
            if digested == "unreadable":
                unrecorded = True
                continue
            if digested == "missing":
                if rel in recorded_stats:
                    unrecorded = True
                else:
                    absent_files.add(rel)
                continue
            if rel not in checked_piece_stats:
                checked_piece_stats.add(rel)
                expected_stat = recorded_stats.get(rel)
                if expected_stat is not None:
                    st = (root / rel).stat()
                    if (st.st_size, st.st_mtime_ns) != expected_stat:
                        unrecorded = True
            piece_digests[(rel, piece_name)] = digested

    for rel in sorted(all_absent):
        if rel in present_files:
            continue
        if rel not in tracked_files and _is_ignored_relative(rel):
            continue
        if not (root / rel).exists():
            absent_files.add(rel)

    dir_digests = {
        rel: _dir_digest(root, rel, tracked=tracked_files)
        for rel in sorted(all_dirs)
        if rel == "." or rel in tracked_dirs or not _is_ignored_relative(rel)
    }
    return RawReads(
        files=present_files,
        absent=tuple(sorted(absent_files)),
        dirs=dir_digests,
        dists=dict(sorted(all_dists.items())),
        native_tools=tuple(sorted(all_tools)),
        unrecorded=unrecorded,
        pieces=piece_digests,
        writes=tuple(sorted(all_writes)),
        env_keys=tuple(sorted(all_env_keys)),
        spawned_tools=tuple(sorted(all_spawned_tools)),
    )
