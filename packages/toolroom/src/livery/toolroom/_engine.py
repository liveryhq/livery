"""The engine: a pinned tool installed from verified tiers, linked, emitted, fetched.

`ensure` lands a version's artifact by the record's digest through the store's
sources, and through the origin URL unless the store is offline;
extracts it, hoists the root, saves a bare file as its `file`, applies the
shims, collects the directory as a tree, moves `tools/<name>@<version>`
to it write-once, and views the tree at the home's tool directory. A
second `ensure` is a probe. `link` fills a checkout's bin directory
with one link per executable and removes only links it made. `delta`
is the PATH prepend and the env a set of installs contributes. `fetch`
lands every host's artifact into a store at another root, a mirror by
construction.

Nothing here prints; every step reaches the caller through the
progress callback. Reach for [livery.toolroom.Store][].
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import fnmatch
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from io import BytesIO
from pathlib import Path
from typing import ClassVar, NamedTuple

from livery.strongroom import (
    BlockStore,
    Digest,
    EngineBlockStore,
    ErasedObject,
    IntegrityError,
    MissingObject,
    Source,
    Subject,
    Unreachable,
    ViewRecord,
    cbor,
    digest_of,
    prolly_build_from_sorted,
    prolly_range_iter,
)
from livery.strongroom import (
    PolicyDenied as _StrongroomPolicyDenied,
)
from livery.strongroom import Store as ObjectStore
from livery.strongroom import StoreError as StrongroomError
from livery.toolroom._errors import ToolroomError
from livery.toolroom._exclusive import exclusive
from livery.toolroom._fetch import PolicyDenied, UnpackError, fetch_bytes, unpack
from livery.toolroom._home import TOOLS, Home, short_digest
from livery.toolroom._record import (
    DOWNLOAD_KINDS,
    HOSTS,
    PACKAGE_VAR,
    Deployment,
    Record,
    artifact_format,
    host_key,
    resolve,
)
from livery.toolroom._requirement import Constraint
from livery.toolroom._trampoline import is_script_target, write_trampoline


def _by() -> Subject:
    """Who moves the `tools/` refs: the person running the engine."""
    import getpass

    try:
        return Subject("person", getpass.getuser())
    except OSError:  # pragma: no cover - a runner without a user name
        return Subject("person", "toolroom")


BY = _by()

DEPLOYMENT = "deployment"
"""The key beside a `tools/` ref naming the deployment that produced its tree."""

DEFAULT_WORKERS = 6
"""Default maximum number of concurrent tool supplies or mirror downloads."""

_BUILD = ".build-"
_VIEWING_PREFIX = ".viewing-"
_ARCHIVES = (".zip", ".tar", ".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2", ".tbz2")
_DEPLOYMENT_VIEW_SUFFIX = re.compile(r"^(?P<version>.+)-(?P<short>[0-9a-f]{12})$")

DELEGATED_MARKER = ".toolroom-complete"
"""Completion marker written last into a delegated tool directory."""

_UNPINNED_MARKER = "unpinned"


class StoreError(ToolroomError):
    """A tool the store cannot supply; the message names the tool and the reason."""

    CODES: ClassVar[tuple[str, ...]] = (
        "archive_extract_failed",
        "checksum_mismatch",
        "deployment_required",
        "entry_point_missing",
        "graph_unreadable",
        "installer_failed",
        "invalid_host",
        "invalid_root",
        "missing_env_bin",
        "missing_installer",
        "missing_npm",
        "missing_runtime",
        "missing_view",
        "offline_miss",
        "origin_unreachable",
        "path_escape",
        "policy_denied",
        "probe_failed",
        "rename_source_missing",
        "strict_sources_empty",
        "strict_sources_miss",
        "tool_not_found",
        "unsupported_kind",
        "view_conflict",
    )


@dataclass(frozen=True)
class Event:
    """One step of the engine's work, as it starts or resolves.

    Attributes:
        name: The tool.
        version: The version.
        action: A short verb: `probe`, `wait`, `fetch`, `install`, `link`,
            or `stale` for an install the store replaces.

        detail: Free text a renderer may show: a URL, a path, a reason.
    """

    name: str
    version: str
    action: str
    detail: str = ""


Progress = Callable[[Event], None]
"""Receives every event; must not raise."""


def silent(_event: Event) -> None:
    """The default progress: drop the event."""


@dataclass(frozen=True)
class Ensured:
    """A tool version the store supplies.

    Attributes:
        name: The tool.
        version: The version.
        installed: True when this call installed it, False when it was
            present already.
        tool_dir: The view a shell runs from; a delegated kind's own
            directory under the home, or a system tool's directory.
        deployment: The host's deployment the install followed; for a
            delegated kind, the entry points its installer wrote under
            `bin`, and nothing else.
        tree: The tree `tools/<name>@<version>` names; `None` for a
            delegated kind, whose bytes never went through the store.
        answered: The version a system tool printed when it was probed
            on the machine, so a receipt can say what answered; empty
            for a tool the store installed, and for one that prints no
            version.
    """

    name: str
    version: str
    installed: bool
    tool_dir: Path
    deployment: Deployment
    tree: Digest | None
    answered: str = ""

    @property
    def paths(self) -> tuple[Path, ...]:
        """The directories the deployment puts on PATH, under the tool directory."""
        return tuple(
            self.tool_dir if entry == "." else self.tool_dir / entry
            for entry in self.deployment.paths
        )

    @property
    def env(self) -> dict[str, str]:
        """The deployment's env with `PACKAGE_VAR` replaced by the tool directory."""
        return {
            key: str(Path(value.replace(PACKAGE_VAR, str(self.tool_dir))))
            if PACKAGE_VAR in value
            else value
            for key, value in self.deployment.env.items()
        }


@dataclass(frozen=True)
class SupplyRequest:
    """One tool to supply in a concurrent `Store.supply_many` batch.

    Attributes:
        name: The tool.
        kind: The record's kind.
        version: The version to supply.
        deployment: The resolved deployment for a download kind, or `None`.
        package: The installer's package name when it differs from *name*.
        min_version: The floor a `system` tool is held to.
        runtime: The runtime tool name an `npm` tool needs (`node` or `bun`).
        runtime_exe: A pre-resolved runtime executable (`python`, `node`,
            `bun`, or `dotnet`), or `None` to take the executable of the
            runtime supplied in the same batch.
        installer_exe: A pre-resolved installer executable (`uv` for `pypi`),
            or `None` to take the executable of the installer supplied in
            the same batch.
        graph: The locked dependency graph for a delegated kind, or `None`.
        env_bin: The language environment's ``bin``/``Scripts`` directory
            for an `env`-mode tool, or `None`.
        constraints: Additional version constraints enforced on
            `system` and `env` binary probes.
        version_args: Custom arguments passed to probe a `system` tool's
            version; empty defaults to ``("--version",)``.
        exclude_path_dirs: Directories stripped from `PATH` when probing
            `system` or `allow-host` tools (prevents self-referential links).
        entry_points: Declared catalogue entry point basenames checked as
            additional probe candidates for `allow-host` `download` tools.
    """

    name: str
    kind: str
    version: str
    deployment: Deployment | None = None
    package: str = ""
    min_version: str = ""
    runtime: str = ""
    runtime_exe: Path | None = None
    installer_exe: Path | None = None
    graph: Path | None = None
    env_bin: Path | None = None
    constraints: tuple[Constraint, ...] = ()
    version_args: tuple[str, ...] = ()
    exclude_path_dirs: tuple[Path, ...] = ()
    entry_points: tuple[str, ...] = ()
    materialize_view: bool = True


@dataclass(frozen=True)
class SupplyResult:
    """What `Store.supply_many` produced for one `SupplyRequest`.

    Attributes:
        name: The tool.
        ensured: The supplied tool, or `None` when the supply failed.
        error: The refusal reason when *ensured* is `None`; empty otherwise.
    """

    name: str
    ensured: Ensured | None
    error: str = ""


@dataclass(frozen=True)
class Delta:
    """What a set of installs adds to an environment.

    Attributes:
        paths: Directories to put in front of PATH, first first.
        env: Variables to set, a later install's value winning.
    """

    paths: tuple[Path, ...] = ()
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Fetched:
    """One artifact `fetch` landed or found in the mirror.

    Attributes:
        name: The tool.
        version: The version.
        host: The host key.
        digest: The artifact's digest.
        landed: True when the bytes came in on this call.
    """

    name: str
    version: str
    host: str
    digest: Digest
    landed: bool


def _default_host() -> str:
    return host_key()


def _download(url: str) -> bytes:
    """The origin's bytes, retried on a transient failure; the seam tests replace."""
    return fetch_bytes(url, connect_timeout=10.0, transfer_timeout=600.0)


download: Callable[[str], bytes] = _download
"""Fetches an origin URL. A variable, so a test hands the engine bytes
without a network."""


_OUTPUT_LOCK = threading.Lock()


def _run_subprocess(argv: list[str], env: dict[str, str], cwd: Path) -> int:
    """Run an installer subprocess, flushing captured output atomically."""
    try:
        completed = subprocess.run(
            argv,
            env={**os.environ, **env},
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as error:
        with _OUTPUT_LOCK:
            sys.stderr.write(f"{error}\n")
            sys.stderr.flush()
        return -1
    if completed.stdout or completed.stderr:
        with _OUTPUT_LOCK:
            if completed.stdout:
                sys.stdout.write(completed.stdout)
                sys.stdout.flush()
            if completed.stderr:
                sys.stderr.write(completed.stderr)
                sys.stderr.flush()
    return completed.returncode


def _run_installer_in(argv: list[str], env: dict[str, str], where: Path) -> int:
    """Run an installer in *where*, for one that reads the directory it is in."""
    return _run_subprocess(argv, env, where)


run_installer_in: Callable[[list[str], dict[str, str], Path], int] = _run_installer_in
"""Runs an installer inside a directory. A variable, so a test supplies the
install without node."""


def _run_installer(argv: list[str], env: dict[str, str]) -> int:
    """Run a delegated kind's installer with *env* over the process's; its exit code."""
    return _run_subprocess(argv, env, Path.cwd())


run_installer: Callable[[list[str], dict[str, str]], int] = _run_installer
"""Runs a delegated kind's installer. A variable, so a test supplies the
install without uv or bun."""


def _read_version(argv: list[str]) -> str:
    """What a tool prints for *argv*, stdout then stderr; empty when it will not run."""
    try:
        completed = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
            cwd=Path.cwd(),
            env=dict(os.environ),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return completed.stdout + completed.stderr


read_version: Callable[[list[str]], str] = _read_version
"""Reads what a system tool prints for its version flag. A variable, so a
test answers for the machine."""


def _version_in(text: str) -> str:
    """The first version-shaped run in *text*, or empty."""
    match = re.search(r"\d+(?:\.\d+)+", text)
    return match[0] if match else ""


def npm_isolation_env(where: Path) -> dict[str, str]:
    """Environment variables isolating npm/bun config to empty files under *where*."""
    where.mkdir(parents=True, exist_ok=True)
    user_npmrc = where / ".npmrc.user"
    global_npmrc = where / ".npmrc.global"
    if not user_npmrc.exists():
        user_npmrc.write_text("", encoding="utf-8")
    if not global_npmrc.exists():
        global_npmrc.write_text("", encoding="utf-8")
    return {
        "NPM_CONFIG_USERCONFIG": str(user_npmrc),
        "NPM_CONFIG_GLOBALCONFIG": str(global_npmrc),
        "NPM_CONFIG_UPDATE_NOTIFIER": "false",
    }


_MINIMAL_NUGET_CONFIG = """\
<?xml version="1.0" encoding="utf-8"?>
<configuration>
  <packageSources>
    <clear />
    <add key="nuget.org" value="https://api.nuget.org/v3/index.json" />
  </packageSources>
</configuration>
"""


def _write_minimal_nuget_config(where: Path) -> Path:
    """Write a minimal nuget.org-only NuGet.Config inside *where*."""
    where.mkdir(parents=True, exist_ok=True)
    cfg = where / "NuGet.Config"
    cfg.write_text(_MINIMAL_NUGET_CONFIG, encoding="utf-8")
    return cfg


def bun_global_project(install_root: Path) -> Path:
    """The global project bun installs into under *install_root*, made empty.

    bun's global install lives at `<BUN_INSTALL>/install/global` and
    looks for the project to install into by walking up from there,
    so with no project of its own it installs into the nearest
    ancestor holding a `package.json`, a home directory's included.
    An empty project made first is where the walk stops.
    """
    project = install_root / "install" / "global"
    project.mkdir(parents=True, exist_ok=True)
    manifest = project / "package.json"
    if not manifest.is_file():
        manifest.write_text("{}\n", encoding="utf-8")
    return manifest


def npm_cli(node: Path) -> Path:
    """The `npm-cli.js` node ships beside *node*, in either layout node publishes.

    A POSIX distribution has `bin/node` and `lib/node_modules/npm`; a
    Windows one has `node.exe` and `node_modules/npm` side by side.

    Raises:
        StoreError: naming both places when neither holds it.
    """
    candidates = (
        node.parent.parent / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js",
        node.parent / "node_modules" / "npm" / "bin" / "npm-cli.js",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise StoreError(
        f"{node}: no npm beside it; looked for {candidates[0]} and {candidates[1]}",
        code="missing_npm",
    )


def _venv_bin(venv: Path) -> Path:
    """The virtual environment's script directory, as this platform names it."""
    return venv / ("Scripts" if sys.platform == "win32" else "bin")


def _venv_python(venv: Path) -> Path:
    """The virtual environment's interpreter."""
    return _venv_bin(venv) / ("python.exe" if sys.platform == "win32" else "python")


def _console_scripts(venv: Path, package: str) -> tuple[str, ...]:
    """The console scripts *package* declares, asked of the install itself.

    Read through the environment's own interpreter rather than by
    finding a metadata directory: a distribution's name on disk is
    normalised, and what a package calls itself is what the metadata
    answers to.
    """
    printed = read_version(
        [
            str(_venv_python(venv)),
            "-c",
            "import importlib.metadata as m, json;"
            f" print(json.dumps(sorted(e.name for e in m.distribution({package!r})"
            ".entry_points if e.group == 'console_scripts')))",
        ]
    )
    for line in reversed(printed.splitlines()):
        try:
            found = json.loads(line)
        except ValueError:
            continue
        if isinstance(found, list):
            return tuple(str(name) for name in found)
    return ()


#: The file in a Python tool's venv that records the interpreter the
#: venv last ran on, so a probe asks the interpreter again only when
#: that interpreter's file changed.
RAN_ON = ".toolroom-ran-on"


def _made_with(venv: Path) -> str:
    """The `major.minor` *venv* was made with, by its `pyvenv.cfg`; empty if unknown."""
    try:
        text = (venv / "pyvenv.cfg").read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() in ("version_info", "version"):
            parts = value.strip().split(".")
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                return f"{parts[0]}.{parts[1]}"
    return ""


def _interpreter_stamp(venv: Path) -> str:
    """The file *venv*'s interpreter resolves to, with its size and time.

    On Windows the venv's interpreter is a launcher that stays as it
    is when the interpreter it starts changes, so that interpreter,
    named by `home` in `pyvenv.cfg`, is stamped as well.

    Raises:
        OSError: when the interpreter no longer exists.
    """
    targets = [_venv_python(venv).resolve(strict=True)]
    if sys.platform == "win32":
        home = ""
        with contextlib.suppress(OSError):
            for line in (venv / "pyvenv.cfg").read_text(encoding="utf-8").splitlines():
                key, _, value = line.partition("=")
                if key.strip() == "home":
                    home = value.strip()
        base = Path(home) / "python.exe"
        if home and base.is_file():
            targets.append(base.resolve())
    lines: list[str] = []
    for target in targets:
        stats = target.stat()
        lines.append(f"{target}\t{stats.st_size}\t{stats.st_mtime_ns}")
    return "\n".join(lines) + "\n"


def _stale_venv(venv: Path) -> str:
    """Why *venv* no longer runs on the interpreter it was made with; empty if it does.

    A venv links to an interpreter outside the store, found by a name
    the machine can point elsewhere: an operating system upgrade moves
    `/usr/bin/python3` from 3.12 to 3.14, and a venv made on 3.12 then
    starts on 3.14, which reads none of its packages. The venv's
    `pyvenv.cfg` records the version it was made with; the interpreter
    is asked its own only when its file changed since the last answer
    recorded in `RAN_ON`, so an unchanged venv costs a stat. A venv
    with no recorded version is not judged.
    """
    made = _made_with(venv)
    if not made:
        return ""
    python = _venv_python(venv)
    try:
        stamp = _interpreter_stamp(venv)
    except OSError:
        return f"it was made with Python {made}, and its interpreter {python} is gone"
    marker = venv / RAN_ON
    with contextlib.suppress(OSError):
        if marker.read_text(encoding="utf-8") == stamp:
            return ""
    runs = _version_in(
        read_version(
            [str(python), "-c", "import sys; print('%d.%d' % sys.version_info[:2])"]
        )
    )
    if runs != made:
        now = f"starts Python {runs}" if runs else "does not start"
        return f"it was made with Python {made}, and its interpreter {python} now {now}"
    with contextlib.suppress(OSError):
        marker.write_text(stamp, encoding="utf-8")
    return ""


def _tool_venvs(tool_dir: Path) -> tuple[Path, ...]:
    """The venvs a `pypi` tool's directory holds: a graph's own, or uv's tool venvs."""
    venvs = [tool_dir / "venv"]
    tools = tool_dir / "tools"
    if tools.is_dir():
        venvs.extend(sorted(path for path in tools.iterdir() if path.is_dir()))
    return tuple(venv for venv in venvs if (venv / "pyvenv.cfg").is_file())


def _launchers(bin_dir: Path) -> tuple[str, ...]:
    """The entry points an installer wrote under *bin_dir*, install-relative."""
    if not bin_dir.is_dir():
        return ()
    return tuple(
        f"bin/{path.name}"
        for path in sorted(bin_dir.iterdir())
        if path.is_file() or path.is_symlink()
    )


def _package_bins(tool_dir: Path, package: str) -> list[str]:
    """The commands *package* declares in its own manifest, in name order.

    npm fills `node_modules/.bin` with every installed package's
    commands, a dependency's among them; what belongs on PATH is the
    tool's own, which its manifest names. An unreadable manifest
    answers with nothing and the caller falls back to what was
    written.
    """
    manifest = tool_dir / "node_modules" / package / "package.json"
    try:
        declared = json.loads(manifest.read_text(encoding="utf-8")).get("bin")
    except (OSError, ValueError):
        return []
    if isinstance(declared, str):
        return [package.rsplit("/", 1)[-1]]
    if isinstance(declared, dict):
        return sorted(str(one) for one in declared)
    return []


def _delegated(entry_points: tuple[str, ...]) -> Deployment:
    """The deployment a delegated kind reports: its launchers under `bin`."""
    return Deployment(
        "", "", "", "", "", entry_points, ("bin",) if entry_points else (), {}, {}, ()
    )


def _system_deployment(entry_points: tuple[str, ...]) -> Deployment:
    """The deployment a system/host probe reports: executable directly in `tool_dir`."""
    return Deployment(
        "", "", "", "", "", entry_points, (".",) if entry_points else (), {}, {}, ()
    )


def _symlink(target: Path, link: Path) -> None:
    os.symlink(target, link)


symlink: Callable[[Path, Path], None] = _symlink
"""Makes a symlink. A variable, so a test forces the launcher fallback
where the platform would have allowed the link."""


class DamagedView(NamedTuple):
    """A view the disk no longer holds whole: tool, version, the paths missing."""

    name: str
    version: str
    missing: tuple[str, ...]
    deployment: str = ""


def _tool_key(name: str, version: str, deployment: Deployment) -> str:
    """Ref key under `TOOLS` for *name* at *version* and *deployment*."""
    return f"{name}@{version}-{short_digest(deployment.digest())}"


def _parse_view_name(dirname: str) -> tuple[str, str, str] | None:
    """Split a view directory name into ``(name, version, deployment_short)``."""
    if "@" not in dirname:
        return None
    name, _, tail = dirname.rpartition("@")
    if not name or not tail:
        return None
    match = _DEPLOYMENT_VIEW_SUFFIX.match(tail)
    if match is not None:
        return name, match.group("version"), match.group("short")
    return name, tail, ""


def _view_intent(tool_dir: Path) -> Path:
    """Sibling marker written while the store is populating *tool_dir*."""
    return tool_dir.parent / f"{_VIEWING_PREFIX}{tool_dir.name}"


def _rmtree_writable(path: Path) -> None:
    """Remove directory *path* recursively, making read-only entries writable."""
    for entry in (path, *sorted(path.rglob("*"), key=lambda p: p.as_posix())):
        if entry.is_symlink():
            continue
        with contextlib.suppress(OSError):
            if entry.is_dir():
                entry.chmod(stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
            else:
                entry.chmod(stat.S_IWRITE | stat.S_IREAD)
    shutil.rmtree(path, ignore_errors=True)


def _graph_marker(graph: Path | None) -> str:
    """Completion marker value for a delegated install: graph digest or 'unpinned'."""
    if graph is None:
        return _UNPINNED_MARKER
    return str(digest_of(graph.read_bytes()))


def _write_delegated_marker(tool_dir: Path, marker: str) -> None:
    """Atomically write *marker* to *tool_dir*'s completion marker file."""
    tmp = tool_dir / f"{DELEGATED_MARKER}.{uuid.uuid4().hex[:8]}"
    tmp.write_text(f"{marker}\n", encoding="utf-8")
    os.replace(tmp, tool_dir / DELEGATED_MARKER)


def _fresh_delegated_bin(tool_dir: Path) -> Path:
    """Wipe any partial *tool_dir* and return a fresh `bin` directory inside it."""
    shutil.rmtree(tool_dir, ignore_errors=True)
    bin_dir = tool_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    return bin_dir


class Store:
    """The tool store: a home's objects, refs and views, driven by specs.

    Args:
        home: The store's directories.
        host: The host key installs follow; the running machine's by
            default.
        sources: The tiers consulted before the origin, in order: a
            folder or an HTTP base in strongroom's layout.
        offline: Never reach an origin; a miss fails closed.
        strict_sources: Disable upstream origin fallback; require *sources*
            to be non-empty and serve every artifact.
        progress: Receives every event.
    """

    def __init__(
        self,
        home: Home,
        *,
        host: str = "",
        sources: Iterable[Source] = (),
        offline: bool = False,
        strict_sources: bool = False,
        progress: Progress = silent,
    ) -> None:
        self.home: Home = home
        self.host: str = host or _default_host()
        if self.host not in HOSTS:
            raise StoreError(
                f"host {self.host!r} is not one of {', '.join(HOSTS)}",
                code="invalid_host",
            )
        self.sources: tuple[Source, ...] = tuple(sources)
        self.offline: bool = offline
        self.strict_sources: bool = strict_sources
        if self.strict_sources and not self.sources:
            raise StoreError(
                "strict-sources is enabled but [toolroom] sources is empty;"
                " configure at least one mirror",
                code="strict_sources_empty",
            )
        if progress is silent:
            self._progress: Progress = silent
        else:
            progress_lock = threading.Lock()

            def _locked_progress(event: Event) -> None:
                with progress_lock:
                    progress(event)

            self._progress = _locked_progress
        self._objects: ObjectStore = home.open_store(
            sources=self.sources, offline=offline
        )

    @property
    def objects(self) -> ObjectStore:
        """The strongroom store underneath."""
        return self._objects

    # --- ensure ------------------------------------------------------------

    def probe(
        self, record: Record, version: str, *, graph: Path | None = None
    ) -> Ensured | None:
        """The tool version when it is present here, else None; no source is consulted.

        Present means the ref names a tree made from this host's
        deployment and a view of it was made at the tool's directory;
        for a delegated kind, that its installer's directory holds a
        complete install matching *graph*. Whether the view's files are
        all still on disk is `audit`'s question, asked by `fm doctor`
        and not on every sync.

        Raises:
            RecordError: for a version the record does not track, or a
                version without this host.
        """
        if record.kind not in DOWNLOAD_KINDS:
            return self._probe_delegated(record.name, record.kind, version, graph=graph)
        deployment = resolve(record, version, self.host)
        return self._probe_download(record.name, version, deployment)

    def ensure(
        self,
        record: Record,
        version: str,
        *,
        runtime: Path | None = None,
        installer: Path | None = None,
        graph: Path | None = None,
    ) -> Ensured:
        """Supply the tool at *version* as its record resolves it on this host.

        *runtime* is the executable of the runtime a delegated record
        names (`python` for `pypi`, `node`/`bun` for `npm`, `dotnet` for
        `dotnet`), supplied by the caller first. *installer* is the
        locked installer executable (`uv` for `pypi`). *graph* is the
        resolved set the lock pins for this version, which a delegated
        kind installs instead of resolving.

        Raises:
            RecordError: for a version the record does not track, or a
                version without this host.
            StoreError: as `supply` raises.
        """
        deployment = (
            resolve(record, version, self.host)
            if record.kind in DOWNLOAD_KINDS
            else None
        )
        return self.supply(
            record.name,
            record.kind,
            version,
            deployment,
            package=record.package,
            min_version=record.min_version,
            runtime=record.runtime,
            runtime_exe=runtime,
            installer_exe=installer,
            graph=graph,
            version_args=record.version_args,
        )

    def supply(
        self,
        name: str,
        kind: str,
        version: str,
        deployment: Deployment | None = None,
        *,
        package: str = "",
        min_version: str = "",
        runtime: str = "",
        runtime_exe: Path | None = None,
        installer_exe: Path | None = None,
        graph: Path | None = None,
        env_bin: Path | None = None,
        constraints: tuple[Constraint, ...] = (),
        version_args: tuple[str, ...] = (),
        exclude_path_dirs: tuple[Path, ...] = (),
        entry_points: tuple[str, ...] = (),
        materialize_view: bool = True,
    ) -> Ensured:
        """Supply *name* at *version* from *deployment* or through its installer.

        A `download` lands its artifact by the deployment's digest,
        extracts it, collects it as a tree and views it. A `pypi` tool
        is installed through *installer_exe* (the locked `uv`) and
        *runtime_exe* (the locked `python`) into its own directory under
        the home, *package* naming what uv installs when it differs from
        the tool's name, and its launchers are the entry points. An
        `npm` tool is installed the same way through *runtime_exe*, the
        executable of the runtime *runtime* names, node unless it says
        bun, which the caller supplied first: npm run on node, or bun's
        own installer. Its launchers start with `#!/usr/bin/env node`,
        which the runtime answers on the caller's PATH, bun through the
        `node` shim its record declares. A `dotnet` tool is installed
        the same way through *runtime_exe*, the dotnet SDK's own
        executable, with `dotnet tool install --tool-path` into its
        own directory; its launchers are the shims the SDK writes,
        which find the runtime through `DOTNET_ROOT`, the SDK
        record's own environment. A `system` tool is the machine's own
        tool, found on PATH and held to *min_version*. An `env` tool is
        probed inside *env_bin* against *min_version* without writing
        anything under the store.

        One process at a time supplies a version: the supply holds the
        version's lock in the home while it works, and a second supply
        waits for it, saying so through the progress, then finds the
        version present.

        Raises:
            StoreError: for a kind the store cannot supply, a downloaded
                kind with no deployment, a `pypi` tool missing locked
                `uv`/`python`, an `npm` tool with no runtime handed over
                or a node with no npm beside it, a miss while offline, a
                mismatch at a tier, an archive that will not extract, an
                installer that failed or placed a launcher outside the
                tool's directory, a system or env tool missing or below
                its floor, or a ref already naming another tree.
        """
        if kind == "env":
            return self._supply_env(
                name,
                version,
                min_version,
                env_bin,
                package=package,
                constraints=constraints,
            )
        waiting = partial(
            self._progress, Event(name, version, "wait", "another process supplies it")
        )
        lock_key: Digest | str = ""
        if deployment is not None:
            lock_key = deployment.digest()
        elif graph is not None:
            try:
                lock_key = _graph_marker(graph)
            except OSError as error:
                raise StoreError(
                    f"{name} {version}: graph file {graph} cannot be read ({error})",
                    code="graph_unreadable",
                ) from None
        with exclusive(self.home.lock(name, version, lock_key), waiting=waiting):
            return self._supply(
                name,
                kind,
                version,
                deployment,
                package=package,
                min_version=min_version,
                runtime=runtime,
                runtime_exe=runtime_exe,
                installer_exe=installer_exe,
                graph=graph,
                constraints=constraints,
                version_args=version_args,
                exclude_path_dirs=exclude_path_dirs,
                entry_points=entry_points,
                materialize_view=materialize_view,
            )

    def supply_many(
        self,
        requests: Iterable[SupplyRequest],
        *,
        max_workers: int = DEFAULT_WORKERS,
    ) -> tuple[SupplyResult, ...]:
        """Supply every request in *requests* concurrently, bounded by *max_workers*.

        A tool whose kind installs through a runtime or installer (`pypi`
        on `python` + `uv`, `npm` on `node` or `bun`, `dotnet` on
        `dotnet`) waits until those dependencies finish when they are in
        the same batch and no pre-resolved executable was handed over;
        every other tool starts right away. One failure records its
        reason in its `SupplyResult` and lets the remaining supplies
        finish. Outcomes return in *requests*' order.

        Raises:
            ValueError: when *max_workers* is below 1.
        """
        if max_workers < 1:
            raise ValueError(f"max_workers must be at least 1, got {max_workers}")
        items = tuple(requests)
        if not items:
            return ()
        in_batch = {req.name for req in items}
        ready: list[int] = []
        dependents: dict[str, list[int]] = {}
        remaining_deps: dict[int, set[str]] = {}
        for idx, req in enumerate(items):
            deps: set[str] = set()
            if req.kind == "pypi":
                if req.runtime_exe is None:
                    deps.add("python")
                if req.installer_exe is None:
                    deps.add("uv")
            elif req.kind == "npm" and req.runtime_exe is None:
                deps.add(req.runtime or "node")
            elif req.kind == "dotnet" and req.runtime_exe is None:
                deps.add("dotnet")
            active_deps = {dep for dep in deps if dep in in_batch and dep != req.name}
            if active_deps:
                remaining_deps[idx] = active_deps
                for dep in active_deps:
                    dependents.setdefault(dep, []).append(idx)
            else:
                ready.append(idx)

        results: list[SupplyResult | None] = [None] * len(items)
        tool_exes: dict[str, Path] = {}

        def _resolved_exes(req: SupplyRequest) -> tuple[Path | None, Path | None]:
            rt_exe = req.runtime_exe
            inst_exe = req.installer_exe
            if req.kind == "pypi":
                if rt_exe is None:
                    rt_exe = tool_exes.get("python")
                if inst_exe is None:
                    inst_exe = tool_exes.get("uv")
            elif req.kind == "npm":
                rt_exe = tool_exes.get(req.runtime or "node")
            else:
                rt_exe = tool_exes.get("dotnet")
            return rt_exe, inst_exe

        def _run(
            idx: int,
            req: SupplyRequest,
            resolved_rt: Path | None,
            resolved_inst: Path | None,
        ) -> tuple[int, SupplyResult]:
            try:
                ensured = self.supply(
                    req.name,
                    req.kind,
                    req.version,
                    req.deployment,
                    package=req.package,
                    min_version=req.min_version,
                    runtime=req.runtime,
                    runtime_exe=resolved_rt,
                    installer_exe=resolved_inst,
                    graph=req.graph,
                    env_bin=req.env_bin,
                    constraints=req.constraints,
                    version_args=req.version_args,
                    exclude_path_dirs=req.exclude_path_dirs,
                    entry_points=req.entry_points,
                    materialize_view=req.materialize_view,
                )
            except PolicyDenied:
                raise
            except (StoreError, StrongroomError, OSError) as error:
                return idx, SupplyResult(req.name, None, str(error))
            return idx, SupplyResult(req.name, ensured)

        workers = min(max_workers, len(items))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            in_flight: set[concurrent.futures.Future[tuple[int, SupplyResult]]] = {
                pool.submit(
                    _run,
                    idx,
                    items[idx],
                    items[idx].runtime_exe,
                    items[idx].installer_exe,
                )
                for idx in ready
            }
            while in_flight:
                done, in_flight = concurrent.futures.wait(
                    in_flight, return_when=concurrent.futures.FIRST_COMPLETED
                )
                for future in done:
                    try:
                        idx, outcome = future.result()
                    except PolicyDenied:
                        for pending in in_flight:
                            pending.cancel()
                        raise
                    results[idx] = outcome
                    name = items[idx].name
                    if (
                        outcome.ensured is not None
                        and outcome.ensured.deployment.entry_points
                    ):
                        tool_exes[name] = (
                            outcome.ensured.tool_dir
                            / outcome.ensured.deployment.entry_points[0]
                        )
                    for dep_idx in dependents.pop(name, ()):
                        waiting_on = remaining_deps[dep_idx]
                        waiting_on.discard(name)
                        if not waiting_on:
                            dep_req = items[dep_idx]
                            rt_exe, inst_exe = _resolved_exes(dep_req)
                            in_flight.add(
                                pool.submit(_run, dep_idx, dep_req, rt_exe, inst_exe)
                            )
        return tuple(item for item in results if item is not None)

    def _supply(
        self,
        name: str,
        kind: str,
        version: str,
        deployment: Deployment | None,
        *,
        package: str,
        min_version: str,
        runtime: str,
        runtime_exe: Path | None,
        installer_exe: Path | None = None,
        graph: Path | None,
        constraints: tuple[Constraint, ...] = (),
        version_args: tuple[str, ...] = (),
        exclude_path_dirs: tuple[Path, ...] = (),
        entry_points: tuple[str, ...] = (),
        materialize_view: bool = True,
    ) -> Ensured:
        if kind in DOWNLOAD_KINDS:
            if deployment is None:
                raise StoreError(
                    f"{name}: a {kind} needs its deployment to be supplied",
                    code="deployment_required",
                )
            return self._supply_download(
                name,
                kind,
                version,
                deployment,
                materialize_view=materialize_view,
            )
        if kind == "pypi":
            if installer_exe is None:
                raise StoreError(
                    f"{name}: a pypi tool needs uv; lock uv first, and hand its"
                    " executable over",
                    code="missing_installer",
                )
            if runtime_exe is None:
                raise StoreError(
                    f"{name}: a pypi tool needs python; lock python first, and hand"
                    " its executable over",
                    code="missing_runtime",
                )
            return self._supply_uv_tool(
                name,
                version,
                package or name,
                graph,
                uv_exe=installer_exe,
                python_exe=runtime_exe,
            )
        if kind == "npm":
            runs_on = runtime or "node"
            if runtime_exe is None:
                raise StoreError(
                    f"{name}: an npm tool needs {runs_on}; lock {runs_on} first, and"
                    " hand its executable over",
                    code="missing_runtime",
                )
            return self._supply_npm(
                name, version, package or name, runs_on, runtime_exe, graph
            )
        if kind == "dotnet":
            if runtime_exe is None:
                raise StoreError(
                    f"{name}: a dotnet tool needs dotnet; lock dotnet first, and"
                    " hand its executable over",
                    code="missing_runtime",
                )
            return self._supply_dotnet(name, version, package or name, runtime_exe)
        if kind == "system":
            return self._supply_system(
                name,
                version,
                min_version,
                constraints,
                package=package,
                version_args=version_args,
                exclude_path_dirs=exclude_path_dirs,
                entry_points=entry_points,
            )
        raise StoreError(
            f"{name}: kind {kind!r} is delegated to its tool and not supplied"
            " through the store yet",
            code="unsupported_kind",
        )

    def _probe_download(
        self,
        name: str,
        version: str,
        deployment: Deployment,
        *,
        materialize_view: bool = True,
    ) -> Ensured | None:
        dep_digest = deployment.digest()
        tool_dir = self.home.tool_dir(name, version, dep_digest)
        key = _tool_key(name, version, deployment)
        tree = self._objects.ref(TOOLS, key)
        if tree is None:
            return None
        if materialize_view and (
            self._view_of(tool_dir) is None or not tool_dir.is_dir()
        ):
            return None
        # The tree is present for this deployment alone: a ref made from
        # another layout of the version, or one that recorded none, is
        # behind the catalogue and supplied again.
        made_from = self._objects.record(TOOLS, key)
        if made_from is None or made_from.meta.get(DEPLOYMENT) != str(dep_digest):
            return None
        if not materialize_view and self._objects.state(tree) != "present":
            return None
        return Ensured(name, version, False, tool_dir, deployment, tree)

    def _supply_download(
        self,
        name: str,
        kind: str,
        version: str,
        deployment: Deployment,
        *,
        materialize_view: bool = True,
    ) -> Ensured:
        self._progress(Event(name, version, "probe"))
        present = self._probe_download(
            name, version, deployment, materialize_view=materialize_view
        )
        if present is not None:
            return present
        dep_digest = deployment.digest()
        key = _tool_key(name, version, deployment)
        tool_dir = self.home.tool_dir(name, version, dep_digest)
        existing_tree = self._objects.ref(TOOLS, key)
        existing_record = self._objects.record(TOOLS, key)
        if (
            materialize_view
            and existing_tree is not None
            and existing_record is not None
            and existing_record.meta.get(DEPLOYMENT) == str(dep_digest)
        ):
            # Re-materialise the view locally from store/objects/ with zero
            # network calls (for example after restoring a CI cache that
            # archived store/ without tools/).
            try:
                self._populate_view(name, version, existing_tree, tool_dir)
            except (ErasedObject, IntegrityError, MissingObject):
                pass
            else:
                self._progress(Event(name, version, "install", str(existing_tree)))
                return Ensured(name, version, True, tool_dir, deployment, existing_tree)
        digest = Digest("sha256", deployment.sha256)
        scratch = self._scratch(name, version)
        try:
            self.stage(name, kind, version, deployment, scratch)
            self._progress(Event(name, version, "install", str(digest)))
            _apply_renames(name, version, deployment, scratch)
            _apply_shims(name, version, deployment, scratch)
            _require_entry_points(name, version, self.host, deployment, scratch)
            executables = _resolved_executables(deployment, scratch)
            _annotate_modes(executables, scratch)
            tree = self._objects.collect(
                scratch,
                sorted(entry.name for entry in scratch.iterdir()),
                executable=executables,
            )
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        current = self._objects.ref(TOOLS, key)
        made_from = self._objects.record(TOOLS, key)
        produced: dict[str, cbor.Value] = {DEPLOYMENT: str(dep_digest)}
        if (
            current != tree.digest()
            or made_from is None
            or made_from.meta.get(DEPLOYMENT) != produced[DEPLOYMENT]
        ):
            self._objects.set_ref(
                TOOLS, key, tree.digest(), previous=current, by=BY, meta=produced
            )
        if materialize_view:
            self._populate_view(name, version, tree.digest(), tool_dir)
        return Ensured(name, version, True, tool_dir, deployment, tree.digest())

    def overlay_ensured(self, base: Ensured, overlays: Sequence[Ensured]) -> Ensured:
        """Overlay *overlays*' Strongroom trees onto *base* and materialise one view."""
        if not overlays:
            return base
        if base.tree is None or any(ov.tree is None for ov in overlays):
            raise StoreError(
                f"{base.name}: overlay_ensured requires store-backed download trees",
                code="deployment_required",
            )
        ordered_overlays = sorted(overlays, key=lambda item: item.name)
        composite_digest = digest_of(
            cbor.encode(
                {
                    "base": [
                        base.name,
                        base.version,
                        str(base.deployment.digest()),
                    ],
                    "overlays": [
                        [ov.name, str(ov.deployment.digest())]
                        for ov in ordered_overlays
                    ],
                }
            )
        )
        key = f"{base.name}@{base.version}-{short_digest(composite_digest)}"
        tool_dir = self.home.tool_dir(base.name, base.version, composite_digest)
        waiting = partial(
            self._progress,
            Event(base.name, base.version, "wait", "another process overlays it"),
        )
        with exclusive(
            self.home.lock(base.name, base.version, composite_digest),
            waiting=waiting,
        ):
            existing_tree = self._objects.ref(TOOLS, key)
            made_from = self._objects.record(TOOLS, key)
            if (
                existing_tree is not None
                and made_from is not None
                and made_from.meta.get(DEPLOYMENT) == str(composite_digest)
            ):
                if self._view_of(tool_dir) is not None and tool_dir.is_dir():
                    return Ensured(
                        base.name,
                        base.version,
                        base.installed or any(ov.installed for ov in ordered_overlays),
                        tool_dir,
                        base.deployment,
                        existing_tree,
                    )
                if self._objects.state(existing_tree) == "present":
                    self._populate_view(
                        base.name, base.version, existing_tree, tool_dir
                    )
                    self._progress(
                        Event(base.name, base.version, "install", str(existing_tree))
                    )
                    return Ensured(
                        base.name,
                        base.version,
                        True,
                        tool_dir,
                        base.deployment,
                        existing_tree,
                    )
            adapter = EngineBlockStore(self._objects.engine)
            merged_raw = bytes.fromhex(base.tree.encoded)
            for ov in ordered_overlays:
                assert ov.tree is not None
                _, merged_raw = _overlay_directory_nodes(
                    adapter, merged_raw, bytes.fromhex(ov.tree.encoded)
                )
            merged_tree = Digest("sha256", merged_raw.hex())
            current = self._objects.ref(TOOLS, key)
            produced: dict[str, cbor.Value] = {DEPLOYMENT: str(composite_digest)}
            self._objects.set_ref(
                TOOLS, key, merged_tree, previous=current, by=BY, meta=produced
            )
            self._populate_view(base.name, base.version, merged_tree, tool_dir)
            self._progress(Event(base.name, base.version, "install", str(merged_tree)))
            return Ensured(
                base.name,
                base.version,
                True,
                tool_dir,
                base.deployment,
                merged_tree,
            )

    def _populate_view(
        self, name: str, version: str, tree_digest: Digest, tool_dir: Path
    ) -> None:
        """Populate *tool_dir* from *tree_digest*, recovering interrupted views."""
        intent = _view_intent(tool_dir)
        stale = self._view_of(tool_dir)
        if stale is not None:
            # A view the store made, of an old tree or since damaged:
            # dropped through its record, which removes only what the
            # store created, then filled again.
            self._objects.drop_view(stale.id)
            intent.unlink(missing_ok=True)
        elif intent.is_file():
            # A previous view fill was interrupted before its view
            # record was written; the intent marker proves the store
            # created this partial directory.
            _rmtree_writable(tool_dir)
            intent.unlink(missing_ok=True)
        if tool_dir.exists() and any(tool_dir.iterdir()):
            raise StoreError(
                f"{name} {version}: {tool_dir} exists and is not the store's"
                " view; the store never removes what it did not create",
                code="view_conflict",
            )
        tool_dir.parent.mkdir(parents=True, exist_ok=True)
        intent.write_text(str(tree_digest), encoding="utf-8")
        try:
            self._objects.view(tree_digest, tool_dir)
        except BaseException:
            if self._view_of(tool_dir) is None and tool_dir.exists():
                _rmtree_writable(tool_dir)
            intent.unlink(missing_ok=True)
            raise
        intent.unlink(missing_ok=True)

    def stage(
        self,
        name: str,
        kind: str,
        version: str,
        deployment: Deployment,
        into: Path,
        *,
        exclude: bool = True,
    ) -> tuple[str, ...]:
        """Land *deployment*'s artifact and unpack it into *into*, installing nothing.

        The artifact comes from the tiers and, unless offline, the
        origin; an archive is extracted and its declared root hoisted,
        a bare file saved as its `file`, and with *exclude* the
        deployment's exclusion patterns are applied. No entry point is
        required, no shim is made, no tree is collected and no ref is
        set: this is the look a check takes at a deployment for any
        host from any machine, and the first half of an install.

        Returns:
            Every member of the unpacked tree before exclusion, as
            install-relative forward-slashed paths, in name order.

        Raises:
            StoreError: for a miss while offline, a mismatch at a tier,
                an archive that will not extract, or a declared root
                the archive lacks.
        """
        into.mkdir(parents=True, exist_ok=True)
        if deployment.components:
            for comp in deployment.components:
                comp_digest = Digest("sha256", comp.sha256)
                comp_artifact = self._land(name, version, comp.url, comp_digest)
                comp_form = deployment.format or artifact_format(comp.url)
                with tempfile.TemporaryDirectory(
                    prefix="component-", dir=into.parent
                ) as sub:
                    sub_path = Path(sub) / "tree"
                    sub_path.mkdir()
                    self._unpack_archive(
                        name,
                        comp_artifact,
                        sub_path,
                        url=comp.url,
                        form=comp_form,
                        root=comp.root,
                    )
                    _merge_tree(sub_path, into)
            if deployment.root:
                _hoist_root(name, deployment.root, into)
        else:
            digest = Digest("sha256", deployment.sha256)
            artifact = self._land(name, version, deployment.url, digest)
            self._unpack(name, kind, deployment, artifact, into)
        members = tuple(sorted(p.relative_to(into).as_posix() for p in into.rglob("*")))
        if exclude:
            _exclude(deployment, into)
        return members

    # --- the delegated kinds --------------------------------------------------

    def _probe_delegated(
        self,
        name: str,
        kind: str,
        version: str,
        *,
        graph: Path | None = None,
    ) -> Ensured | None:
        if kind in ("pypi", "npm", "dotnet"):
            if graph is not None and not graph.is_file():
                return None
            marker = _graph_marker(graph)
            tool_dir = self._delegated_dir(name, kind, version, marker)
            try:
                recorded = (
                    (tool_dir / DELEGATED_MARKER).read_text(encoding="utf-8").strip()
                )
            except OSError:
                return None
            if recorded != marker:
                return None
            launchers = _launchers(tool_dir / "bin")
            if not launchers:
                return None
            return Ensured(name, version, False, tool_dir, _delegated(launchers), None)
        if kind == "system":
            found = shutil.which(name)
            if found is None:
                return None
            return Ensured(
                name,
                version,
                False,
                Path(found).parent,
                _system_deployment((Path(found).name,)),
                None,
            )
        return None

    def _delegated_dir(
        self, name: str, kind: str, version: str, graph_digest: str = ""
    ) -> Path:
        """Where a delegated kind's install lives: under `uv/`, `npm/` or `dotnet/`."""
        homes = {"pypi": self.home.uv, "npm": self.home.npm, "dotnet": self.home.dotnet}
        suffix = (
            f"-{short_digest(graph_digest)}"
            if graph_digest and graph_digest != _UNPINNED_MARKER
            else ""
        )
        return homes[kind] / "tools" / f"{name}@{version}{suffix}"

    def _supply_npm(
        self,
        name: str,
        version: str,
        package: str,
        runtime: str,
        exe: Path,
        graph: Path | None = None,
    ) -> Ensured:
        """Install *package* at *version* through the *runtime* at *exe*.

        With a *graph*, `npm ci` installs the recorded lockfile and
        resolves nothing; without one the runtime resolves as it did.

        On node, npm runs as `node npm-cli.js`, the script node ships
        beside itself, so the install needs no launcher of npm's own to
        resolve; the prefix is the tool's directory, whose `bin` npm
        fills with the launchers and whose `lib/node_modules` holds the
        package, and on a Windows host, where npm writes the launchers
        into the prefix itself, the prefix is the tool's `bin`. On bun,
        `BUN_INSTALL` names the tool's directory and `bun add --global`
        lands the launchers in its `bin`; the global project's
        `package.json` is made under the tool's directory first, since
        bun otherwise walks up from there and installs into the nearest
        project above it, a home directory's included. Either way the runtime's own
        directory heads the child's PATH, and a launcher that resolves
        outside the tool's directory is refused naming where it points,
        since the store runs nothing it did not place.
        """
        self._progress(Event(name, version, "probe"))
        effective_graph = graph
        marker = _graph_marker(effective_graph)
        present = self._probe_delegated(name, "npm", version, graph=effective_graph)
        if present is not None:
            if sys.platform == "win32" and not _has_windows_launcher(
                present.deployment.entry_points
            ):
                self._progress(
                    Event(name, version, "stale", "no Windows launcher in bin")
                )
                shutil.rmtree(present.tool_dir, ignore_errors=True)
            else:
                return present
        cli = npm_cli(exe) if runtime == "node" else None
        tool_dir = self._delegated_dir(name, "npm", version, marker)
        bin_dir = _fresh_delegated_bin(tool_dir)
        env = {
            "PATH": os.pathsep.join([str(exe.parent), os.environ.get("PATH", "")]),
            **npm_isolation_env(tool_dir),
        }
        if effective_graph is not None:
            if cli is not None:
                return self._supply_npm_graph(
                    name,
                    version,
                    package,
                    effective_graph,
                    tool_dir,
                    exe,
                    cli,
                    env,
                    marker,
                )
            return self._supply_bun_graph(
                name, version, package, effective_graph, tool_dir, exe, env, marker
            )
        if cli is not None:
            prefix = bin_dir if self.host.startswith("windows") else tool_dir
            argv = [
                str(exe),
                str(cli),
                "install",
                "--global",
                f"--prefix={prefix}",
                f"{package}@{version}",
            ]
        else:
            argv = [str(exe), "add", "--global", f"{package}@{version}"]
            env["BUN_INSTALL"] = str(tool_dir)
            bun_global_project(tool_dir)
        self._progress(Event(name, version, "install", " ".join(argv)))
        code = run_installer(argv, env)
        launchers = _launchers(bin_dir)
        if code != 0 or not launchers:
            shutil.rmtree(tool_dir, ignore_errors=True)
            raise StoreError(
                f"{name} {version}: `{' '.join(argv)}` exited {code} and left"
                f" {'no launcher' if code == 0 else 'nothing'} in {bin_dir}",
                code="installer_failed",
            )
        inside = tool_dir.resolve()
        for launcher in launchers:
            target = (tool_dir / launcher).resolve()
            if inside not in target.parents:
                shutil.rmtree(tool_dir, ignore_errors=True)
                raise StoreError(
                    f"{name} {version}: {runtime} placed {launcher} outside"
                    f" {tool_dir}, at {target}; the store runs nothing it did not"
                    " place",
                    code="path_escape",
                )
        _write_delegated_marker(tool_dir, marker)
        return Ensured(name, version, True, tool_dir, _delegated(launchers), None)

    def _supply_dotnet(
        self, name: str, version: str, package: str, exe: Path
    ) -> Ensured:
        """Install *package* at *version* through the dotnet at *exe*.

        `dotnet tool install --tool-path` writes the tool's shim into
        the directory named and the package under `.store` beside it,
        so the directory named is the tool's `bin`. No graph: a .NET
        tool package carries its dependencies, and the version pins
        the whole. The SDK's first-run work and telemetry are off for
        the install, and `DOTNET_ROOT` points it at its own runtime;
        the shim finds the runtime the same way at run time, through
        the SDK record's environment.
        """
        self._progress(Event(name, version, "probe"))
        present = self._probe_delegated(name, "dotnet", version)
        if present is not None:
            return present
        tool_dir = self._delegated_dir(name, "dotnet", version)
        bin_dir = _fresh_delegated_bin(tool_dir)
        root = exe.parent
        nuget_cfg = _write_minimal_nuget_config(tool_dir)
        env = {
            "PATH": os.pathsep.join([str(root), os.environ.get("PATH", "")]),
            "DOTNET_ROOT": str(root),
            "DOTNET_CLI_HOME": str(tool_dir),
            "DOTNET_NOLOGO": "1",
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
            "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1",
        }
        argv = [
            str(exe),
            "tool",
            "install",
            package,
            "--version",
            version,
            "--tool-path",
            str(bin_dir),
            "--configfile",
            str(nuget_cfg),
        ]
        self._progress(Event(name, version, "install", " ".join(argv)))
        code = run_installer_in(argv, env, tool_dir)
        launchers = _launchers(bin_dir)
        if code != 0 or not launchers:
            shutil.rmtree(tool_dir, ignore_errors=True)
            raise StoreError(
                f"{name} {version}: `{' '.join(argv)}` exited {code} and left"
                f" {'no launcher' if code == 0 else 'nothing'} in {bin_dir}",
                code="installer_failed",
            )
        _write_delegated_marker(tool_dir, _UNPINNED_MARKER)
        return Ensured(name, version, True, tool_dir, _delegated(launchers), None)

    def _supply_uv_tool(
        self,
        name: str,
        version: str,
        package: str,
        graph: Path | None = None,
        *,
        uv_exe: Path,
        python_exe: Path,
    ) -> Ensured:
        """Install *package* at *version* through locked *uv_exe* and *python_exe*.

        With a *graph*, the resolved set is the answer and no
        resolution happens here: uv installs it into a virtual
        environment of the tool's own with every artifact checked
        against the graph, and the package's own console scripts,
        read from its metadata, are placed in `bin` beside it. A
        dependency's scripts stay where they are, so a tool's
        directory offers the tool and nothing else.

        Without one, uv resolves and installs as it did, which is what
        a tool locked before a graph was written for it gets, and its
        launchers are uv's own.

        An install whose venv no longer runs on the interpreter it was
        made with is not present: the progress names why, and it is
        removed and installed again.
        """
        self._progress(Event(name, version, "probe"))
        marker = _graph_marker(graph)
        present = self._probe_delegated(name, "pypi", version, graph=graph)
        if present is not None:
            stale = next(
                (why for why in map(_stale_venv, _tool_venvs(present.tool_dir)) if why),
                "",
            )
            if not stale:
                return present
            self._progress(Event(name, version, "stale", stale))
            shutil.rmtree(present.tool_dir, ignore_errors=True)
        tool_dir = self._delegated_dir(name, "pypi", version, marker)
        bin_dir = _fresh_delegated_bin(tool_dir)
        if graph is not None:
            return self._supply_uv_graph(
                name,
                version,
                package,
                graph,
                tool_dir,
                marker,
                uv_exe=uv_exe,
                python_exe=python_exe,
            )
        argv = [
            str(uv_exe),
            "tool",
            "install",
            "--no-config",
            f"--python={python_exe}",
            "--no-python-downloads",
            f"{package}=={version}",
        ]
        if self.offline:
            argv.append("--offline")
        self._progress(Event(name, version, "install", " ".join(argv)))
        code = run_installer(
            argv,
            {
                "UV_TOOL_DIR": str(tool_dir / "tools"),
                "UV_TOOL_BIN_DIR": str(bin_dir),
            },
        )
        launchers = _launchers(bin_dir)
        if code != 0 or not launchers:
            shutil.rmtree(tool_dir, ignore_errors=True)
            raise StoreError(
                f"{name} {version}: `{' '.join(argv)}` exited {code} and left"
                f" {'no launcher' if code == 0 else 'nothing'} in {bin_dir}",
                code="installer_failed",
            )
        _write_delegated_marker(tool_dir, marker)
        return Ensured(name, version, True, tool_dir, _delegated(launchers), None)

    def _supply_npm_graph(
        self,
        name: str,
        version: str,
        package: str,
        graph: Path,
        tool_dir: Path,
        node: Path,
        cli: Path,
        env: dict[str, str],
        marker: str,
    ) -> Ensured:
        """Install the recorded lockfile with `npm ci`; the tool.

        `npm ci` installs a lockfile and resolves nothing: it refuses
        one that disagrees with the manifest beside it, and checks
        every package against the integrity the lockfile records. The
        launchers it writes are under `node_modules/.bin`, and the
        tool's own are copied to `bin`, which is what reaches PATH.

        Raises:
            StoreError: when the install refuses, a graph the runtime
                has no build for being the usual reason, naming the
                graph and what resolves it again.
        """
        (tool_dir / "package.json").write_text(
            json.dumps(
                {
                    "name": f"{name}-tool",
                    "version": "0.0.0",
                    "private": True,
                    "dependencies": {package: version},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (tool_dir / "package-lock.json").write_bytes(graph.read_bytes())
        argv = [str(node), str(cli), "ci", "--no-audit", "--no-fund"]
        self._progress(Event(name, version, "install", " ".join(argv)))
        code = run_installer_in(argv, env, tool_dir)
        made = tool_dir / "node_modules" / ".bin"
        found = _launchers(made)
        if code != 0 or not found:
            shutil.rmtree(tool_dir, ignore_errors=True)
            raise StoreError(
                f"{name} {version}: `{' '.join(argv)}` exited {code} and left"
                f" {'no launcher' if code == 0 else 'nothing'} in {made}; the graph"
                f" at {graph} is what this version installs, so a runtime it has"
                f" no build for is the usual reason;"
                f" `toolroom lock --relock-graph={name}`"
                f" or `fm toolroom.lock --relock={name}` resolves it again",
                code="installer_failed",
            )
        bin_dir = tool_dir / "bin"
        wanted = _package_bins(tool_dir, package)
        names = wanted or [Path(one).name for one in found]
        if sys.platform == "win32" and not wanted:
            cmds = [one for one in names if one.lower().endswith(".cmd")]
            if cmds:
                names = cmds
        arch = "arm64" if self.host == "windows-arm64" else "x64"
        for script in names:
            if not _place_npm_bin(made, bin_dir, script, arch=arch):
                shutil.rmtree(tool_dir, ignore_errors=True)
                raise StoreError(
                    f"{name} {version}: {package} declares {script}, which the"
                    f" install did not write to {made}",
                    code="entry_point_missing",
                )
        _write_delegated_marker(tool_dir, marker)
        return Ensured(
            name, version, True, tool_dir, _delegated(_launchers(bin_dir)), None
        )

    def _supply_bun_graph(
        self,
        name: str,
        version: str,
        package: str,
        graph: Path,
        tool_dir: Path,
        bun: Path,
        env: dict[str, str],
        marker: str,
    ) -> Ensured:
        """Install the recorded `bun.lock` graph with `bun install --frozen-lockfile`.

        Raises:
            StoreError: when bun refuses the lockfile or leaves no launcher,
                naming the graph and how to relock it.
        """
        (tool_dir / "package.json").write_text(
            json.dumps(
                {
                    "name": f"{name}-tool",
                    "version": "0.0.0",
                    "private": True,
                    "dependencies": {package: version},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (tool_dir / "bun.lock").write_bytes(graph.read_bytes())
        bun_env = {**env, "BUN_INSTALL_CACHE_DIR": str(self.home.npm / "bun-cache")}
        argv = [str(bun), "install", "--frozen-lockfile", "--ignore-scripts"]
        self._progress(Event(name, version, "install", " ".join(argv)))
        code = run_installer_in(argv, bun_env, tool_dir)
        made = tool_dir / "node_modules" / ".bin"
        found = _launchers(made)
        if code != 0 or not found:
            shutil.rmtree(tool_dir, ignore_errors=True)
            raise StoreError(
                f"{name} {version}: `{' '.join(argv)}` exited {code} and left"
                f" {'no launcher' if code == 0 else 'nothing'} in {made}; the graph"
                f" at {graph} is what this version installs, so a runtime it has"
                f" no build for is the usual reason;"
                f" `toolroom lock --relock-graph={name}`"
                f" or `fm toolroom.lock --relock={name}` resolves it again",
                code="installer_failed",
            )
        bin_dir = tool_dir / "bin"
        wanted = _package_bins(tool_dir, package)
        names = wanted or [Path(one).name for one in found]
        if sys.platform == "win32" and not wanted:
            cmds = [one for one in names if one.lower().endswith(".cmd")]
            if cmds:
                names = cmds
        arch = "arm64" if self.host == "windows-arm64" else "x64"
        for script in names:
            if not _place_npm_bin(made, bin_dir, script, arch=arch):
                shutil.rmtree(tool_dir, ignore_errors=True)
                raise StoreError(
                    f"{name} {version}: {package} declares {script}, which the"
                    f" install did not write to {made}",
                    code="entry_point_missing",
                )
        _write_delegated_marker(tool_dir, marker)
        return Ensured(
            name, version, True, tool_dir, _delegated(_launchers(bin_dir)), None
        )

    def _supply_uv_graph(
        self,
        name: str,
        version: str,
        package: str,
        graph: Path,
        tool_dir: Path,
        marker: str,
        *,
        uv_exe: Path,
        python_exe: Path,
    ) -> Ensured:
        """Install the resolved graph into a venv of the tool's own; the tool.

        Every artifact is checked against the graph as it lands, and
        `--require-hashes` refuses an entry that carries no hash, so a
        partial graph cannot pass unnoticed. What reaches `bin` is the
        package's own console scripts and nothing else: the venv's bin
        also holds a dependency's scripts and the interpreter itself,
        which have no business on anyone's PATH.

        Raises:
            StoreError: when the venv cannot be made, when an artifact
                does not match the graph, or when the package declares
                no console script, each naming what to do about it.
        """
        venv = tool_dir / "venv"
        bin_dir = tool_dir / "bin"
        self._progress(Event(name, version, "install", str(graph)))
        made = [
            str(uv_exe),
            "venv",
            "--no-config",
            "--quiet",
            f"--python={python_exe}",
            "--no-python-downloads",
            str(venv),
        ]
        if run_installer(made, {}) != 0:
            shutil.rmtree(tool_dir, ignore_errors=True)
            raise StoreError(
                f"{name} {version}: `{' '.join(made)}` made no environment",
                code="installer_failed",
            )
        argv = [
            str(uv_exe),
            "pip",
            "install",
            "--no-config",
            "--quiet",
            f"--python={_venv_python(venv)}",
            "--no-python-downloads",
            "--require-hashes",
            "--requirements",
            str(graph),
        ]
        if self.offline:
            argv.append("--offline")
        code = run_installer(argv, {})
        if code != 0:
            shutil.rmtree(tool_dir, ignore_errors=True)
            raise StoreError(
                f"{name} {version}: `{' '.join(argv)}` exited {code}; the graph"
                f" at {graph} is what this version installs, so an artifact that"
                " does not match it, or a runtime it has no build for, is the"
                f" reason; `toolroom lock --relock-graph={name}` or"
                f" `fm toolroom.lock --relock={name}` resolves it again",
                code="installer_failed",
            )
        wanted = _console_scripts(venv, package)
        if not wanted:
            shutil.rmtree(tool_dir, ignore_errors=True)
            raise StoreError(
                f"{name} {version}: {package} declares no console script, so the"
                " install offers nothing to run",
                code="entry_point_missing",
            )
        scripts_dir = _venv_bin(venv)
        for script in wanted:
            source = _script_file(scripts_dir, script)
            if source is None:
                shutil.rmtree(tool_dir, ignore_errors=True)
                raise StoreError(
                    f"{name} {version}: {package} declares {script}, which its"
                    f" install did not write to {scripts_dir}",
                    code="entry_point_missing",
                )
            shutil.copy2(source, bin_dir / source.name)
        launchers = _launchers(bin_dir)
        _write_delegated_marker(tool_dir, marker)
        return Ensured(name, version, True, tool_dir, _delegated(launchers), None)

    def _supply_system(
        self,
        name: str,
        version: str,
        min_version: str,
        constraints: tuple[Constraint, ...] = (),
        *,
        package: str = "",
        version_args: tuple[str, ...] = (),
        exclude_path_dirs: tuple[Path, ...] = (),
        entry_points: tuple[str, ...] = (),
    ) -> Ensured:
        """The machine's own *name*, on PATH and matching *min_version*/*constraints*.

        The floor is whatever the caller holds the tool to: the record's
        own `min_version`, or the highest of that and the sites' floors,
        which the workshop passes. The locked *version* is the newest
        reading the stubs render for, not a version anyone installs, so
        no floor or constraints at all accepts whatever the machine has,
        a tool that prints no version included.
        """
        self._progress(Event(name, version, "probe"))
        filtered_path = _filtered_path(exclude_path_dirs)
        candidates = _probe_candidates(name, package=package, entry_points=entry_points)
        found: str | None = None
        for candidate in candidates:
            found = shutil.which(candidate, path=filtered_path)
            if found is not None:
                break
        if found is None:
            checked = ", ".join(candidates)
            raise StoreError(
                f"{name}: not on PATH (checked {checked}); a system tool is the"
                " machine's own and the store installs nothing for it",
                code="tool_not_found",
            )
        probe_args = list(version_args) if version_args else ["--version"]
        reported = _version_in(read_version([found, *probe_args]))
        mismatch = _probe_mismatch(reported, min_version, constraints)
        if mismatch:
            raise StoreError(
                f"{name}: {found} reports {reported or 'no version'}, {mismatch}",
                code="probe_failed",
            )
        return Ensured(
            name,
            version,
            False,
            Path(found).parent,
            _system_deployment((Path(found).name,)),
            None,
            reported,
        )

    def _supply_env(
        self,
        name: str,
        version: str,
        min_version: str,
        env_bin: Path | None,
        *,
        package: str = "",
        constraints: tuple[Constraint, ...] = (),
    ) -> Ensured:
        """The env's *name*, probed in *env_bin* against *min_version*/*constraints*.

        Probes *env_bin* without creating any directory under the tool
        store. Reports the environment binary's actual version in
        `Ensured.version` (falling back to *version* when the binary prints
        no version) and `Ensured.answered`.
        """
        self._progress(Event(name, version, "probe"))
        if env_bin is None:
            raise StoreError(
                f"{name}: no environment bin directory was provided for an env tool",
                code="missing_env_bin",
            )
        found = find_in_env_bin(env_bin, name, package=package)
        if found is None:
            raise StoreError(
                f"{name}: not in {env_bin}; an env tool is supplied by the language"
                " environment and the store installs nothing for it",
                code="tool_not_found",
            )
        reported = _version_in(read_version([str(found), "--version"]))
        mismatch = _probe_mismatch(reported, min_version, constraints)
        if mismatch:
            raise StoreError(
                f"{name}: {found} reports {reported or 'no version'}, {mismatch}",
                code="probe_failed",
            )
        return Ensured(
            name,
            reported or version,
            False,
            found.parent,
            _delegated((found.name,)),
            None,
            reported,
        )

    def _land(self, name: str, version: str, url: str, digest: Digest) -> Path:
        """The artifact's path here: the tiers first, then the origin unless offline."""
        try:
            return self._objects.fetch(digest)
        except _StrongroomPolicyDenied as denied:
            raise StoreError(
                f"{name}@{version}: mirror denied access ({denied});"
                " refusing upstream origin fallback",
                code="policy_denied",
            ) from None
        except (MissingObject, IntegrityError) as miss:
            if self.offline:
                raise StoreError(
                    f"{name}@{version}: {digest} is in no source and the store is"
                    f" offline; {url} would have satisfied it ({miss})",
                    code="offline_miss",
                ) from None
            if self.strict_sources:
                raise StoreError(
                    f"{name}@{version}: {digest} is in no configured source and"
                    f" strict-sources is enabled; refusing upstream origin {url}"
                    f" ({miss})",
                    code="strict_sources_miss",
                ) from None
        self._progress(Event(name, version, "fetch", url))
        try:
            data = download(url)
        except (Unreachable, OSError) as error:
            raise StoreError(
                f"{name}@{version}: the origin {url} did not answer ({error}); the"
                " artifact is in no source either",
                code="origin_unreachable",
            ) from None
        try:
            self._objects.land(BytesIO(data), expected=digest)
        except IntegrityError as error:
            raise StoreError(
                f"{name}@{version}: the origin {url} served bytes that are not"
                f" {digest}; refused ({error})",
                code="checksum_mismatch",
            ) from None
        return self._objects.path(digest)

    def _scratch(self, name: str, version: str) -> Path:
        self.home.tools.mkdir(parents=True, exist_ok=True)
        scratch = self.home.tools / f"{_BUILD}{name}@{version}-{uuid.uuid4().hex[:8]}"
        scratch.mkdir()
        return scratch

    def _unpack_archive(
        self,
        name: str,
        artifact: Path,
        into: Path,
        *,
        url: str,
        form: str,
        root: str,
    ) -> None:
        into.mkdir(parents=True, exist_ok=True)
        if not root:
            try:
                unpack(artifact, into, name=_archive_name(url), format=form)
            except UnpackError as error:
                raise StoreError(
                    f"{name}: the archive at {url} will not extract: {error}",
                    code="archive_extract_failed",
                ) from None
            return
        with tempfile.TemporaryDirectory(prefix="unpack-", dir=into.parent) as sub:
            raw_dir = Path(sub) / "raw"
            raw_dir.mkdir()
            try:
                unpack(artifact, raw_dir, name=_archive_name(url), format=form)
            except UnpackError as error:
                raise StoreError(
                    f"{name}: the archive at {url} will not extract: {error}",
                    code="archive_extract_failed",
                ) from None
            raw_base = raw_dir.resolve()
            hoisted = (raw_base / root).resolve()
            if not hoisted.is_relative_to(raw_base) or hoisted == raw_base:
                raise StoreError(
                    f"{name}: root {root!r} escapes the install directory",
                    code="path_escape",
                )
            if not hoisted.is_dir():
                found = (
                    ", ".join(sorted(p.name for p in raw_dir.iterdir())) or "nothing"
                )
                raise StoreError(
                    f"{name}: the archive has no root {root!r}; it holds {found}",
                    code="invalid_root",
                )
            for member in list(hoisted.iterdir()):
                shutil.move(str(member), into / member.name)

    def _unpack(
        self, name: str, kind: str, deployment: Deployment, artifact: Path, into: Path
    ) -> None:
        del kind
        base = into.resolve()
        form = deployment.format or artifact_format(deployment.url)
        if form == "file":
            placed = (base / deployment.file).resolve()
            if not placed.is_relative_to(base) or placed == base:
                raise StoreError(
                    f"{name}: file {deployment.file!r} escapes the install directory",
                    code="path_escape",
                )
            placed.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(artifact, placed)
            if deployment.entry_points:  # a bare program, not a bare file
                placed.chmod(
                    placed.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
                )
            return
        self._unpack_archive(
            name,
            artifact,
            into,
            url=deployment.url,
            form=form,
            root=deployment.root,
        )

    def _view_of(self, tool_dir: Path) -> ViewRecord | None:
        """The record of the view at *tool_dir*, or None when none was made there."""
        wanted = str(tool_dir)
        for record in self._objects.views():
            if record.at == wanted:
                return record
        return None

    def _views_for(
        self, name: str, version: str, deployment: Digest | str = ""
    ) -> list[tuple[Path, ViewRecord]]:
        """Every recorded view matching *name*, *version*, and optional *deployment*."""
        if deployment:
            tool_dir = self.home.tool_dir(name, version, deployment)
            record = self._view_of(tool_dir)
            return [(tool_dir, record)] if record is not None else []
        matched: list[tuple[Path, ViewRecord]] = []
        for record in self._objects.views():
            at = Path(record.at)
            if at.parent != self.home.tools:
                continue
            parsed = _parse_view_name(at.name)
            if parsed is not None and parsed[0] == name and parsed[1] == version:
                matched.append((at, record))
        return matched

    def audit(
        self, name: str, version: str, *, deployment: Digest | str = ""
    ) -> tuple[str, ...] | None:
        """The paths of *name*'s view at *version* the disk lacks; None without a view.

        A walk of every path the view's record names, the check a sync
        no longer pays: a view damaged by hand after it was made is
        found here, named path by path, and mended by `mend_view`. An
        empty tuple is a whole view. None is a tool with no view at the
        directory, a delegated kind or one never supplied, which is the
        sync's to supply and nothing to audit.
        """
        matched = self._views_for(name, version, deployment)
        if not matched:
            return None
        missing: list[str] = []
        for tool_dir, record in matched:
            for entry in record.entries:
                if entry.rung != "parked" and not (tool_dir / entry.path).exists():
                    missing.append(entry.path)
        return tuple(missing)

    def audit_views(self) -> tuple[DamagedView, ...]:
        """Every view under the home that lacks files on disk, by tool and version.

        The views are the store's own records, so nothing outside the
        store is read: no lock, no catalogue. A whole view is not
        listed. The paths are the view's, relative to the tool's
        directory.
        """
        found: list[DamagedView] = []
        recorded_paths: set[str] = set()
        for record in self._objects.views():
            at = Path(record.at)
            if at.parent != self.home.tools:
                continue
            recorded_paths.add(str(at))
            with contextlib.suppress(OSError):
                recorded_paths.add(str(at.resolve()))
            parsed = _parse_view_name(at.name)
            if parsed is None:
                continue
            name, version, dep_short = parsed
            missing = tuple(
                entry.path
                for entry in record.entries
                if entry.rung != "parked" and not (at / entry.path).exists()
            )
            if missing:
                found.append(DamagedView(name, version, missing, dep_short))
        if self.home.tools.is_dir():
            for entry in sorted(self.home.tools.iterdir()):
                if entry.name.startswith(_VIEWING_PREFIX):
                    target_name = entry.name.removeprefix(_VIEWING_PREFIX)
                    parsed = _parse_view_name(target_name)
                    if parsed is not None:
                        name, version, dep_short = parsed
                    else:
                        name, version, dep_short = target_name, "", ""
                    found.append(
                        DamagedView(
                            name,
                            version,
                            (f"incomplete view marker {entry.name}",),
                            dep_short,
                        )
                    )
                    continue
                if entry.name.startswith(".") or not entry.is_dir():
                    continue
                if str(entry) in recorded_paths:
                    continue
                with contextlib.suppress(OSError):
                    if str(entry.resolve()) in recorded_paths:
                        continue
                parsed = _parse_view_name(entry.name)
                if parsed is None:
                    continue
                name, version, dep_short = parsed
                found.append(
                    DamagedView(
                        name,
                        version,
                        (f"unrecorded view directory {entry.name}",),
                        dep_short,
                    )
                )
        return tuple(found)

    def mend_view(
        self, name: str, version: str, *, deployment: Digest | str = ""
    ) -> None:
        """Make *name*'s view at *version* whole again from the tree the store holds.

        The repair for a view `audit` or `audit_views` found damaged: the
        view's record goes, which removes what the store created there
        and nothing else, and the same tree is viewed again at the same
        directory. The tree's blobs are in the object store already, so
        nothing is fetched and no record of the tool is read. A whole
        view is dropped and made again the same way.

        Raises:
            StoreError: when no view of the tool exists at the directory.
        """
        matched = self._views_for(name, version, deployment)
        if not matched:
            tool_dir = self.home.tool_dir(name, version, deployment)
            raise StoreError(
                f"{name} {version}: no view at {tool_dir} to mend",
                code="missing_view",
            )
        for tool_dir, stale in matched:
            self._populate_view(name, version, stale.tree, tool_dir)

    # --- the bin directory ---------------------------------------------------

    def link(
        self,
        ensured: Iterable[Ensured],
        into: Path,
        *,
        previous: Sequence[str] = (),
    ) -> tuple[Path, ...]:
        """Fill *into* with one link per executable the installs put on PATH.

        A link is a symlink on POSIX (with launcher fallback) and a PE32+
        trampoline on Windows (`.cmd` for batch scripts). Any stale entries
        listed in *previous* are removed first; files not listed in *previous*
        are never touched. A name two installs both offer goes to the first.

        Returns:
            The links made, in order.
        """
        into.mkdir(parents=True, exist_ok=True)
        for name in previous:
            stale = into / name
            if stale.is_symlink() or stale.is_file():
                stale.unlink()
        arch = "arm64" if self.host == "windows-arm64" else "x64"
        made: list[Path] = []
        names: set[str] = set()
        for item in ensured:
            # The entry points are the annotation, never a directory
            # scan: a bundle's own interpreter stays off the bin
            # directory unless the deployment names it.
            for entry in item.deployment.entry_points:
                candidate = item.tool_dir / entry
                if not candidate.is_file() or candidate.name in names:
                    continue
                link = into / candidate.name
                placed = _make_link(candidate, link, arch=arch)
                names.add(candidate.name)
                made.append(placed)
                self._progress(Event(item.name, item.version, "link", str(placed)))
        return tuple(made)

    # --- emission ------------------------------------------------------------

    def delta(self, ensured: Iterable[Ensured], bin_dir: Path | None = None) -> Delta:
        """The PATH prepend and env the installs contribute.

        With *bin_dir*, the one directory on PATH is the bin directory
        `link` filled, and the installs contribute their env only.
        """
        paths: list[Path] = [bin_dir] if bin_dir is not None else []
        env: dict[str, str] = {}
        for item in ensured:
            if bin_dir is None:
                for directory in item.paths:
                    if directory not in paths:
                        paths.append(directory)
            env.update(item.env)
        return Delta(tuple(paths), env)

    # --- the mirror ----------------------------------------------------------

    def fetch(
        self,
        records: Iterable[Record],
        *,
        hosts: Iterable[str] = HOSTS,
        into: Path,
        max_workers: int = DEFAULT_WORKERS,
    ) -> tuple[Fetched, ...]:
        """Land every version's artifact for *hosts* into a store at *into*.

        The folder is a mirror by construction: a source of this
        engine's layout. Bytes come from this store's sources and, unless
        offline, the origin; up to *max_workers* artifacts land in
        parallel, and a mismatch refuses naming the tool.

        Raises:
            ValueError: when *max_workers* is below 1.
            StoreError: for a miss while offline, or a mismatch.
        """
        if max_workers < 1:
            raise ValueError(f"max_workers must be at least 1, got {max_workers}")
        wanted = tuple(hosts)
        mirror = Home(into).open_store()
        entries: list[tuple[str, str, str, str, Digest]] = []
        for record in records:
            if record.kind not in DOWNLOAD_KINDS:
                continue
            for delta in record.deltas:
                for host, artifact in delta.artifacts.items():
                    if host not in wanted:
                        continue
                    items = (
                        tuple((c.url, c.sha256) for c in artifact.components)
                        if artifact.components
                        else ((artifact.url, artifact.sha256),)
                    )
                    for item_url, item_sha in items:
                        entries.append(
                            (
                                record.name,
                                delta.version,
                                host,
                                item_url,
                                Digest("sha256", item_sha),
                            )
                        )
        results: list[Fetched | None] = [None] * len(entries)
        unique_missing: dict[Digest, tuple[int, str, str, str]] = {}
        duplicate_missing: list[tuple[int, str, str, str, Digest]] = []
        for idx, (name, version, host, url, digest) in enumerate(entries):
            if mirror.state(digest) == "present":
                results[idx] = Fetched(name, version, host, digest, False)
            elif digest not in unique_missing:
                unique_missing[digest] = (idx, name, version, url)
            else:
                duplicate_missing.append((idx, name, version, host, digest))

        def _fetch_one(
            idx: int, name: str, version: str, host: str, url: str, digest: Digest
        ) -> tuple[int, Fetched]:
            path = self._land(name, version, url, digest)
            with path.open("rb") as handle:
                mirror.land(handle, expected=digest)
            return idx, Fetched(name, version, host, digest, True)

        if unique_missing:
            workers = min(max_workers, len(unique_missing))
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(
                        _fetch_one,
                        idx,
                        name,
                        version,
                        entries[idx][2],
                        url,
                        digest,
                    )
                    for digest, (idx, name, version, url) in unique_missing.items()
                ]
                first_error: BaseException | None = None
                for future in concurrent.futures.as_completed(futures):
                    try:
                        idx, fetched = future.result()
                    except BaseException as error:
                        if first_error is None:
                            first_error = error
                            for other in futures:
                                other.cancel()
                    else:
                        results[idx] = fetched
                if first_error is not None:
                    raise first_error
        for idx, name, version, host, digest in duplicate_missing:
            results[idx] = Fetched(name, version, host, digest, False)
        return tuple(item for item in results if item is not None)


# --- helpers -----------------------------------------------------------------


def _probe_mismatch(
    reported: str, min_version: str, constraints: tuple[Constraint, ...]
) -> str:
    if min_version and (
        not reported or not Constraint(">=", min_version).satisfied_by(reported)
    ):
        return f"below the floor {min_version}"
    unmet = [str(c) for c in constraints if not c.satisfied_by(reported)]
    if unmet:
        return f"does not satisfy {', '.join(unmet)}"
    return ""


_KIND_TREE = 2
_KIND_LARGE_DIR = 5
_DIR_KINDS = (_KIND_TREE, _KIND_LARGE_DIR)
_SIZED_KINDS = (0, 1, 2, 4, 5)
_MAX_FLAT_ENTRIES = 256
_MAX_FLAT_BYTES = 16384
_SCHEMA_DIRECTORY = 1


def _read_directory_node(
    adapter: BlockStore, raw_digest: bytes
) -> dict[str, list[cbor.Value]]:
    decoded = cbor.decode(adapter.get_node(raw_digest))
    entries: dict[str, list[cbor.Value]] = {}
    if isinstance(decoded, list) and len(decoded) == 4 and decoded[0] == b"SRT1":
        raw_rows = decoded[3]
        assert isinstance(raw_rows, list)
        for row in raw_rows:
            assert isinstance(row, list) and len(row) >= 2 and isinstance(row[1], str)
            entries[row[1]] = [row[0], *row[2:]]
        return entries
    for key_bytes, val in prolly_range_iter(adapter, raw_digest):
        assert isinstance(val, list)
        entries[key_bytes.decode("utf-8")] = list(val)
    return entries


def _write_directory_node(
    adapter: BlockStore, entries: Mapping[str, list[cbor.Value]]
) -> tuple[int, bytes]:
    ordered = sorted(entries.items(), key=lambda item: item[0].encode("utf-8"))
    if len(ordered) <= _MAX_FLAT_ENTRIES:
        byte_total = sum(
            val[1]
            for _, val in ordered
            if len(val) >= 2
            and type(val[0]) is int
            and val[0] in _SIZED_KINDS
            and type(val[1]) is int
        )
        rows: list[cbor.Value] = [[val[0], name, *val[1:]] for name, val in ordered]
        candidate = cbor.encode([b"SRT1", len(ordered), byte_total, rows])
        if len(candidate) <= _MAX_FLAT_BYTES:
            return _KIND_TREE, adapter.put_node(candidate)
    pairs: list[tuple[bytes, cbor.Value]] = [
        (name.encode("utf-8"), val) for name, val in ordered
    ]
    return (
        _KIND_LARGE_DIR,
        prolly_build_from_sorted(adapter, pairs, schema_id=_SCHEMA_DIRECTORY),
    )


def _overlay_directory_nodes(
    adapter: BlockStore, base_raw: bytes, overlay_raw: bytes
) -> tuple[int, bytes]:
    if base_raw == overlay_raw:
        decoded = cbor.decode(adapter.get_node(base_raw))
        is_flat = (
            isinstance(decoded, list) and len(decoded) == 4 and decoded[0] == b"SRT1"
        )
        return (_KIND_TREE if is_flat else _KIND_LARGE_DIR), base_raw
    merged = _read_directory_node(adapter, base_raw)
    for name, ov_val in _read_directory_node(adapter, overlay_raw).items():
        base_val = merged.get(name)
        if (
            base_val is not None
            and base_val[0] in _DIR_KINDS
            and ov_val[0] in _DIR_KINDS
        ):
            base_sub = base_val[2]
            ov_sub = ov_val[2]
            assert isinstance(base_sub, bytes) and isinstance(ov_sub, bytes)
            sub_kind, sub_raw = _overlay_directory_nodes(adapter, base_sub, ov_sub)
            merged[name] = [sub_kind, 0, sub_raw]
        else:
            merged[name] = ov_val
    return _write_directory_node(adapter, merged)


def _merge_tree(source: Path, destination: Path) -> None:
    """Deterministically overlay *source* onto *destination* directory-by-directory."""
    for item in sorted(source.iterdir(), key=lambda p: p.name):
        target = destination / item.name
        if item.is_dir() and not item.is_symlink():
            if target.is_symlink() or target.is_file():
                target.unlink()
            target.mkdir(parents=True, exist_ok=True)
            _merge_tree(item, target)
        else:
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            elif target.is_symlink() or target.exists():
                target.unlink()
            shutil.move(str(item), str(target))


def _hoist_root(name: str, root_rel: str, into: Path) -> None:
    """Hoist *root_rel* inside *into* to *into*'s top level, discarding siblings."""
    base = into.resolve()
    hoisted = (base / root_rel).resolve()
    if not hoisted.is_relative_to(base) or hoisted == base:
        raise StoreError(
            f"{name}: root {root_rel!r} escapes the install directory",
            code="path_escape",
        )
    if not hoisted.is_dir():
        found = ", ".join(sorted(p.name for p in into.iterdir())) or "nothing"
        raise StoreError(
            f"{name}: the archive has no root {root_rel!r}; it holds {found}",
            code="invalid_root",
        )
    with tempfile.TemporaryDirectory(prefix="hoist-", dir=into.parent) as sub:
        staged = Path(sub) / "kept"
        shutil.move(str(hoisted), str(staged))
        for item in list(into.iterdir()):
            if item.is_dir() and not item.is_symlink():
                shutil.rmtree(item)
            else:
                item.unlink()
        for member in list(staged.iterdir()):
            shutil.move(str(member), into / member.name)


def _archive_name(url: str) -> str:
    return url.rsplit("/", 1)[-1].lower()


def _exclude(deployment: Deployment, into: Path) -> None:
    """Remove the extracted members the deployment's exclusion patterns match.

    A pattern is `fnmatch` style over the install-relative, forward-
    slashed path; a matched directory goes with everything under it.
    Separable from the annotation, and justified by size alone.
    """
    if not deployment.exclude:
        return
    for path in sorted(into.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        relative = path.relative_to(into).as_posix()
        if any(fnmatch.fnmatch(relative, pattern) for pattern in deployment.exclude):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
            elif path.exists() or path.is_symlink():
                path.unlink()


def _require_entry_points(
    name: str, version: str, host: str, deployment: Deployment, into: Path
) -> None:
    """Refuse an entry point or internal executable the extracted tree lacks."""
    base = into.resolve()
    for label, paths in (
        ("entry point", deployment.entry_points),
        ("executable", deployment.executables),
    ):
        for entry in paths:
            target = (base / entry).resolve()
            if not target.is_relative_to(base) or target == base:
                raise StoreError(
                    f"{name} {version} on {host}: {label} {entry!r} escapes the"
                    " install directory",
                    code="path_escape",
                )
            if not target.is_file():
                raise StoreError(
                    f"{name} {version} on {host}: the declared {label}"
                    f" {entry!r} is not in the extracted tree; the record's"
                    " annotation and the artifact disagree",
                    code="entry_point_missing",
                )


def _resolved_executables(deployment: Deployment, into: Path) -> tuple[str, ...]:
    """Return declared entry points and executables plus in-tree symlink targets."""
    declared = (*deployment.entry_points, *deployment.executables)
    if sys.platform == "win32":
        return declared
    base = into.resolve()
    seen: dict[str, None] = dict.fromkeys(declared)
    for entry in declared:
        candidate = into / entry
        if not candidate.is_symlink():
            continue
        target = candidate.resolve()
        if target.is_relative_to(base) and target.is_file():
            seen[target.relative_to(base).as_posix()] = None
    return tuple(seen)


def _annotate_modes(executables: tuple[str, ...], into: Path) -> None:
    """Leave the executable bit to the annotation alone.

    `collect` marks every declared entry point, internal executable, and
    resolved in-tree symlink target executable on every platform; every
    other file loses the bit the extractor happened to give it, so one
    archive lands one tree digest wherever it is extracted. On Windows
    the bit does not exist and nothing moves.
    """
    if sys.platform == "win32":
        return
    declared = {into / entry for entry in executables}
    for path in into.rglob("*"):
        if path.is_symlink() or not path.is_file() or path in declared:
            continue
        mode = path.stat().st_mode
        if mode & 0o111:
            path.chmod(mode & ~0o111)


def _apply_renames(name: str, version: str, deployment: Deployment, into: Path) -> None:
    """Rename unpacked files inside *into* according to ``deployment.rename``."""
    root = into.resolve()
    for src_rel, dst_rel in deployment.rename.items():
        source = (root / src_rel).resolve()
        target = (root / dst_rel).resolve()
        if not source.is_relative_to(root) or not target.is_relative_to(root):
            raise StoreError(
                f"{name} {version}: rename {src_rel!r} -> {dst_rel!r} escapes the"
                " install directory",
                code="path_escape",
            )
        if not source.exists():
            raise StoreError(
                f"{name} {version}: rename source {src_rel!r} is missing from the"
                " unpacked artifact",
                code="rename_source_missing",
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target))


def _apply_shims(name: str, version: str, deployment: Deployment, into: Path) -> None:
    """Make the deployment's shims inside the install: a link name to an executable."""
    base = into.resolve()
    for link_name, target_name in deployment.shims.items():
        if sys.platform == "win32":
            source = (base / f"{target_name}.exe").resolve()
            link = (base / f"{link_name}.exe").resolve()
            if (
                not source.is_relative_to(base)
                or source == base
                or not link.is_relative_to(base)
                or link == base
            ):
                raise StoreError(
                    f"{name} {version}: shim {link_name!r} -> {target_name!r}"
                    " escapes the install directory",
                    code="path_escape",
                )
            if not link.exists():
                link.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, link)
            continue
        link = (base / link_name).resolve()
        if not link.is_relative_to(base) or link == base:
            raise StoreError(
                f"{name} {version}: shim {link_name!r} -> {target_name!r}"
                " escapes the install directory",
                code="path_escape",
            )
        if Path(target_name).is_absolute():
            raise StoreError(
                f"{name} {version}: shim {link_name!r} -> {target_name!r}"
                " escapes the install directory",
                code="path_escape",
            )
        resolved_target = (link.parent / target_name).resolve()
        if not resolved_target.is_relative_to(base) or resolved_target == base:
            raise StoreError(
                f"{name} {version}: shim {link_name!r} -> {target_name!r}"
                " escapes the install directory",
                code="path_escape",
            )
        if link.is_symlink() or link.exists():
            continue
        link.parent.mkdir(parents=True, exist_ok=True)
        symlink(Path(target_name), link)


_WINDOWS_LAUNCHERS = (".cmd", ".bat", ".exe", ".com")


def _has_windows_launcher(entry_points: tuple[str, ...]) -> bool:
    """Whether *entry_points* includes any suffix Windows `PATHEXT` executes."""
    return any(
        Path(entry).suffix.lower() in _WINDOWS_LAUNCHERS for entry in entry_points
    )


def _filtered_path(exclude_dirs: Iterable[Path] = ()) -> str:
    """Return `PATH` with any resolved/normcased directory in *exclude_dirs* removed."""
    raw = os.environ.get("PATH", "")
    excludes = tuple(exclude_dirs)
    if not excludes:
        return raw
    excluded: set[str] = set()
    for directory in excludes:
        try:
            excluded.add(os.path.normcase(str(directory.resolve())))
        except OSError:
            excluded.add(os.path.normcase(str(directory)))
    kept: list[str] = []
    for entry in raw.split(os.pathsep):
        if not entry:
            continue
        try:
            norm = os.path.normcase(str(Path(entry).resolve()))
        except OSError:
            norm = os.path.normcase(entry)
        if norm not in excluded:
            kept.append(entry)
    return os.pathsep.join(kept)


def _probe_candidates(
    name: str,
    *,
    package: str = "",
    entry_points: Iterable[str] = (),
) -> list[str]:
    """Candidate executable names for host probing, in precedence order."""
    candidates: list[str] = [name]
    if "_" in name:
        candidates.append(name.replace("_", "-"))
    if package and package not in candidates:
        candidates.append(package)
    for ep in entry_points:
        stem = Path(ep).name
        if stem and stem not in candidates:
            candidates.append(stem)
    return candidates


def find_in_env_bin(env_bin: Path, name: str, *, package: str = "") -> Path | None:
    """Return the executable for *name* under *env_bin*, or `None` when absent.

    Probes *name*, its hyphenated form when underscored, and *package* when
    distinct, checking Windows `.exe` forms before bare names on Windows.
    """
    if not env_bin.is_dir():
        return None
    candidates: list[str] = [name]
    if "_" in name:
        candidates.append(name.replace("_", "-"))
    if package and package not in candidates:
        candidates.append(package)
    for stem in candidates:
        found = _script_file(env_bin, stem)
        if found is not None:
            return found
    return None


def _script_file(scripts_dir: Path, script: str) -> Path | None:
    """Return the installed console script *script* under *scripts_dir*, or None.

    A distribution's `console_scripts` metadata names the command without
    its Windows `.exe` suffix, and installers strip a trailing `.py`
    before appending `.exe` (so `clang-format-diff.py` lands as
    `clang-format-diff.exe`). Check those forms on Windows before the
    bare name.
    """
    if sys.platform == "win32":
        candidates = [scripts_dir / f"{script}.exe"]
        if script.lower().endswith(".py"):
            candidates.append(scripts_dir / f"{script[:-3]}.exe")
        candidates.append(scripts_dir / script)
    else:
        candidates = [scripts_dir / script]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _place_npm_bin(
    made: Path, bin_dir: Path, script: str, *, arch: str = "x64"
) -> bool:
    """Expose *script* from `node_modules/.bin` (*made*) in *bin_dir*.

    On POSIX, a symlink preserves npm's relative module resolution: a
    copy lands the script away from `node_modules`. On Windows, npm
    writes `<script>.cmd` beside a POSIX shell shim; symlinking the
    extensionless shim leaves it invisible to `PATHEXT`, and symlinking
    the `.cmd` wrapper breaks `%~dp0` inside it, so a launcher invokes
    the `.cmd` wrapper by absolute path instead.
    """
    if sys.platform == "win32":
        cmd_name = script if script.lower().endswith(".cmd") else f"{script}.cmd"
        cmd = made / cmd_name
        if cmd.is_file():
            _launcher(cmd, bin_dir / cmd_name, arch=arch)
            return True
    source = made / script
    if not source.exists():
        return False
    _make_link(source, bin_dir / script, arch=arch)
    return True


def _make_link(target: Path, link: Path, *, arch: str = "x64") -> Path:
    """A symlink to *target* at *link*, or a launcher where the platform refuses.

    On Windows, native executables always use a PE32+ trampoline ``.exe``
    (and batch scripts keep a ``.cmd`` wrapper) instead of ``os.symlink``
    so ``GetModuleFileNameW(NULL)`` keeps pointing at the real executable
    directory for sibling DLL and libexec resolution even under Developer
    Mode.
    """
    if sys.platform == "win32":
        return _launcher(target, link, arch=arch)
    if link.is_symlink() or link.is_file():
        link.unlink()
    try:
        symlink(target, link)
        return link
    except OSError:
        return _launcher(target, link, arch=arch)


def _launcher(target: Path, link: Path, *, arch: str = "x64") -> Path:
    """A launcher at *link* that runs *target* with the arguments it got.

    On Windows, native executables get a PE32+ trampoline ``.exe`` so
    arguments reach *target* via ``CreateProcessW`` without ``cmd.exe``
    rewriting ``^``, ``%VAR%``, ``&``, or quotes; batch scripts (``.cmd``,
    ``.bat``) keep a ``.cmd`` wrapper because ``CreateProcessW`` does not
    execute batch scripts directly.
    """
    if sys.platform == "win32":
        if is_script_target(target):
            link.with_suffix(".exe").unlink(missing_ok=True)
            script = link.with_suffix(".cmd")
            if script.is_symlink() or script.is_file():
                script.unlink()
            script.write_text(
                f'@echo off\n"{target}" %*\n', encoding="utf-8", newline="\r\n"
            )
            return script
        link.with_suffix(".cmd").unlink(missing_ok=True)
        return write_trampoline(link.with_suffix(".exe"), target, arch=arch)
    if link.is_symlink() or link.is_file():
        link.unlink()
    link.write_text(f'#!/bin/sh\nexec "{target}" "$@"\n', encoding="utf-8")
    link.chmod(link.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return link
