"""The workspace entry contract: the emitted ``setup.sh`` at the root.

One choke point owns machine readiness. The script ensures uv at the
lock's pinned version, syncs the venv against the lock, records the
sync receipt, and emits the environment: sourced by a shell it enters
that shell, and ``setup.sh github`` persists the emission into
``GITHUB_ENV``/``GITHUB_PATH`` so every later CI step calls the
runner bare. A GitLab job sources ``setup.sh gitlab``, and its shell
keeps the emission for the job's later lines. The script sets the
variables the workspace's extensions declare before its sync, and on a
CI job of either kind places each one that names ``{place}`` in the
job's own directory. Between entries the per-command reconcile
(``livery.workshop._reconcile``) keeps the venv following the lock.

The script is a generated artifact like the CI workflows: emitted by
``livery.workshop._ci_generate.generate``, written by
``fm sync``, judged by the drift check. POSIX only; a
Windows CI leg runs it under the runner's bash, and a pwsh spelling
is deferred to the tool-store port.
"""

from __future__ import annotations

import os
import shlex
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

import livery.footman as footman

if TYPE_CHECKING:
    from livery.workshop._declaration import DeclaredVariable

#: Opt-in environment variable that instructs ``fm sync`` to skip preparing
#: and compiling native (job-built) workspace members when a CI job or
#: narrowed pure-Python run will never execute their suites.
SKIP_NATIVE_SYNC_VAR = "WORKSHOP_SKIP_NATIVE_SYNC"

#: Environment variable telling ``fm sync`` and per-command reconcile to
#: skip materialising external toolroom binaries on control-plane jobs that
#: require zero external tools.
SKIP_TOOLS_VAR = "WORKSHOP_SKIP_TOOLS"

#: Environment variable carrying a comma-separated tool subset for non-check
#: CI jobs so ``setup.sh`` passes ``--tools=...`` to ``fm sync --locked``.
SYNC_TOOLS_VAR = "WORKSHOP_SYNC_TOOLS"

#: Environment variable set on CI runs so ``setup.sh`` executes only
#: ``before-venv = true`` sync steps and ``walk_steps`` executes remaining
#: sync steps on demand for active packages and extensions alone.
DEFERRED_SYNC_VAR = "WORKSHOP_DEFERRED_SYNC"

_TRUTHY = ("1", "true", "yes")


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY


def skip_native_sync() -> bool:
    """Whether the current environment requests skipping native member builds.

    Also true when ``skip_tools()`` is active: a job that skips external
    toolroom binaries (such as ``maintenance.yml``'s control-plane job)
    cannot compile native members that depend on them.
    """
    return _flag(SKIP_NATIVE_SYNC_VAR) or skip_tools()


def skip_tools() -> bool:
    """Whether the current environment requests skipping external toolroom sync.

    True when ``WORKSHOP_SKIP_TOOLS`` is truthy or when ``WORKSHOP_SYNC_TOOLS``
    is explicitly set to an empty string (0 tools needed by this leg).
    """
    if _flag(SKIP_TOOLS_VAR):
        return True
    if SYNC_TOOLS_VAR in os.environ:
        raw = os.environ[SYNC_TOOLS_VAR].strip()
        if not raw:
            return True
    return False


def sync_tools_subset() -> tuple[str, ...]:
    """Comma-separated tool subset from ``WORKSHOP_SYNC_TOOLS``, or empty for all."""
    raw = os.environ.get(SYNC_TOOLS_VAR, "").strip()
    if not raw or raw == "*":
        return ()
    return tuple(dict.fromkeys(part.strip() for part in raw.split(",") if part.strip()))


def deferred_sync() -> bool:
    """Whether non-``before-venv`` sync steps are deferred until steps execute."""
    return _flag(DEFERRED_SYNC_VAR)


def locked_uv_version(root: Path) -> str:
    """The uv version the workspace pins, or "".

    ``toolroom.lock`` is the single source of truth for the pinned uv
    version; ``uv.lock`` is consulted only as a fallback when no tool
    lock names uv (for example a workspace before its first tool lock).
    A workspace without either pin answers "": the emitters then leave
    the bootstrap unpinned rather than inventing a version.
    """
    tool_lock = root / "toolroom.lock"
    if tool_lock.is_file():
        try:
            data = tomllib.loads(tool_lock.read_text("utf-8"))
        except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
            data = None
        if isinstance(data, dict):
            tools = data.get("tools")
            if isinstance(tools, dict):
                entry = tools.get("uv")
                if isinstance(entry, dict) and entry.get("version"):
                    return str(entry["version"])
    lock = root / "uv.lock"
    if not lock.is_file():
        return ""
    try:
        parsed = tomllib.loads(lock.read_text("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        return ""
    for package in parsed.get("package", []):
        if isinstance(package, dict) and package.get("name") == "uv":
            return str(package.get("version", ""))
    return ""


def installer_url(pin: str) -> str:
    """The uv installer URL, versioned when a *pin* exists."""
    if pin:
        return f"https://astral.sh/uv/{pin}/install.sh"
    return "https://astral.sh/uv/install.sh"


# __PROG__ and __INSTALLER__ are substituted at emission; a template
# with markers instead of an f-string, because the script itself is
# full of shell braces.
_SCRIPT = """\
# The entry contract: uv at the lock's pin -> the venv synced against
# the lock, its native members left for later -> `__PROG__ sync --locked`,
# the one a person runs, changing nothing a commit holds: the tools
# installed, the stubs and the checkout's own files written -> the
# environment entered here -> the native members built against it.
# Source it to enter this shell; `setup.sh github` persists the
# emission (GITHUB_ENV/GITHUB_PATH) for the CI steps after it, which
# then call __PROG__ bare, and a GitLab job sources `setup.sh gitlab`,
# whose shell runs the job's later lines.
_root="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# The variables the workspace's extensions declare, set before the sync
# below, whose builds may read them. A value naming a directory of its
# own is placed in a CI job's own directory and is not set off a CI job:
# a GitHub job's is its temp, RUNNER_TEMP, and a GitLab job's is
# .workshop under its checkout, CI_PROJECT_DIR, a path no two jobs
# running at once share, which git ignores. A job whose runner names no
# such directory stops here. A value the environment already carries
# wins, unless the declaration says always: here the job's environment
# is formed, so such a value beats one the runner sets for every job.
_place=""
# Called with the variable naming the job's directory, its value, the
# declared variable, and the extension that declares it.
_job_place() {
    if [ -z "$2" ]; then
        echo "setup: this job's runner sets no $1; $4 declares $3 in a" \\
            "directory of the job's own, so run it on a runner that sets one" >&2
        return 1
    fi
    if [ ! -d "$2" ]; then
        echo "setup: $1 names $2, which is not a directory; $4 declares $3" \\
            "in it, so its runner must create it first" >&2
        return 1
    fi
}
# Called with the variable's name, its value, always or nothing, the
# extension that declares it, and what the variable is for.
_declared() {
    eval "_held=\\"\\${$1:-}\\""
    if [ -n "$_held" ] && [ "$_held" != "$2" ]; then
        [ "$3" = always ] || return 0
        echo "setup: $1 is $2, as $4 declares it; the environment's $1," \\
            "$_held, is not used: $5" >&2
    fi
    eval "$1=\\"\\$2\\""
    export "$1"
}
# On a GitHub job uv's cache and the runner's data directory, the tool
# store under it, live under the runner's temp, the working drive. On
# a Windows runner the working drive is not the home directory's: a
# store on the home drive cannot hardlink its entry points into the
# checkout and copies instead, and so would uv's cache into the venv.
# The workflow restores the store and uv cache before this script runs
# (and saves on main pushes only). Exported before the sync and the
# materialise, and persisted by the emission below for every later step.
# A placement the job already carries stands: a runner that keeps its
# caches across jobs sets them in its own environment, and the temp is
# only where nothing is set.
_ci_sync_args=()
_cache_base=""
if [ "${1:-}" = github ]; then
    _ci_sync_args+=(--before-venv)
    WORKSHOP_DEFERRED_SYNC=1
    export WORKSHOP_DEFERRED_SYNC
__GITHUB_PLACE__    if [ -n "${WORKSHOP_RUNNER_CACHE_DIR:-}" ]; then
        _cache_base="${WORKSHOP_RUNNER_CACHE_DIR%/}"
        UV_CACHE_DIR="${UV_CACHE_DIR:-$_cache_base/uv}"
        __DATA_DIR_VAR__="${__DATA_DIR_VAR__:-$_cache_base/footman}"
    elif [ -n "${RUNNER_TEMP:-}" ]; then
        UV_CACHE_DIR="${UV_CACHE_DIR:-$RUNNER_TEMP/uv-cache}"
        __DATA_DIR_VAR__="${__DATA_DIR_VAR__:-$RUNNER_TEMP/footman}"
    fi
elif [ "${1:-}" = gitlab ]; then
    _ci_sync_args+=(--before-venv)
    WORKSHOP_DEFERRED_SYNC=1
    export WORKSHOP_DEFERRED_SYNC
__GITLAB_PLACE__    if [ -n "${WORKSHOP_RUNNER_CACHE_DIR:-}" ]; then
        _cache_base="${WORKSHOP_RUNNER_CACHE_DIR%/}"
        UV_CACHE_DIR="${UV_CACHE_DIR:-$_cache_base/uv}"
        __DATA_DIR_VAR__="${__DATA_DIR_VAR__:-$_cache_base/footman}"
    fi
fi
if [ -n "$_cache_base" ] \
    || { [ "${1:-}" = github ] && [ -n "${RUNNER_TEMP:-}" ]; }; then
    export UV_CACHE_DIR __DATA_DIR_VAR__
    case "${RUNNER_OS:-}:${OSTYPE:-}:${OS:-}" in
        Windows:*|*:msys*|*:cygwin*|*:win32*|*:*Windows_NT*)
            _win_base="${_cache_base:-${RUNNER_TEMP:-}}"
            if [ -n "$_win_base" ]; then
__WIN_TEMP__                if command -v fsutil >/dev/null 2>&1; then
                    _win_drv=""
                    case "$_win_base" in
                        [A-Za-z]:*) _win_drv="${_win_base%%[:\\/]*}:" ;;
                        /[A-Za-z]/*)
                            _win_drv="${_win_base#/}"
                            _win_drv="${_win_drv%%/*}:"
                            ;;
                    esac
                    if [ -n "$_win_drv" ]; then
                        fsutil devdrv trust /f "$_win_drv" >/dev/null 2>&1 || true
                    fi
                fi
            fi
            ;;
    esac
fi
if [ "${WORKSHOP_SYNC_TOOLS+set}" = set ]; then
    if [ "$WORKSHOP_SYNC_TOOLS" = "*" ]; then
        :
    elif [ -n "$WORKSHOP_SYNC_TOOLS" ]; then
        _ci_sync_args+=(--tools="$WORKSHOP_SYNC_TOOLS")
    else
        WORKSHOP_SKIP_TOOLS=1
        export WORKSHOP_SKIP_TOOLS
    fi
fi
__DECLARED__# Any uv on PATH bootstraps the venv and the first sync; when none is
# present, install the lock's pin once under the runner's data
# directory. Once `__PROG__ sync --locked` and the emission below run,
# PATH leads with the tool store's pinned uv, so the project always
# runs the pinned version.
_pin="__UV_PIN__"
if ! command -v uv >/dev/null 2>&1; then
    _uv_dir="${__DATA_DIR_VAR__:-$HOME/.local/share/footman}/uv/${_pin:-any}"
    if [ ! -x "$_uv_dir/uv" ]; then
        curl -LsSf __INSTALLER__ | env UV_UNMANAGED_INSTALL="$_uv_dir" sh >&2
    fi
    PATH="$_uv_dir:$PATH"
    export PATH
    # Name the install that failed here. Left to fall through, uv's
    # absence surfaces below as "uv sync failed", which sends the
    # reader after the venv instead of after the network.
    if ! command -v uv >/dev/null 2>&1; then
        echo "setup: could not install uv${_pin:+ $_pin}:" \\
            "check network access to astral.sh" >&2
        return 1 2>/dev/null || exit 1
    fi
    if [ "${1:-}" = github ] && [ -n "${GITHUB_PATH:-}" ]; then
        printf '%s\\n' "$_uv_dir" >> "$GITHUB_PATH"
    fi
fi
# An ARRAY, not a string: CI may invoke this with zsh, which does not
# word-split unquoted expansions, so a two-word string would arrive
# as one argument. Arrays expand the same under bash and zsh.
_sync_args=()
[ -f "$_root/uv.lock" ] && _sync_args+=(--locked)
# A native member builds its extension at install against the tools
# the store supplies below (the compiler's helpers, the provider that
# resolves its native dependencies), so this sync leaves it out; the
# workshop's sync below enters the environment itself and its own uv
# sync builds it.
_native=(__NATIVE_SKIP__)
_sync() { uv sync --project "$_root" "${_sync_args[@]}" "$@" >&2; }
_sync "${_native[@]}" \\
    || { sleep 10; _sync "${_native[@]}"; } \\
    || { echo "setup: uv sync failed" >&2; return 1 2>/dev/null || exit 1; }
# The sync receipt: the lock as this venv last saw it. The runner's
# per-command reconcile compares the two and re-syncs on drift.
[ -f "$_root/uv.lock" ] && cp "$_root/uv.lock" "$_root/.venv/.workshop-sync-receipt"
_run() { uv run --project "$_root" --no-sync __PROG__ "$@"; }
# The sync a person runs, in the mode that changes nothing a commit
# holds: the branch stays, no tracked file is written. It installs
# the tools the lock holds, with a receipt each, and the stubs the type
# checkers read into typings/, and writes the checkout's own untracked
# files (the agent's fragments, skills and settings), so a job holds
# what a person's checkout holds. A lock that is not current refuses
# here, naming the lock. A tool the store could not supply is named and
# not fatal: the gate says which step that cost. The emission below
# puts the receipts' paths on PATH, so a tool the venv does not carry
# (an archive from its own release) resolves for the gate.
_run sync --locked "${_ci_sync_args[@]}" >&2 \\
    || { echo "setup: __PROG__ sync --locked refused; its message names why" >&2; \\
         return 1 2>/dev/null || exit 1; }
# Entered here, whether sourced or run, in one call: a sourcing shell
# keeps it, and under `github` the same call persists the emission
# for the steps after. Nothing installs after this line: the sync
# above left the venv complete.
if [ "${1:-}" = github ]; then
    _emitted="$(_run env.emit posix --github)" \\
        || { echo "setup: __PROG__ env.emit posix --github failed" >&2; \\
             return 1 2>/dev/null || exit 1; }
else
    _emitted="$(_run env.emit posix)" \\
        || { echo "setup: __PROG__ env.emit posix failed" >&2; \\
             return 1 2>/dev/null || exit 1; }
fi
eval "$_emitted"
"""


def entry_script(root: Path) -> str:
    """The emitted ``setup.sh`` body for *root*, header not included.

    The variables the extensions of *root*'s set declare are rendered
    from their declarations: each one's line, and in each CI branch the
    check that the job names a directory of its own, once for each
    variable that names ``{place}``.

    Raises:
        Failed: when two of the extensions declare one variable, naming
            both.
    """
    from livery.footman import directory_variable
    from livery.workshop._env_tasks import windows_temp_policy
    from livery.workshop._variables import workspace_variables

    pin = locked_uv_version(root)
    skipped = " ".join(f"--no-install-package {name}" for name in native_members(root))
    variables = workspace_variables(root)
    win_temp_enabled = (
        not (root / "workshop.toml").is_file() or windows_temp_policy(root) != "system"
    )
    win_temp_lines = (
        '                mkdir -p "$_win_base/tmp"\n'
        '                TMP="$_win_base/tmp"\n'
        '                TEMP="$_win_base/tmp"\n'
        '                TMPDIR="$_win_base/tmp"\n'
        "                export TMP TEMP TMPDIR\n"
        if win_temp_enabled
        else ""
    )
    return (
        _SCRIPT.replace("__PROG__", footman.prog())
        .replace("__INSTALLER__", installer_url(pin))
        .replace("__DATA_DIR_VAR__", directory_variable("DATA_DIR"))
        .replace("__UV_PIN__", pin)
        .replace("__NATIVE_SKIP__", skipped)
        .replace("__WIN_TEMP__", win_temp_lines)
        .replace("__GITHUB_PLACE__", _job_place("github", variables))
        # A shell branch takes no empty body: one that places nothing
        # does nothing.
        .replace("__GITLAB_PLACE__", _job_place("gitlab", variables) or "    :\n")
        .replace("__DECLARED__", _declared_lines(variables))
    )


def _job_place(mode: str, variables: tuple[DeclaredVariable, ...]) -> str:
    """The lines of the script's *mode* branch that name the job's own directory.

    One check for each of *variables* that names ``{place}``, so a job
    whose runner names no directory stops naming the variable and the
    extension that declares it, then the directory itself. Empty when
    none names ``{place}``.
    """
    from livery.workshop._variables import JOB_DIRECTORIES

    placed = [variable for variable in variables if variable.placed]
    if not placed:
        return ""
    named, under = JOB_DIRECTORIES[mode]
    lines = [
        f'    _job_place {named} "${{{named}:-}}" {variable.name}'
        f" {shlex.quote(variable.extension)} \\\n"
        "        || { return 1 2>/dev/null || exit 1; }\n"
        for variable in placed
    ]
    lines.append(f'    _place="${named}{"/" + under if under else ""}"\n')
    return "".join(lines)


def _declared_lines(variables: tuple[DeclaredVariable, ...]) -> str:
    """One ``_declared`` line for each of *variables*, as the script calls it.

    A value naming ``{place}`` is set only where the script found one,
    unless a persistent runner cache override (``shared`` or ``slot``)
    applies via ``WORKSHOP_RUNNER_CACHE_DIR``.
    """
    from livery.workshop._variables import DEVNULL_WORD, PLACE_WORD

    lines: list[str] = []
    if any(DEVNULL_WORD in variable.value for variable in variables):
        lines.append(
            'case "${OSTYPE:-}" in msys*|cygwin*|win32*) _devnull=NUL ;;'
            " *) _devnull=/dev/null ;; esac\n"
        )
    has_runner_cache = any(
        variable.sharing in ("shared", "slot") and variable.cache_key
        for variable in variables
    )
    if has_runner_cache:
        lines.extend(
            (
                '_cache_root="${WORKSHOP_RUNNER_CACHE_DIR:-}"\n',
                '_cache_root="${_cache_root%/}"\n',
                '_slot="${WORKSHOP_RUNNER_SLOT:-}"\n',
                'case "$_slot" in */*|*\\\\*|*..*) _slot="" ;; esac\n',
                'if [ -n "$_slot" ] && [ -n "${CI_CONCURRENT_ID:-}" ]; then\n',
                '    case "$CI_CONCURRENT_ID" in */*|*\\\\*|*..*) ;;'
                ' *) _slot="${_slot}-${CI_CONCURRENT_ID}" ;; esac\n',
                "fi\n",
            )
        )
    for variable in variables:
        value = '"$_place"'.join(
            '"$_devnull"'.join(
                shlex.quote(piece) if piece else ""
                for piece in part.split(DEVNULL_WORD)
            )
            for part in variable.value.split(PLACE_WORD)
        )
        always_arg = "always" if variable.always else "''"
        ext_arg = shlex.quote(variable.extension)
        doc_arg = shlex.quote(variable.doc)
        fallback = value or "''"
        if variable.sharing == "shared" and variable.cache_key:
            key = shlex.quote(variable.cache_key)
            lines.append(
                f'if [ -n "$_cache_root" ]; then\n'
                f'    _declared {variable.name} "$_cache_root"/{key}'
                f" {always_arg} {ext_arg} {doc_arg}\n"
            )
            if variable.placed:
                lines.append(
                    f'elif [ -n "$_place" ]; then\n'
                    f"    _declared {variable.name} {fallback}"
                    f" {always_arg} {ext_arg} {doc_arg}\n"
                )
            lines.append("fi\n")
        elif variable.sharing == "slot" and variable.cache_key:
            key = shlex.quote(variable.cache_key)
            lines.append(
                f'if [ -n "$_cache_root" ] && [ -n "$_slot" ]; then\n'
                f'    _declared {variable.name} "$_cache_root/slots/$_slot"/{key}'
                f" {always_arg} {ext_arg} {doc_arg}\n"
            )
            if variable.placed:
                lines.append(
                    f'elif [ -n "$_place" ]; then\n'
                    f"    _declared {variable.name} {fallback}"
                    f" {always_arg} {ext_arg} {doc_arg}\n"
                )
            lines.append("fi\n")
        else:
            line = " ".join(
                (
                    "_declared",
                    variable.name,
                    fallback,
                    always_arg,
                    ext_arg,
                    doc_arg,
                )
            )
            lines.append(
                f'[ -z "$_place" ] || {line}\n' if variable.placed else f"{line}\n"
            )
    return "".join(lines)


def native_member_paths(root: Path) -> frozenset[str]:
    """Workspace-relative package paths of native (job-built) members under *root*."""
    from livery.workshop._packages import is_sparse_checkout, package_roots
    from livery.workshop._queries import JOB_BUILT_MEMBERS, answer

    has_pkg_dirs = any((root / pkg_root).is_dir() for pkg_root in package_roots(root))
    if not has_pkg_dirs and not is_sparse_checkout(root):
        return frozenset()
    return frozenset(answer(root, JOB_BUILT_MEMBERS))


def native_members(root: Path) -> tuple[str, ...]:
    """The distribution names of the job-built members uv installs, in path order.

    A member a job of the release trigger builds before the wave, the
    workspace's ``job-built-members`` answer, carries native code its
    install builds against the store's tools, so the entry installs it
    after the tools are in the environment; every other member installs
    in the first sync. A job-built member the uv workspace does not hold
    is no uv install and is left out.
    """
    from livery.workshop._identity import roster

    built = native_member_paths(root)
    if not built:
        return ()
    # The roster's dev entry marks a member of the uv workspace.
    return tuple(
        entry["name"]
        for entry in roster(root)
        if "dev" in entry
        and (entry["dir"] in built or f"packages/{entry['dir']}" in built)
    )
