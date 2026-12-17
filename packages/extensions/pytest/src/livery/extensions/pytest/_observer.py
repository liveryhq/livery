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
import json
import os
import sys
import threading

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path, PureWindowsPath
    from types import FrameType
    from typing import Any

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
        or name.endswith("_cache")
        or name == ".coverage"
        or name.startswith(".coverage.")
        or name.startswith("fm-profile")
    )


#: Config filenames that pytest's own upward discovery probes before tests run.
_PYTEST_CONFIG_NAMES: frozenset[str] = frozenset(
    {"pyproject.toml", "pytest.toml", "pytest.ini", "setup.cfg", "tox.ini"}
)

#: Host platform captured at import time so monkeypatching ``os.name`` in a
#: test cannot redirect audit-hook path construction to the wrong OS flavor.
_HOST_IS_NT = os.name == "nt"

_LOCAL = threading.local()
_ACTIVE = False
_DIST_CACHE: dict[str, tuple[tuple[str, str], ...]] | None = None
_DIST_GRAPH: dict[str, tuple[str, tuple[str, ...]]] | None = None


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
            return not rest or all(part.isdigit() for part in rest.split("."))
    return False


def _is_python_executable(cmd: str) -> bool:
    """Whether *cmd* names a Python interpreter executable."""
    if _matches_python_basename(os.path.basename(cmd)):
        return True
    try:
        return os.path.samefile(cmd, sys.executable)
    except OSError:
        return False


def _executable_exists(cmd: str) -> bool:
    """Whether *cmd* resolves to an existing executable on disk or PATH."""
    if os.path.sep in cmd or (os.path.altsep and os.path.altsep in cmd):
        return os.path.isfile(cmd)
    import shutil

    return shutil.which(cmd) is not None


def _env_has_observer(env: Any) -> bool:
    """Whether a subprocess *env* mapping preserves `OBSERVER_VARIABLE`."""
    if not isinstance(env, dict):
        return True
    for key, value in env.items():
        name = os.fsdecode(key) if isinstance(key, (str, bytes)) else str(key)
        if name.upper() == OBSERVER_VARIABLE:
            return bool(value)
    return False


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
        self.pid = os.getpid()
        self.ppid = os.getppid()
        self.files: set[str] = set()
        self.dirs: set[str] = set()
        self.native_tools: set[str] = set()
        self.spawned_python_children = 0
        self.lost_child_hook = False
        self._seen_open: set[str] = set()
        self._seen_dir: set[str] = set()
        self._dir_cache: dict[str, str] = {}
        self._lock = threading.Lock()

    def _normalize(self, text: str, *, allow_root: bool) -> str | None:
        """Fast path-to-repo-relative normalization using cached parent resolutions."""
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
        if cmp == self._root_cmp:
            return "." if allow_root else None
        if not cmp.startswith(self._root_prefix_cmp):
            return None
        rel = resolved[len(self._root_prefix) :].replace("\\", "/")
        return None if _is_ignored_relative(rel) else rel

    def write_alive(self) -> None:
        """Record that this process loaded the observer hook at startup."""
        flag = os.path.join(self.out_dir, f"alive-{self.pid}-{self.ppid}.flag")
        try:
            with open(flag, "w", encoding="utf-8") as handle:
                handle.write("1")
        except OSError:
            pass

    def audit(self, event: str, args: tuple[Any, ...]) -> None:
        """`sys.addaudithook` callback recording reads, listings, and spawns."""
        if getattr(_LOCAL, "busy", False):
            return
        _LOCAL.busy = True
        try:
            if event == "open":
                self._on_open(args)
            elif event in ("os.listdir", "os.scandir"):
                self._on_listdir(args)
            elif event == "subprocess.Popen":
                self._on_popen(args)
        finally:
            _LOCAL.busy = False

    def _on_open(self, args: tuple[Any, ...]) -> None:
        raw_path, mode = args[0], args[1]
        if not isinstance(raw_path, (str, bytes, os.PathLike)):
            return
        if (
            isinstance(mode, str)
            and mode
            and mode[0] in ("w", "a", "x")
            and "+" not in mode
        ):
            return
        text = os.fsdecode(raw_path)
        if not text or (text[0] == "<" and text[-1] == ">"):
            return
        is_abs = os.path.isabs(text)
        if mode is None:
            # Raw os.open(..., dir_fd=...) fires with mode=None and a bare
            # relative entry name whose base directory is not in the audit args.
            if not is_abs:
                return
            flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
            if flags & (os.O_WRONLY | os.O_CREAT | os.O_TRUNC) and not (
                flags & os.O_RDWR
            ):
                return
        key = text if is_abs else f"{os.getcwd()}\0{text}"
        if key in self._seen_open:
            return
        if (
            os.path.basename(text) in _PYTEST_CONFIG_NAMES
            and _is_pytest_config_search()
        ):
            return
        with self._lock:
            self._seen_open.add(key)
        rel = self._normalize(text, allow_root=False)
        if rel is not None:
            with self._lock:
                self.files.add(rel)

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
            if not _executable_exists(cmd):
                return
            lost = not _env_has_observer(env)
            with self._lock:
                self.spawned_python_children += 1
                if lost:
                    self.lost_child_hook = True
            return
        tool = os.path.basename(cmd).lower().removesuffix(".exe")
        with self._lock:
            self.native_tools.add(tool)

    def flush(self) -> None:
        """Scan loaded modules and write this process's trace without metadata I/O."""
        _LOCAL.busy = True
        try:
            first_party_roots: set[str] = set()
            imported_tops: set[str] = set()
            for mod_name, mod in list(sys.modules.items()):
                top = mod_name.split(".", 1)[0]
                mod_file = getattr(mod, "__file__", None)
                if isinstance(mod_file, str) and mod_file:
                    rel = self._normalize(mod_file, allow_root=False)
                    if rel is not None:
                        self.files.add(rel)
                        first_party_roots.add(top)
                        continue
                imported_tops.add(top)
            payload = {
                "dirs": sorted(self.dirs),
                "files": sorted(self.files),
                "imported-tops": sorted(imported_tops - first_party_roots),
                "lost-child-hook": self.lost_child_hook,
                "native-tools": sorted(self.native_tools),
                "pid": self.pid,
                "ppid": self.ppid,
                "spawned-python-children": self.spawned_python_children,
            }
            target = os.path.join(self.out_dir, f"proc-{self.pid}-{self.ppid}.json")
            tmp = os.path.join(self.out_dir, f".proc-{self.pid}-{self.ppid}.tmp")
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, sort_keys=True)
            os.replace(tmp, target)
        finally:
            _LOCAL.busy = False


def start() -> bool:
    """Arm the observer for this process when `OBSERVER_VARIABLE` is set."""
    global _ACTIVE
    if _ACTIVE:
        return False
    config_path = os.environ.get(OBSERVER_VARIABLE, "").strip()
    if not config_path:
        return False
    try:
        with open(config_path, encoding="utf-8") as handle:
            config = json.load(handle)
    except (OSError, ValueError):
        return False
    if not isinstance(config, dict):
        return False
    root_raw = config.get("root")
    out_raw = config.get("out")
    if not isinstance(root_raw, str) or not isinstance(out_raw, str):
        return False
    if not os.path.isdir(out_raw):
        return False
    observer = _ProcessObserver(root_raw, out_raw)
    _ACTIVE = True
    observer.write_alive()
    sys.addaudithook(observer.audit)
    atexit.register(observer.flush)
    return True


class RawReads:
    """Collected reads across a test item's process tree, ready for `ItemReadSet`."""

    __slots__ = ("absent", "dirs", "dists", "files", "native_tools", "unrecorded")

    def __init__(
        self,
        *,
        files: dict[str, str],
        absent: tuple[str, ...],
        dirs: dict[str, str],
        dists: dict[str, str],
        native_tools: tuple[str, ...],
        unrecorded: bool,
    ) -> None:
        self.files = files
        self.absent = absent
        self.dirs = dirs
        self.dists = dists
        self.native_tools = native_tools
        self.unrecorded = unrecorded


def _dist_versions_by_top() -> dict[str, tuple[tuple[str, str], ...]]:
    """Cached map from top-level import name to ``(norm_dist, version)`` pairs."""
    global _DIST_CACHE
    if _DIST_CACHE is not None:
        return _DIST_CACHE
    import importlib.metadata

    versions: dict[str, str] = {}
    resolved: dict[str, tuple[tuple[str, str], ...]] = {}
    for top, dist_names in importlib.metadata.packages_distributions().items():
        pairs: list[tuple[str, str]] = []
        seen: set[str] = set()
        for dist_name in dist_names:
            norm = dist_name.lower().replace("_", "-")
            if norm in seen:
                continue
            seen.add(norm)
            ver = versions.get(dist_name)
            if ver is None:
                try:
                    ver = importlib.metadata.version(dist_name)
                except importlib.metadata.PackageNotFoundError:
                    ver = None
                else:
                    versions[dist_name] = ver
            if ver is not None:
                pairs.append((norm, ver))
        if pairs:
            resolved[top] = tuple(pairs)
    _DIST_CACHE = resolved
    return resolved


def _parse_requirement_name(requirement: str) -> str:
    """Normalized distribution name from a ``Requires-Dist`` string, or ``""``."""
    head, sep, marker = requirement.partition(";")
    if sep and ("extra ==" in marker or "extra==" in marker):
        return ""
    name = head.strip().split("[", 1)[0]
    for stop in (" ", "\t", "<", ">", "=", "!", "~", "@", ","):
        name = name.split(stop, 1)[0]
    return name.lower().replace("_", "-")


def _dist_dependency_graph() -> dict[str, tuple[str, tuple[str, ...]]]:
    """Cached map ``norm_dist -> (version, (direct_dep_norms...))``."""
    global _DIST_GRAPH
    if _DIST_GRAPH is not None:
        return _DIST_GRAPH
    import importlib.metadata

    graph: dict[str, tuple[str, tuple[str, ...]]] = {}
    for dist in importlib.metadata.distributions():
        name = dist.name
        if not name:
            continue
        norm = name.lower().replace("_", "-")
        reqs = tuple(
            sorted(
                {
                    dep
                    for raw in (dist.requires or ())
                    if (dep := _parse_requirement_name(raw)) and dep != norm
                }
            )
        )
        graph[norm] = (dist.version, reqs)
    _DIST_GRAPH = graph
    return graph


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


def _dir_digest(root: Path, relative: str) -> str:
    import hashlib

    target = root if relative in ("", ".") else root / relative
    if not target.is_dir():
        return "missing"
    names = sorted(
        entry.name for entry in target.iterdir() if not _is_ignored_entry(entry.name)
    )
    return hashlib.sha256("\n".join(names).encode("utf-8")).hexdigest()


def _normalize_relpath(raw: str) -> str:
    """Normalise a relative path without stripping leading dots from dotfiles."""
    norm = raw.replace("\\", "/")
    while norm.startswith(("./", "/")):
        norm = norm[2:] if norm.startswith("./") else norm[1:]
    return "" if norm == "." else norm


def collect_raw_reads(out_dir: Path, root: Path, item: str) -> RawReads:
    """Merge every process trace in *out_dir* into one `RawReads` for *item*."""
    import hashlib

    procs: list[dict[str, Any]] = []
    alive_pids: set[int] = set()
    for flag in sorted(out_dir.glob("alive-*-*.flag")):
        parts = flag.stem.split("-")
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            alive_pids.add(int(parts[1]))
    for trace in sorted(out_dir.glob("proc-*-*.json")):
        try:
            data = json.loads(trace.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            procs.append(data)
            pid = int(data.get("pid", 0))
            if pid:
                alive_pids.add(pid)

    all_files: set[str] = set()
    all_dirs: set[str] = set()
    all_dists: dict[str, str] = {}
    all_tops: set[str] = set()
    all_tools: set[str] = set()
    unrecorded = not procs
    total_spawned = 0
    for proc in procs:
        all_files.update(str(p) for p in proc.get("files", ()))
        all_dirs.update(str(d) for d in proc.get("dirs", ()))
        raw_tops = proc.get("imported-tops")
        if isinstance(raw_tops, list):
            all_tops.update(str(t) for t in raw_tops)
        all_tools.update(str(t) for t in proc.get("native-tools", ()))
        if proc.get("lost-child-hook"):
            unrecorded = True
        total_spawned += int(proc.get("spawned-python-children", 0))
    if all_tops:
        by_top = _dist_versions_by_top()
        for top in sorted(all_tops):
            for norm, ver in by_top.get(top, ()):
                all_dists.setdefault(norm, ver)
        if all_dists:
            all_dists = _expand_dist_closure(all_dists, _dist_dependency_graph())
    # Every spawned Python child must register in out_dir (counting by distinct
    # alive PIDs rather than direct PPID so Windows venv launcher shims do not
    # break the parent-child link).
    if total_spawned > 0 and len(alive_pids) < 1 + total_spawned:
        unrecorded = True

    norm_item = _normalize_relpath(item)
    all_files.add(norm_item)

    present_files: dict[str, str] = {}
    absent_files: list[str] = []
    for rel in sorted(all_files):
        full = root / rel
        if full.is_file():
            present_files[rel] = hashlib.sha256(full.read_bytes()).hexdigest()
        elif not full.exists():
            absent_files.append(rel)

    dir_digests = {rel: _dir_digest(root, rel) for rel in sorted(all_dirs)}
    return RawReads(
        files=present_files,
        absent=tuple(absent_files),
        dirs=dir_digests,
        dists=dict(sorted(all_dists.items())),
        native_tools=tuple(sorted(all_tools)),
        unrecorded=unrecorded,
    )
