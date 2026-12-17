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

#: Exact POSIX environment variables permitted in lodge daemon processes.
#: Everything else (developer secrets, extension credentials, ``SSH_AUTH_SOCK``,
#: CI markers, and checkout venvs) is omitted by construction.
_POSIX_ALLOW_EXACT: frozenset[str] = frozenset(
    {
        "ALL_PROXY",
        "CURL_CA_BUNDLE",
        "HOME",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "LANG",
        "LOGNAME",
        "NODE_EXTRA_CA_CERTS",
        "NO_PROXY",
        "PATH",
        "REQUESTS_CA_BUNDLE",
        "SHELL",
        "SSL_CERT_DIR",
        "SSL_CERT_FILE",
        "TERM",
        "TMPDIR",
        "TZ",
        "USER",
        "all_proxy",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
)

#: POSIX environment variable prefixes permitted in lodge daemon processes.
_POSIX_ALLOW_PREFIXES: tuple[str, ...] = ("LC_", "XDG_")

#: Docker client plumbing variables forwarded only when explicitly requested
#: (for example via ``--with-docker``).
_DOCKER_ALLOW_UPPER: frozenset[str] = frozenset(
    {"DOCKER_CERT_PATH", "DOCKER_HOST", "DOCKER_TLS_VERIFY"}
)

#: Uppercased Windows OS/runtime plumbing variables permitted in lodge daemons.
_WINDOWS_ALLOW_UPPER: frozenset[str] = frozenset(
    {
        "ALL_PROXY",
        "APPDATA",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "COMPUTERNAME",
        "COMSPEC",
        "CURL_CA_BUNDLE",
        "HOMEDRIVE",
        "HOMEPATH",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "LOCALAPPDATA",
        "NODE_EXTRA_CA_CERTS",
        "NO_PROXY",
        "NUMBER_OF_PROCESSORS",
        "OS",
        "PATH",
        "PATHEXT",
        "PROCESSOR_ARCHITECTURE",
        "PROCESSOR_IDENTIFIER",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "REQUESTS_CA_BUNDLE",
        "SSL_CERT_DIR",
        "SSL_CERT_FILE",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "USERDOMAIN",
        "USERNAME",
        "USERPROFILE",
        "WINDIR",
    }
)


def _is_allowed_var(key: str, *, windows: bool, allow_docker: bool) -> bool:
    if windows:
        upper = key.upper()
        if upper in _WINDOWS_ALLOW_UPPER:
            return True
        return allow_docker and upper in _DOCKER_ALLOW_UPPER
    if key in _POSIX_ALLOW_EXACT or key.startswith(_POSIX_ALLOW_PREFIXES):
        return True
    return allow_docker and key in _DOCKER_ALLOW_UPPER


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


def daemon_environment(
    environ: Mapping[str, str],
    *,
    allow_docker: bool = False,
) -> dict[str, str]:
    """Return an allowlisted OS/runtime environment for detached lodge daemons.

    Retains only standard OS, locale, temp, TLS CA, and proxy plumbing (plus
    ``DOCKER_HOST`` / TLS vars when *allow_docker* is True), stripping the
    caller's checkout venv from ``PATH`` and omitting every developer secret,
    extension credential, ``SSH_AUTH_SOCK``, and CI marker by construction.
    On Windows, prepends Git for Windows' ``bin`` and ``usr/bin`` directories
    to ``PATH`` ahead of ``System32`` so ``bash``/``sh`` resolve to Git Bash
    rather than WSL, and enables ``core.longpaths`` via ``GIT_CONFIG_*``.
    """
    windows = sys.platform == "win32"
    cleaned = {
        key: value
        for key, value in environ.items()
        if _is_allowed_var(key, windows=windows, allow_docker=allow_docker)
    }
    venv = next(
        (
            value
            for key, value in environ.items()
            if (key.upper() == "VIRTUAL_ENV" if windows else key == "VIRTUAL_ENV")
        ),
        "",
    )
    path_key = next((k for k in cleaned if k.upper() == "PATH"), "PATH")
    if venv and cleaned.get(path_key):
        own = {str(Path(venv) / "bin"), str(Path(venv) / "Scripts")}
        if windows:
            own_lower = {entry.lower() for entry in own}
            cleaned[path_key] = os.pathsep.join(
                entry
                for entry in cleaned[path_key].split(os.pathsep)
                if entry.lower() not in own_lower
            )
        else:
            cleaned[path_key] = os.pathsep.join(
                entry
                for entry in cleaned[path_key].split(os.pathsep)
                if entry not in own
            )
    if windows:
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


def spawn_detached(
    argv: Sequence[str],
    *,
    cwd: Path,
    log: Path,
    allow_docker: bool = False,
) -> int:
    """Start *argv* detached from this session, logging to *log*; return its PID."""
    log.parent.mkdir(parents=True, exist_ok=True)
    environment = daemon_environment(os.environ, allow_docker=allow_docker)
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
