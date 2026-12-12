"""Detached process lifecycle, stripped runner environment, and safe tree removal."""

from __future__ import annotations

import contextlib
import errno
import getpass
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import livery.footman as footman
from livery.footman import fail
from livery.lodge._paths import CACHES, Lodge, cache_dir

#: Windows process killer binary name.
TASKKILL = "taskkill"

#: Checkout-specific variables never inherited by background daemons.
_CHECKOUT_VARIABLES: frozenset[str] = frozenset(
    {"VIRTUAL_ENV", "UV_RUN_RECURSION_DEPTH"}
)

#: Exact environment variable names stripped from lodge daemons and runners
#: so a lodge CI job can never inherit production tokens or cloud credentials.
_SENSITIVE_EXACT: frozenset[str] = frozenset(
    {
        "FORGE_ADMIN_TOKEN",
        "FORGE_TOKEN",
        "GH_TOKEN",
        "GITEA_TOKEN",
        "GITEA_URL",
        "GITHUB_TOKEN",
        "GITLAB_TOKEN",
        "GITLAB_URL",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "UV_PUBLISH_TOKEN",
    }
)

#: Environment variable prefixes stripped from lodge daemons and runners.
_SENSITIVE_PREFIXES: tuple[str, ...] = (
    "AWS_",
    "CLOUDFLARE_",
    "FORGE_ADMIN_TOKEN__",
    "FORGE_TOKEN__",
    "GCP_",
    "PYPI_",
    "TWINE_",
)


def _is_sensitive_var(key: str) -> bool:
    upper = key.upper()
    if upper in _SENSITIVE_EXACT:
        return True
    return any(upper.startswith(prefix) for prefix in _SENSITIVE_PREFIXES)


def _windows_git_bash_dirs(path_value: str) -> list[str]:
    r"""Return Git for Windows ``bin`` and ``usr/bin`` directories when installed.

    Windows machines with WSL have ``C:\\Windows\\System32\\bash.exe`` on ``PATH``,
    which launches Linux WSL (dropping Windows CI variables like ``RUNNER_TEMP``)
    when a runner executes ``bash setup.sh``. Prepending Git for Windows'
    MSYS2 ``bin`` and ``usr/bin`` ensures ``bash`` and ``sh`` resolve to native
    Git Bash with full Windows environment inheritance.
    """
    git_exe = shutil.which("git", path=path_value or None)
    if not git_exe:
        return []
    git_root = Path(git_exe).resolve().parent.parent
    return [
        str(candidate)
        for candidate in (git_root / "bin", git_root / "usr" / "bin")
        if candidate.is_dir()
    ]


def daemon_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """Return a clean daemon environment stripped of checkout venvs and cloud tokens.

    Removes checkout-bound venv variables (``VIRTUAL_ENV``,
    ``UV_RUN_RECURSION_DEPTH``, and the venv's bin directory on ``PATH``) as
    well as user cloud, PyPI, and external forge tokens so lodge runners can
    never touch production services. On Windows, prepends Git for Windows'
    ``bin`` and ``usr/bin`` directories to ``PATH`` ahead of ``System32`` so
    ``bash``/``sh`` resolve to Git Bash rather than WSL.
    """
    cleaned = {
        key: value
        for key, value in environ.items()
        if key not in _CHECKOUT_VARIABLES and not _is_sensitive_var(key)
    }
    venv = environ.get("VIRTUAL_ENV", "")
    path_key = next((k for k in cleaned if k.upper() == "PATH"), "PATH")
    if venv and cleaned.get(path_key):
        own = {str(Path(venv) / "bin"), str(Path(venv) / "Scripts")}
        cleaned[path_key] = os.pathsep.join(
            entry for entry in cleaned[path_key].split(os.pathsep) if entry not in own
        )
    if sys.platform == "win32":
        current_path = cleaned.get(path_key, "")
        git_dirs = _windows_git_bash_dirs(current_path)
        if git_dirs:
            existing = [entry for entry in current_path.split(os.pathsep) if entry]
            lowered = {entry.lower() for entry in git_dirs}
            rest = [entry for entry in existing if entry.lower() not in lowered]
            cleaned[path_key] = os.pathsep.join([*git_dirs, *rest])
        # Deep runner build directories on Windows (e.g. gitlab-runner builds +
        # .venv site-packages templates) exceed the 260-character MAX_PATH limit
        # during `git clean`; enable core.longpaths via Git's env config.
        if "GIT_CONFIG_COUNT" not in cleaned:
            cleaned["GIT_CONFIG_COUNT"] = "1"
            cleaned["GIT_CONFIG_KEY_0"] = "core.longpaths"
            cleaned["GIT_CONFIG_VALUE_0"] = "true"
    return cleaned


def spawn_detached(argv: Sequence[str], *, cwd: Path, log: Path) -> int:
    """Start *argv* detached from this session, logging to *log*; return its PID."""
    log.parent.mkdir(parents=True, exist_ok=True)
    environment = daemon_environment(os.environ)
    with log.open("ab") as sink:
        if sys.platform == "win32":
            flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
                subprocess, "CREATE_NO_WINDOW", 0
            )
            child = subprocess.Popen(
                list(argv),
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=sink,
                stderr=subprocess.STDOUT,
                creationflags=flags,
                env=environment,
            )
        else:
            child = subprocess.Popen(
                list(argv),
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=sink,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=environment,
            )
    return child.pid


def _reap_if_child(pid: int) -> None:
    if sys.platform != "win32":
        with contextlib.suppress(ChildProcessError, OSError):
            os.waitpid(pid, os.WNOHANG)


def stop(pid: int, *, timeout: float = 15.0) -> bool:
    """Stop process *pid* and wait up to *timeout* seconds; return whether stopped."""
    _reap_if_child(pid)
    if not footman.alive(pid):
        return True
    if sys.platform == "win32":
        subprocess.run(
            [TASKKILL, "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            check=False,
            cwd=Path(sys.executable).parent,
            env=dict(os.environ),
        )
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return True
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _reap_if_child(pid)
        if not footman.alive(pid):
            return True
        time.sleep(0.1)
    if sys.platform != "win32":
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            return True
        time.sleep(0.2)
        _reap_if_child(pid)
    return not footman.alive(pid)


#: Testable seams for process lifecycle and file removal.
SPAWN: Callable[..., int] = spawn_detached
ALIVE: Callable[[int], bool] = footman.alive
STOP: Callable[..., bool] = stop
UNLINK: Callable[[str], None] = os.unlink


def read_pid(path: Path) -> int:
    """Read an integer PID from *path*, or 0 when absent/unreadable."""
    try:
        return int(path.read_text("utf-8").strip() or "0")
    except (OSError, ValueError):
        return 0


def pid_files(target: Lodge) -> list[Path]:
    """Every PID file held by *target*, forge first, then preview, then runners."""
    found = [target.directory / "gitea.pid"]
    if target.preview_pid_file.is_file():
        found.append(target.preview_pid_file)
    if target.runners_dir.is_dir():
        found += sorted(target.runners_dir.glob("*/runner.pid"))
    return found


def free_port() -> int:
    """Allocate an available localhost TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def port_in_use(port: int, *, host: str = "127.0.0.1") -> bool:
    """Return True if *port* on *host* currently accepts TCP connections."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.2)
        return probe.connect_ex((host, port)) == 0


def removal_blocker(path: Path) -> str:
    """Explain why this user cannot delete *path* whole, or empty string if clear."""
    if sys.platform == "win32":
        return ""
    wanted = os.W_OK | os.X_OK
    if not os.access(path.parent, wanted):
        return _not_changeable(str(path.parent))
    unlisted: list[OSError] = []
    for current, _directories, _files in os.walk(path, onerror=unlisted.append):
        if not os.access(current, wanted):
            return _not_changeable(current)
    if unlisted:
        return f"{unlisted[0].filename} cannot be listed ({unlisted[0].strerror})"
    return ""


def _not_changeable(directory: str) -> str:
    return f"{directory} belongs to {_owner(directory)} and this user may not change it"


def _owner(path: str) -> str:
    uid = os.stat(path).st_uid
    if sys.platform != "win32":
        import pwd

        with contextlib.suppress(KeyError):
            return pwd.getpwuid(uid).pw_name
    return f"uid {uid}"


def remove_tree(path: Path) -> list[str]:
    """Remove *path* whole, continuing past permission failures; return what stayed."""
    stayed: list[str] = []

    def note(error: OSError) -> None:
        stayed.append(f"{error.filename}: {error.strerror}")

    for current, directories, files in os.walk(path, topdown=False, onerror=note):
        linked = [name for name in directories if os.path.islink(Path(current, name))]
        for name in (*files, *linked):
            try:
                _unlink(str(Path(current, name)))
            except OSError as error:
                note(error)
        try:
            os.rmdir(current)
        except OSError as error:
            if error.errno != errno.ENOTEMPTY:
                note(error)
    if not stayed and os.path.lexists(path):
        stayed.append(f"{path}: {os.strerror(errno.ENOTEMPTY)}")
    return stayed


def _unlink(path: str) -> None:
    try:
        UNLINK(path)
    except PermissionError:
        if sys.platform != "win32":
            raise
        os.chmod(path, stat.S_IWRITE)
        UNLINK(path)


def format_stayed(stayed: Sequence[str]) -> str:
    """Format the first unremovable path and count of remaining paths."""
    more = len(stayed) - 1
    return stayed[0] + (f" and {more} more path(s)" if more else "")


def hand_back_command(directory: Path) -> str:
    """Human-actionable command to reclaim ownership of *directory*."""
    if sys.platform == "win32":
        return f"close each program that holds a file under {directory} open"
    return f"sudo chown -R {getpass.getuser()} {directory}"


def purge_cache() -> list[str]:
    """Delete shared lodge caches under ``lodge/cache/``, naming each removed dir."""
    lines: list[str] = []
    for name in CACHES:
        target = cache_dir() / name
        if not target.is_dir():
            continue
        blocker = removal_blocker(target)
        stayed = [blocker] if blocker else remove_tree(target)
        if stayed:
            fail(
                f"cache: {name}: {format_stayed(stayed)}, so it is not removed."
                " Make it this user's, then purge again:"
                f" {hand_back_command(target)}"
            )
        lines.append(f"  cache: {name} removed ({target})")
    if not lines:
        lines.append("  cache: nothing to remove")
    return lines
