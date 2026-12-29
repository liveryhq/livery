"""Keep the tool records honest: ``fm toolroom.*``.

The bridge never goes stale, because it transcribes nothing. A tool's
*record* can: it describes the tool at the versions read, and tools
move. These tasks close that gap by reading the installed tools into
the records and by failing a check when a tool and its record disagree.
A stub is a rendering of a record, written by the index build and
materialised into a workspace by `fm toolroom.restub`; nothing here writes
one into a package.

    fm toolroom.list                  what footman curates, and what's installed
    fm toolroom.spec ruff             what one tool says about itself, right now
    fm toolroom.read                  read the installed tools into their records
    fm toolroom.audit                 which tools have moved past their record
    fm toolroom.color                 how footman forces colour, per tool

A reading is a snapshot, not a contract: `sync` takes one, `audit` says
which tools have released a newer version since. Being behind is news
rather than a fault, so `audit` reports and exits zero unless you ask for
`--strict`, and the readings are retaken by the refresh rather than the
moment a tool ships. A snapshot only ever moves forward: a tool that isn't
installed, is missing from a `--prefix`, or reads older than the record
already holds is named and left alone — a check that quietly covered three
of thirteen would be worse than no check.
"""

from __future__ import annotations

import dataclasses
import json
import re as _re
import shutil
import sys
import threading
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, NoReturn, Protocol, cast

from livery.toolroom_registry import _artifacts, _drivers, _index, _surfaces

if TYPE_CHECKING:
    from types import ModuleType

    from livery.toolroom import Ensured, Record, Store, ToolSpec
    from livery.toolroom_registry import _provision, _toolfetch
    from livery.tools import Result

import livery.tools as _tools
from livery.footman import (
    Group,
    current,
    data_dir,
    doc,
    dry_run,
    fail,
    project_root,
    styled,
    wants_color,
)
from livery.tools import version_tuple as _version_tuple

tasks: Group = Group("toolroom", help="Keep the tool records honest")

# The records live under the publisher package (`packages/toolroom-registry/records/`),
# or in a consumer workspace's own `records/`. The bench writes them from
# a checkout and never from an installed copy, so the directory is
# resolved per call from the run's project root; a test points it
# elsewhere by setting `_RECORDS`.
_RECORDS: Path | None = None


def _records_dir() -> Path:
    if _RECORDS is not None:
        return _RECORDS
    root = project_root()
    if root is not None:
        owned = root / "packages" / "toolroom-registry" / "records"
        if owned.is_dir():
            return owned
        return root / "records"
    return Path(__file__).resolve().parents[3] / "records"


class _Ambiguous(Exception):
    """Two readings whose versions the comparator cannot separate.

    Raised rather than resolved, because every resolution would be a guess:
    see `_observe`. The caller names the tool and leaves its stub alone.
    """

    def __init__(self, key: str, reading: str, base: str) -> None:
        super().__init__(f"{key}: cannot tell {reading} from the recorded {base}")
        self.key, self.reading, self.base = key, reading, base


def _record_path(key: str) -> Path:
    from livery.toolroom import RECORD_SUFFIX

    return _records_dir() / f"{key}{RECORD_SUFFIX}"


def default_prefix() -> Path:
    """Where provisioned tools live when no `--prefix` names another place.

    A `toolroom-registry` room in footman's data directory: durable, never
    touched by the cache collector, and moved wholesale by
    `FOOTMAN_DATA_DIR` (or `XDG_DATA_HOME`). One machine-level home,
    instead of a `.tools-latest` in whichever directory the command
    happened to run from, and beside the store's own `toolroom` home,
    never inside it: the store's bin directory is not a provisioned
    prefix.
    """
    return data_dir() / "toolroom-registry"


def _resolve_prefix(prefix: str | Path) -> Path | None:
    """Resolve the provisioned prefix tree a reading works from.

    An explicit *prefix* wins; empty falls back to `default_prefix()`
    when it has been provisioned, else `None` — the host's own PATH,
    exactly as an empty prefix always read.
    """
    if prefix:
        return Path(prefix).expanduser().resolve()
    home = default_prefix()
    # Provisioned means a bin directory to read from. The room also holds
    # the bench's store (`_bench_store`), which every refresh creates, and
    # a store is not a provisioned set: read as one, every tool the host
    # has would be "not in the prefix".
    return home if (home / "bin").is_dir() else None


@contextmanager
def _on_path(prefix: str | Path) -> Generator[None]:
    """Read binaries from *prefix*`/bin` for the duration of the block.

    Targets a `fm toolroom.provision` directory so a task reads the
    provisioned set instead of whatever this machine happens to have.

    Empty *prefix* falls back to `default_prefix()` when that directory has
    been provisioned, and is a no-op otherwise — so every caller can pass
    its parameter straight through.

    Inside a run the overlay goes through `ctx.env`, which scopes it to this
    task and its children: a sibling's `PATH` is untouched, and footman has
    no reason to draw its own note about a raw `os.environ` write. Called
    bare — from a test, or a script importing the task — there is no router
    to serve that overlay, so it patches `os.environ` and restores it, the
    same bare-call fallback `context._process_state` makes.
    """
    root = _resolve_prefix(prefix)
    if root is None:
        yield
        return
    import os

    bindir = root / "bin"
    inherited = os.environ.get("PATH", "")
    overlay = {"PATH": f"{bindir}{os.pathsep}{inherited}"}
    # A provisioned manual is read the way a provisioned binary is: from
    # the prefix, never from the machine. `man` finds pages by manpath
    # rather than by `PATH`, so it takes a variable of its own.
    if (root / "man").is_dir():
        overlay["FOOTMAN_MANPATH"] = str(root / "man")
    # A .NET tool's shim finds its runtime through DOTNET_ROOT and never
    # through PATH, so a provisioned SDK is named for the tools on it.
    from livery.toolroom_registry._provision import provisioned_dotnet

    dotnet = provisioned_dotnet(root)
    if dotnet is not None:
        overlay["DOTNET_ROOT"] = str(dotnet.parent)
    with _overlay(**overlay):
        yield


def _extract(driver: _drivers.Driver, home: Path | None = None) -> ToolSpec:
    """Read an installed tool, with its plugins as the fetch left them.

    A plugin is not on `PATH`: the host tool looks for it under the user's
    home, so the machine's own plugins answer for any release the walk
    installs unless the tool is pointed somewhere else. *home* is where the
    caller put this reading's plugins.

    **A caller that knows the home passes it.** It used to be derived —
    resolve the binary, look beside it — and the derivation found the wrong
    one. `shutil.which` reads `os.environ`, while the walk's `PATH` overlay
    goes to `ctx.env`, so the lookup never saw the release's own directory
    and settled on the provisioned prefix, which has a home of its own
    holding the *latest* plugins. Ten docker releases were read with one
    compose between them, and the five that recorded it recorded the same
    surface five times. Nothing failed; the readings were simply of
    something else.

    The overlay is written here rather than in `_drivers.extract` because
    observations run in parallel: inside a run this routes through
    `ctx.env`, which is this task's own copy, while a bare `os.environ`
    write in the extractor would be every thread's.

    A reading with no home given falls back to the derivation, which is
    right where it is used — `sync --prefix` reads the prefix's binary and
    wants the prefix's plugins.
    """
    if home is None:
        home = _plugin_home(driver)
    if home is None:
        return _drivers.extract(driver)
    with _overlay(HOME=str(home), USERPROFILE=str(home)):
        # Handed over, not discovered: this overlay writes to `ctx.env`, so
        # the tool echoes *this* home while the process still reports the
        # machine's own.
        return _drivers.extract(driver, home=home)


def _plugin_home(driver: _drivers.Driver) -> Path | None:
    """The plugin home beside whichever binary this process resolves.

    For a prefix — `sync --prefix`, `audit --prefix` — that is the right
    answer and the only one available. A walk must not use it: see
    `_extract`.
    """
    from livery.toolroom_registry import _toolfetch

    if not driver.plugins:
        return None
    binary = shutil.which(driver.name)
    if binary is None:
        return None
    home = _toolfetch.home_beside(Path(binary).parent)
    wanted = {plugin.path for plugin in driver.plugins}
    return home if any((home / path).is_dir() for path in wanted) else None


def _fetched_home(driver: _drivers.Driver, placed: Path) -> Path | None:
    """The home this observation's own plugins were fetched into."""
    from livery.toolroom_registry import _toolfetch

    if not driver.plugins:
        return None
    home = _toolfetch.home_beside(placed)
    return home if home.is_dir() else None


@contextmanager
def _reading(driver: _drivers.Driver, placed: Path) -> Generator[None]:
    """Point the extractor at what the install actually placed.

    Most tiers place binaries, and reading them means putting that one
    directory first on `PATH`. A manual tier places pages: there is no
    binary, and `man` finds them by manpath rather than by `PATH`. Same
    shape either way — the release's own copy is what answers, never the
    machine's.
    """
    if driver.provision.kind == "man":
        with _overlay(FOOTMAN_MANPATH=str(placed)):
            yield
        return
    with _bin_on_path(placed):
        yield


@contextmanager
def _bin_on_path(bindir: Path) -> Generator[None]:
    """Read binaries from exactly *bindir* for the duration.

    `_on_path` speaks prefixes and appends `/bin` — right for a provision
    directory, wrong for an installed release: a Windows venv keeps its
    binaries in `Scripts`, and uv's interpreter store keeps `python.exe` at
    the store root. A reconstructed `<parent>/bin` exists on neither, so the
    read silently fell through to whatever ambient binary `PATH` held next.
    """
    import os

    with _overlay(PATH=f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}"):
        yield


def _gh_auth_token() -> str:
    """Read a GitHub token from an authenticated `gh` CLI, or empty if unavailable."""
    import os
    import shutil
    import subprocess

    if dry_run():
        return ""
    gh = shutil.which("gh")
    if not gh:
        return ""
    try:
        completed = subprocess.run(
            [gh, "auth", "token"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            cwd=Path.cwd(),
            env=dict(os.environ),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return completed.stdout.strip() if completed.returncode == 0 else ""


@contextmanager
def _github_token() -> Generator[None]:
    """Expose a GitHub API token in `GH_TOKEN` when the environment carries none.

    `livery.toolroom.api_headers` reads `GH_TOKEN` or `GITHUB_TOKEN`
    from `os.environ` so the store stays CLI-free. On GitHub CI `fm ci.run`
    forwards `FORGE_TOKEN` into `GH_TOKEN`; on a developer workstation `gh`
    keeps its token in the OS keyring and `GH_TOKEN` is usually unset, which
    otherwise spends GitHub's 60 req/hr unauthenticated budget mid-refresh.
    Uses `_overlay` so footman scopes the write to this task without drawing
    a raw `os.environ` note.
    """
    import os

    if os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"):
        yield
        return
    token = _gh_auth_token()
    if not token:
        yield
        return
    with _overlay(GH_TOKEN=token):
        yield


@contextmanager
def _overlay(**values: str) -> Generator[None]:
    """Set environment variables for the duration, then put them back.

    Inside a run the overlay goes through `ctx.env`, which scopes it to this
    task and its children: a sibling's environment is untouched, and footman
    has no reason to draw its own note about a raw `os.environ` write. Called
    bare — from a test, or a script importing the task — there is no router
    to serve that overlay, so it patches `os.environ` and restores it, the
    same bare-call fallback `context._process_state` makes.
    """
    import os

    from livery.footman import host

    running = host()
    target = current().env if running is not None and running.active else os.environ
    saved = {key: target.get(key) for key in values}
    target.update(values)
    try:
        yield
    finally:
        for key, was in saved.items():
            if was is None:
                target.pop(key, None)
            else:
                target[key] = was


@contextmanager
def _sandboxed(scratch: Path) -> Generator[None]:
    """Keep everything a prime downloads inside *scratch*.

    uv writes to two places of its own accord, and neither is ours to fill:
    a wheel cache, and the store its managed interpreters live in — the one
    holding the pythons this machine actually runs. A prime of CPython's
    releases put 90 interpreters in that store and left them there, because
    nothing in this file had reason to think it owned them.

    Pointing both inside the scratch directory makes the cleanup structural
    rather than a rule someone has to remember: one `rmtree` at the end
    removes every byte the walk caused, and the interpreter you develop
    against is never a candidate for deletion in the first place.

    `UV_NO_CACHE` is the other half, and the half that decides whether a
    walk fits on the disk at all. `_discard` deletes each release once its
    surface is read, but uv had already unpacked that release's wheels —
    and each CPython's tarball — into its cache, where nothing collects
    them until the run ends. Peak disk then tracked how many releases the
    walk performed instead of how many it held at once: a full gather put
    5 GB into `archive-v0` while the interpreter store sat at 110 MB and
    the venvs churned between 1 MB and 361 MB. That is a wall a CI runner
    meets sooner than a laptop does.

    A cache buys nothing here in any case. It lives inside *scratch*, which
    is created for this walk and deleted at the end of it, so no entry
    written has ever been read by a second run. Turning it off costs the
    re-download of shared dependencies within a run and bounds peak disk by
    concurrency — which is the trade to make, because the walk is parallel
    on purpose and throttling it to save disk would be paying for the same
    space with wall-clock.
    """
    values = {
        "UV_CACHE_DIR": str(scratch / "cache"),
        "UV_PYTHON_INSTALL_DIR": str(scratch / "pythons"),
        "UV_NO_CACHE": "1",
    }
    with _overlay(**values):
        yield


def _windows() -> bool:
    return sys.platform == "win32"


def _platform() -> str:
    return {"darwin": "macOS", "win32": "Windows"}.get(sys.platform, "Linux")


def _generate(driver: _drivers.Driver) -> tuple[Record | None, Record]:
    """Read one installed tool into its record: the record before and after.

    The reading goes into the record, and a stub is rendered from *that*
    by the index build, so what a workspace materialises is a view of the
    record rather than a second record that can disagree with it.
    """
    before = _surfaces.load(_record_path(driver.key))
    return before, _observe(driver, _extract(driver))


def _stub_from(
    driver: _drivers.Driver, record: Record, *, in_process: bool = False
) -> str:
    """The stub text for a tool's record.

    Rendered from the *union*, not the newest release: a flag the tool has
    since dropped stays completable, because the reader may be running a
    version that still has it, and its docstring says when it went. With a
    record of one release the union is that release, so nothing is claimed
    that has not been observed.

    The header reports the newest observation's own platforms rather than
    this machine's: the file says what was read, and a prime run elsewhere
    must not rewrite that claim.
    """
    from livery.toolroom import render_python_stub

    newest = _surfaces.versions(record)[0]
    spec = _surfaces.union(record, name=driver.name, in_process=in_process)
    return render_python_stub(
        spec,
        # Every platform that read it, not the first alphabetically: a
        # version observed on two says so, or the header credits one
        # and quietly disowns the other's evidence.
        platform=_and(_surfaces.platforms_of(record, newest) or [_platform()]),
        class_name=_class_name(driver.key),
        in_process=_mode(driver, spec),
    )


def _observe(driver: _drivers.Driver, spec: ToolSpec) -> Record:
    """Record this reading in the tool's record, and return the record.

    Three cases: a first reading opens the record; a reading of a version
    the record already holds is merged into it; any other version is
    placed at its own position, above the newest or below it. A reading
    the comparator cannot place against the newest is declined.
    """
    path = _record_path(driver.key)
    surface = _surfaces.surface_of(spec)
    version = spec.version or "unknown"
    extractor = _surfaces.extractor_for(driver.extractor)
    record = _surfaces.load(path)
    if record is None:
        record = _surfaces.new(
            driver.key,
            kind=driver.provision.record_kind,
            version=version,
            date=_today(),
            surface=surface,
            platforms=[_platform()],
            prime=driver.provision.floor,
            runtime=driver.provision.runtime,
            extractor=extractor,
        )
    elif version in record.versions:
        # A reading of a version the record already holds: a re-sync on
        # this machine, or another platform's first look. Merged, never
        # written over: overwriting would replace a multi-platform reading
        # with one platform's, erasing every recorded absence while the
        # platforms went on claiming they had looked.
        record, _moved = _surfaces.merge(
            record,
            version=version,
            surface=surface,
            platforms=[_platform()],
            extractor=extractor,
        )
    else:
        chain = _surfaces.versions(record)
        newest = chain[0] if chain else ""
        if newest and _version_tuple(version) == _version_tuple(newest):
            # Two builds of one base, eclint's `0.6.0-wk.3` against its
            # `-wk.5`. The comparator cannot separate them and the dates
            # cannot help, because an incoming reading is stamped today
            # whatever build it holds. Declining is the only answer that
            # cannot be wrong, and it is what "a snapshot only ever moves
            # forward" means when forward is unknowable.
            raise _Ambiguous(driver.key, version, newest)
        # An older reading is an older observation, not a new head: the
        # record places it below, and the newest version stays what it is.
        placed = _surfaces.place(
            record,
            version=version,
            date=_today(),
            surface=surface,
            platforms=[_platform()],
            extractor=extractor,
        )
        if placed is not None:
            record = placed
    _surfaces.save(record, path)
    return record


def _today() -> str:
    """Return today's ISO date as the live observation date.

    A release's own date belongs to the release and the fetchers carry
    it; a live reading only knows when it looked.
    """
    import datetime

    return datetime.date.today().isoformat()


def _render(driver: _drivers.Driver, spec: ToolSpec) -> str:
    from livery.toolroom import render_python_stub

    return render_python_stub(
        spec,
        platform=_platform(),
        class_name=_class_name(driver.key),
        in_process=_mode(driver, spec),
    )


def _mode(driver: _drivers.Driver, spec: ToolSpec) -> str:
    """How this tool runs: in footman's process by default, or on request."""
    return driver.mode(spec.in_process)


def _class_name(key: str) -> str:
    from livery.toolroom import python_class_name

    return python_class_name(key)


@tasks.task(name="list", effect="query")
def list_(
    show: Annotated[
        Literal["all", "installed", "missing"],
        doc("which tools to list (default: all, present or not)"),
    ] = "all",
) -> None:
    """The curated tools: version, in-process capability, stub state.

    Every curated tool is listed by default, absent ones included — the
    version column says `not installed`. `--show=installed` narrows to what
    this machine can actually run, `--show=missing` to what it can't.

    A *present* tool whose version will not read is a different fact from an
    absent one, and the column says which: `unreadable (timed out after
    30s)`, never a false `not installed` — the CI contradiction that
    conflation produced (a row both passing the installed filter and
    claiming absence) is exactly what the diagnosis channel exists to
    prevent.
    """
    on = wants_color(sys.stdout)
    rows: list[tuple[str, str, str, str]] = []
    shown = [
        (driver, here)
        for driver in _drivers.DRIVERS
        for here in (_drivers.installed(driver),)
        if not (show == "missing" and here) and not (show == "installed" and not here)
    ]
    # Every version is one spawn, read side by side so the table waits
    # for the slowest tool and not for the sum of them; a stalled read
    # is tried again alone, with a longer budget, before it is a fact.
    present = [driver.name for driver, here in shown if here]
    versions = _drivers.read_versions(present)
    for driver, here in shown:
        version = why = ""
        if here:
            version, why = versions[driver.name]
        capable = _drivers.in_process_capable(driver.name) if here else False
        mode = "in-process" if driver.in_process else ("capable" if capable else "—")
        record = "yes" if _record_path(driver.key).exists() else "no"
        blank = f"unreadable ({why})" if here else "not installed"
        rows.append((driver.key, version or blank, mode, record))
    width = max((len(r[0]) for r in rows), default=4)
    print(
        styled(f"{'tool'.ljust(width)}  version      in-process  record", "bold", on=on)
    )
    for key, version, mode, record in rows:
        print(f"{key.ljust(width)}  {version:<12} {mode:<11} {record}")


@tasks.task(effect="query")
def spec(
    name: Annotated[str, doc("a curated tool: ruff, uv, mkdocs, …")],
    verb: Annotated[str, doc("one verb, dotted for nesting (compose.up)")] = "",
) -> None:
    """Print what a tool says about itself, as footman reads it."""
    driver = _drivers.find(name)
    if driver is None:
        raise SystemExit(f"no driver for {name!r}; try `{_prog()} toolroom.list`")
    if not _drivers.installed(driver):
        raise SystemExit(f"{driver.name} is not installed")
    on = wants_color(sys.stdout)
    extracted = _extract(driver)
    print(
        styled(f"{extracted.name} {extracted.version}", "bold", on=on), extracted.help
    )
    for one in extracted.verbs:
        if verb and one.name != verb:
            continue
        label = one.name or "(the tool itself)"
        print(styled(f"\n  {label}", "cyan", on=on), f"— {len(one.options)} options")
        for option in one.options:
            negation = f"  off → {option.negation}" if option.negation else ""
            print(f"    {option.name:<28} {option.type_name:<10}{negation}")


def _from_prefix(binary: str, root: Path) -> bool:
    """Whether *binary* was reached through the provisioned prefix.

    The launcher in `<prefix>/bin` is what counts, not where it points: the
    node tier's scripts live in a shared `node_modules`, and a provisioned
    interpreter lives in uv's own store, so following the symlink would call
    two properly provisioned tools missing.
    """
    path = Path(binary)
    return path.parent == root / "bin" or path.resolve().is_relative_to(root)


def _ignore(driver: _drivers.Driver, root: Path | None) -> str:
    """Why this tool is left alone, or `""` to read it.

    Two ways a reading is worth less than the snapshot already checked in,
    and in both the honest move is to change nothing:

    * **not in the prefix** — a provisioned tool that failed to fetch (or a
      tier that was skipped) would otherwise fall through to whatever the
      host has, quietly turning a partial provision into "the tools moved".
      Only the `system` tier is *meant* to come from the host.
    * **older than the snapshot** — a host-read tool (git, docker) on a
      machine behind the one that took the snapshot. Reading it would
      rewrite the stub *backwards*, losing flags that exist upstream.
    """
    from livery.toolroom_registry import _toolhelp

    manual = _toolhelp._fetched_manpath() if driver.provision.kind == "man" else ""
    if driver.provision.kind == "man" and root is not None and not manual:
        # The pages are the reading, so a prefix without them is a prefix
        # this tool is not in — the same rule every other tier follows.
        return "not in the prefix"
    binary = _drivers._resolve(driver.name)
    if not manual:
        if binary is None:
            return "not installed"
        if root is not None and not _from_prefix(binary, root):
            return "not in the prefix"
    record = _surfaces.load(_record_path(driver.key))
    if record is None:
        return ""
    read = _surfaces.versions(record)
    if not read:
        # An authored record whose surface no platform has read yet:
        # this reading is its first, and nothing is older than it.
        return ""
    recorded = read[0]
    found = (
        _toolhelp.man_version(Path(manual), driver.name)
        if manual
        else _drivers.version(driver.name)
    )
    # One comparator, shared with the bridge: only the leading numeric run
    # counts, so a build tail can never read as "newer than its own base".
    here, snapshot = _version_tuple(found), _version_tuple(recorded)
    if here and snapshot > here:
        return f"older than the snapshot ({found} < {recorded})"
    return ""


def _prefix_root(prefix: str) -> Path | None:
    """The provisioned tree a reading must come from, or None for "anywhere".

    Resolves exactly as `_on_path` does — the default prefix, when it has
    been provisioned, binds the provenance check too, so a reading claimed
    from the default set really came from it.
    """
    return _resolve_prefix(prefix)


@tasks.task
def read(
    only: Annotated[str, doc("regenerate just this tool")] = "",
    prefix: Annotated[str, doc("read binaries from this prefix's bin/")] = "",
) -> None:
    """Read the tools installed on this machine into their records.

    A reading is a *snapshot*: what one tool accepted at one version, on
    one machine. Point `--prefix` at a `fm toolroom.provision` directory to
    take that snapshot from the isolated latest set instead of whatever
    this machine has — a dev environment's pytest carries its plugins'
    flags too, and those do not belong in a record whose driver never
    asked for them.

    A tool that isn't installed keeps the record that is checked in —
    there is nothing to read it from, and a record that exists beats one
    that was emptied because a laptop happened to be missing a binary.
    """
    with _on_path(prefix):
        _sync(only, _prefix_root(prefix))


def _sync(only: str, root: Path | None = None) -> None:
    wrote, skipped = [], []
    for driver in _drivers.DRIVERS:
        if only and driver.key != only:
            continue
        if driver.source == "manual":
            continue  # an authored record — never extracted or overwritten
        if reason := _ignore(driver, root):
            # A snapshot only ever moves forward: a reading worth less than
            # the recorded one leaves the record exactly as it is.
            skipped.append(f"{driver.key} ({reason})")
            continue
        try:
            before, after = _generate(driver)
        except _Ambiguous as ambiguous:
            skipped.append(f"{driver.key} ({ambiguous.reading} vs {ambiguous.base})")
            continue
        if before != after:
            wrote.append(driver.key)
    print(f"recorded {len(wrote)} reading(s): {', '.join(wrote) or 'none changed'}")
    if skipped:
        print(f"left alone: {', '.join(skipped)}")


@tasks.task(effect="query")
def audit(
    only: Annotated[str, doc("check just this tool")] = "",
    fix: Annotated[bool, doc("take a fresh snapshot instead of reporting")] = False,
    prefix: Annotated[str, doc("read binaries from this prefix's bin/")] = "",
    strict: Annotated[bool, doc("exit non-zero when a snapshot is behind")] = False,
    supply_chain: Annotated[
        bool,
        doc("report each record's verification method and newest version"),
    ] = False,
) -> dict[str, object]:
    """Report which tools have moved on since their record's newest reading.

    A record holds what one tool accepted at the versions it was read
    from. Tools keep releasing, and footman promises no particular speed
    at following them — so a tool showing up here means a newer version
    exists, **not** that anything is wrong. Every stubbed verb ends in
    `**flags: Any`, so the bridge already speaks a flag the record has
    never heard of; only the *hint* is behind. `--fix` takes a fresh
    reading, `--strict` gives automation something to trip on,
    `--prefix` asks the question against a provisioned latest set rather
    than this machine, and `--supply-chain` reports each curated
    record's verification method (`attestation`, `cosign`, `minisign`,
    `checksum`, or `pin-on-first-sight`).

    A snapshot only ever moves **forward**, so two readings are worth less
    than the record already checked in and are named and left alone: a
    tool missing from `--prefix` (a partial provision must not read as
    drift, and the host's copy is not the answer), and one whose version
    is older than the record holds (a machine behind the one that took
    the snapshot has nothing to add). Neither counts as behind — they are
    unanswered.

    One finding here *is* a fault, and always exits non-zero: footman's
    negation and wrapper tables are read by the runtime, so a disagreement
    there means a task emits the wrong command today.
    """
    if supply_chain:
        return _audit_supply_chain(only)
    with _on_path(prefix):
        return _audit(only, fix, strict, _prefix_root(prefix))


def _audit_supply_chain(only: str) -> dict[str, object]:
    """Report each record's newest version, published_at, and verification method."""
    from livery.toolroom import Record, records_in

    rows: dict[str, dict[str, str]] = {}
    for path in records_in(_records_dir()):
        record = Record.load(path)
        if only and record.name != only:
            continue
        newest = record.deltas[-1] if record.deltas else None
        method = str(
            (newest.provenance.get("method") if newest and newest.provenance else "")
            or record.verify.get("method")
            or "pin-on-first-sight"
        )
        rows[record.name] = {
            "version": newest.version if newest is not None else "",
            "published_at": newest.published_at if newest is not None else "",
            "verify": method,
            "origins": ", ".join(record.allowed_origins),
        }
    on = wants_color(sys.stdout)
    width = max((len(name) for name in rows), default=4)
    print(
        styled(
            f"{'tool'.ljust(width)}  {'version':<14} {'verify':<20} published_at",
            "bold",
            on=on,
        )
    )
    for name, info in sorted(rows.items()):
        print(
            f"{name.ljust(width)}  {info['version']:<14}"
            f" {info['verify']:<20} {info['published_at'] or '-'}"
        )
    return {"tools": rows, "count": len(rows)}


def _audit(
    only: str, fix: bool, strict: bool, root: Path | None = None
) -> dict[str, object]:
    import livery.tools as _bridge

    stale, skipped, wrong, checked = [], [], [], 0
    for driver in _drivers.DRIVERS:
        if only and driver.key != only:
            continue
        if driver.source == "manual":
            continue  # an authored record — nothing to read it against
        if reason := _ignore(driver, root):
            # Nothing to say about a tool this machine can't read *better*
            # than the snapshot already did — it is not behind, it is
            # unanswered, and the difference matters to a release job.
            skipped.append(f"{driver.key} ({reason})")
            continue
        record = _surfaces.load(_record_path(driver.key))
        spec = _extract(driver)
        fresh = _render(driver, spec)
        held = _stub_from(driver, record) if record is not None else ""
        checked += 1
        if held != fresh:
            stale.append(driver.key)
            if fix:
                _observe(driver, spec)
        # Two extracted facts the *runtime* reads: the negation table `off`
        # consults, and the wrapper set that decides flag ordering. Both
        # must match the installed tool, or a task emits the wrong command.
        if driver.base:
            continue
        found = spec.negations()
        if found != _bridge.negations().get(driver.name, {}):
            wrong.append(f"_NEGATIONS[{driver.name!r}] should be {found}")
        wraps = spec.wrappers()
        if wraps != _bridge.wrappers().get(driver.name, frozenset()):
            wrong.append(f"_WRAPPERS[{driver.name!r}] should be {set(wraps)}")
    if skipped:
        print(f"left alone: {', '.join(skipped)}")
    report: dict[str, object] = {
        "checked": checked,
        "behind": stale,
        "skipped": skipped,
        "resnapshotted": bool(fix and stale),
    }
    if wrong:
        # Not news: these two tables are what the *runtime* reads, so a
        # disagreement means the wrong command goes out today.
        raise SystemExit(
            "tools.py runtime tables disagree with the installed tool(s):\n  "
            + "\n  ".join(wrong)
        )
    if not stale:
        print(f"{checked} stub(s) match the tools they were read from")
        return report
    if fix:
        print(f"took a fresh snapshot of {len(stale)}: {', '.join(stale)}")
        return report
    print(
        f"{len(stale)} tool(s) have released a newer version than the stub "
        f"snapshot: {', '.join(stale)}\n"
        f"nothing is broken — the bridge speaks flags the stub hasn't heard "
        f"of. Take a fresh snapshot with `fm toolroom.read` when you want one."
    )
    if strict:
        raise SystemExit(2)
    return report


@tasks.task(effect="query")
def color(
    only: Annotated[str, doc("probe just this tool")] = "",
    write: Annotated[bool, doc("regenerate toolroom's _colordata.py")] = True,
    prefix: Annotated[str, doc("probe binaries from this prefix's bin/")] = "",
) -> None:
    """Probe how footman forces colour for each tool and regenerate colour data.

    footman spawns over pipes (no PTY), so it forces colour into the tools it
    spawns — by the environment (`FORCE_COLOR`/`NO_COLOR`) for the modern set, by
    the tool's own switch for the few that ignore it. Which is which is *probed*,
    not assumed: each tool is run with colour forced on and off, and the bytes
    read, so a direction is recorded `env`, `flag` (like git's
    `-c color.ui=always`), `none`, or `unprobed` (no trigger figured out).

    Writes toolroom's `_colordata.py`, which the bridge reads for its forcing
    table and the docs read for the support table — and only ever from a
    `--prefix`, a `fm toolroom.provision` directory. A verdict is a claim about a
    *release*, so it has to come from a release someone fetched on purpose:
    without a prefix this machine's own binaries answer, at whatever versions
    it happens to carry and missing whatever it never installed. That reads
    fine as a table on a terminal, which is why it still prints one; it is not
    something to check in.
    """
    root = _prefix_root(prefix)
    with _on_path(prefix):
        _color_probe_and_write(only, write, wants_color(sys.stdout), root)


def _color_probe_and_write(
    only: str, write: bool, on: bool, root: Path | None = None
) -> None:
    from livery.toolroom import ToolSpec
    from livery.toolroom_registry import _colorprobe

    installed: list[tuple[str, str, str, ToolSpec]] = []
    for driver in _drivers.DRIVERS:
        if only and driver.key != only:
            continue
        if driver.source == "manual" or not _drivers.installed(driver):
            continue
        binary = _drivers._resolve(driver.name)
        if binary is None:
            continue
        if root is not None and not _from_prefix(binary, root):
            # The same rule `sync` reads by: a tool the prefix does not have
            # must not quietly fall through to the host's. A probe is worth
            # nothing if it cannot say which build it ran.
            continue
        # Only a triggered, non-curated tool needs its stub read for a `--color`
        # candidate; a curated tool (git) and an untriggered one (→ `unprobed`)
        # skip the sometimes-slow extraction.
        needs_spec = (
            driver.key in _colorprobe.TRIGGERS
            and driver.key not in _colorprobe._CURATED
        )
        spec: ToolSpec = _extract(driver) if needs_spec else ToolSpec(name=driver.name)
        installed.append((driver.key, driver.name, binary, spec))

    results = _colorprobe.probe_all(installed)
    width = max((len(k) for k in results), default=4)
    print(
        styled(f"{'tool'.ljust(width)}  {'on':<8}  {'off':<8}  switch", "bold", on=on)
    )
    for key in sorted(results):
        _argv0, verdict = results[key]
        switch = " ".join(verdict.flag.on) if verdict.flag else ""
        print(f"{key.ljust(width)}  {verdict.on:<8}  {verdict.off:<8}  {switch}")

    if not write:
        return
    if only or root is None:
        why = "one tool is not the table" if only else "no --prefix: host binaries"
        print(f"\nnot written ({why})")
        return
    # The data lives beside the module tree: `parents[1]` is the
    # importable package. The docs table is rendered from this file
    # on every docs build, so it follows the data without needing
    # the tools on PATH.
    data = Path(_tools.__file__).resolve().parent / "_colordata.py"
    folded = _colorprobe.merged(_tools.colour_controls(), results)
    data.write_text(_ruff_formatted(_colorprobe.render(folded)), encoding="utf-8")
    print(f"\nwrote {data.name} ({len(folded)} tools, {len(results)} probed here)")


def _ruff_formatted(text: str) -> str:
    """Run generated source through `ruff format` before it lands in `src/`.

    The formatter is one of the gate's checks, so a generated module has
    to satisfy it when written. When ruff cannot run, the text is
    written as rendered and the gate names what is left.
    """
    import subprocess

    cwd, env = _spawn_context()
    try:
        done = subprocess.run(
            ["ruff", "format", "--stdin-filename", "_colordata.py", "-"],
            input=text,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            cwd=cwd,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return text
    return done.stdout or text


class _Installer(Protocol):
    """What the host check asks of a store: its host, and an install by record."""

    @property
    def host(self) -> str: ...

    def ensure(self, record: Record, version: str) -> Ensured: ...


@dataclass(frozen=True)
class HostCheck:
    """One tool's executable check on this host.

    Attributes:
        tool: The record's name.
        version: The version checked, the newest with a build for the host.
        outcome: `ok`, `skipped` for a tool with no build for this host,
            or `failed`.
        detail: What happened, in the words a reviewer acts on.
    """

    tool: str
    version: str
    outcome: str
    detail: str

    def __str__(self) -> str:
        at = f" {self.version}" if self.version else ""
        return f"  {self.tool}{at}: {self.outcome}, {self.detail}"


def verify_host(
    *,
    store: _Installer | None = None,
    only: str = "",
    run: Callable[[list[str]], tuple[int, str]] | None = None,
    extract: Callable[[_drivers.Driver], ToolSpec] | None = None,
) -> list[HostCheck]:
    """The executable checks on this host: each downloaded tool installs, runs, reads.

    For each curated tool whose record is a downloaded kind, the newest
    version with a build for this host is supplied through *store*,
    its first entry point is run with the driver's help flag, and its
    surface is extracted from the installed tree and must describe the
    tool. A download with no entry point is not a program, and the
    presence of the files its env names is the whole check. A tool with
    no build for this host is skipped and says so.
    *store*, *run* and *extract* are the seams the tests drive; the
    defaults are the bench's store, a subprocess with a two-minute
    limit, and the bench's own extractor.
    """
    import subprocess

    from livery.toolroom import DOWNLOAD_KINDS, StoreError

    engine = store or _bench_store()
    checks: list[HostCheck] = []
    for driver in _drivers.DRIVERS:
        if only and driver.key != only:
            continue
        record = _surfaces.load(_record_path(driver.key))
        if record is None or record.kind not in DOWNLOAD_KINDS:
            continue
        version = next(
            (
                delta.version
                for delta in reversed(record.deltas)
                if engine.host in delta.hosts
            ),
            "",
        )
        if not version:
            checks.append(
                HostCheck(driver.key, "", "skipped", f"no build for {engine.host}")
            )
            continue
        try:
            ensured = engine.ensure(record, version)
        except StoreError as error:
            checks.append(HostCheck(driver.key, version, "failed", f"install: {error}"))
            continue
        if not ensured.deployment.entry_points:
            # A download with nothing on PATH (cmake-conan's provider)
            # is reached through its env: the files it names present in
            # the installed tree is the whole check, nothing runs.
            named = [Path(value) for value in ensured.env.values()]
            missing = [path.name for path in named if not path.exists()]
            checks.append(
                HostCheck(
                    driver.key,
                    version,
                    "failed" if missing else "ok",
                    f"{', '.join(missing)} not in the installed tree"
                    if missing
                    else f"{len(named)} file(s) present, a file and not a program",
                )
            )
            continue
        entry = ensured.tool_dir / ensured.deployment.entry_points[0]
        before_tree = {
            p.relative_to(ensured.tool_dir).as_posix()
            for p in ensured.tool_dir.rglob("*")
        }
        flag = driver.probe_flag or driver.help_flag
        try:
            code, tail = (run or _run_entry)([str(entry), flag])
        except OSError as error:
            checks.append(
                HostCheck(
                    driver.key,
                    version,
                    "failed",
                    f"{entry.name} did not start: {error}",
                )
            )
            continue
        except subprocess.TimeoutExpired:
            checks.append(
                HostCheck(
                    driver.key,
                    version,
                    "failed",
                    f"{entry.name} {flag} did not return in time",
                )
            )
            continue
        if code != 0:
            checks.append(
                HostCheck(
                    driver.key,
                    version,
                    "failed",
                    f"{entry.name} {flag} exited {code}: {tail}",
                )
            )
            continue
        spec = None
        if driver.source != "manual":
            with _bin_on_path(entry.parent):
                spec = (extract or _extract)(driver)
        after_tree = {
            p.relative_to(ensured.tool_dir).as_posix()
            for p in ensured.tool_dir.rglob("*")
        }
        strays = sorted(after_tree - before_tree)
        if strays:
            checks.append(
                HostCheck(
                    driver.key,
                    version,
                    "failed",
                    f"tool wrote stray file(s) in tool_dir: {', '.join(strays)}",
                )
            )
            continue
        if spec is None:
            checks.append(
                HostCheck(
                    driver.key,
                    version,
                    "ok",
                    f"{entry.name} runs (hand-written surface)",
                )
            )
            continue
        if not _describes_itself(spec):
            checks.append(
                HostCheck(
                    driver.key,
                    version,
                    "failed",
                    "the surface does not describe the tool",
                )
            )
            continue
        options = sum(len(verb.options) for verb in spec.verbs)
        checks.append(
            HostCheck(
                driver.key,
                version,
                "ok",
                f"{entry.name} runs, {options} option(s) read",
            )
        )
    return checks


def _run_entry(argv: list[str]) -> tuple[int, str]:
    """Run *argv* with a two-minute limit; the exit and the last line of output.

    The directory and the environment are named rather than left out: a
    spawn that omits them has the runner fill them from the task's
    context and note the injection, and a probe of an entry point says
    where it runs.
    """
    import subprocess

    from livery.toolroom_registry import _toolhelp

    done = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        errors="replace",
        cwd=Path.cwd(),
        env=_toolhelp.observed_tool_env(),
    )
    lines = (done.stdout + done.stderr).strip().splitlines()
    return done.returncode, (lines[-1] if lines else "no output")[:200]


@tasks.task(name="verify-host")
def tools_verify_host(
    only: Annotated[str, doc("check just this tool")] = "",
) -> None:
    """Install, run and read every downloaded tool on this host; red when one fails.

    The six-host verification point's task: for each curated tool of a
    downloaded kind, the newest version with a build for this host
    installs through the bench's store, its entry point runs with the
    driver's help flag, and its surface extracts to a reading that
    describes the tool. A tool with no build for this host is skipped
    and says so.
    """
    checks = verify_host(only=only)
    for check in checks:
        print(check)
    failed = [check for check in checks if check.outcome == "failed"]
    counted = f"{len(checks) - len(failed)} of {len(checks)} tool(s) pass"
    if failed:
        fail(
            f"{counted}: {', '.join(check.tool for check in failed)} failed on this"
            " host"
        )
    print(f"  {counted}")


# How each probed verdict reads in the docs support table.
# `unprobed` is a gap in `_colorprobe.TRIGGERS` rather than a fact about the
# tool — but it is a verdict the store can hold, and a page that raised a
# KeyError on one would take the whole docs build down with it.
_ON_WORD = {
    "env": "environment",
    "none": "— *(no colour over a pipe)*",
    "n/a": "",
    "unprobed": "*(not probed)*",
}
_OFF_WORD = {
    "env": "environment",
    "none": "**can't silence**",
    "n/a": "—",
    "unprobed": "*(not probed)*",
}


_COLOUR_PAGE = """\
<!-- Generated by `fm docs` from toolroom's _colordata.py. Do not edit. -->

# Colour

A tool decides whether to colour its output by asking whether it is
talking to a terminal. Nothing that captures output is one — footman
spawns over pipes, CI spawns over pipes — so tools go monochrome exactly
when a build log would most benefit from the colour. toolroom forces the
question instead of leaving it to the pipe.

Most tools take the answer from the environment (`FORCE_COLOR`,
`NO_COLOR`). A few ignore it and need their own switch, which is why
this table exists: each direction is **probed**, never assumed. Every
tool below was run with colour forced both ways and the bytes read, so
a cell says what that tool actually did.

Read it as: *environment* — the variables are enough; a `switch` — that
flag is passed for you; *no colour over a pipe* — the tool has no way to
be talked into it; **can't silence** — it colours regardless, an honest
limitation rather than a silent strip (toolroom never rewrites a tool's
bytes, because it cannot tell a stray escape from a deliberate one).

{table}
"""


def colour_page() -> str:
    """The colour support page, rendered from the checked-in colour data.

    Reads toolroom's probed table ([livery.tools.colour_controls][]),
    not a live probe, so a docs build needs nothing on PATH and the page
    says exactly what ships — the same rule the per-tool pages follow.
    `fm toolroom.color` refreshes the data; the page follows on the next
    build.
    """
    controls = _tools.colour_controls()
    lines = [
        "| Tool | Colour on | Colour off |",
        "| ---- | --------- | ---------- |",
    ]
    for key in sorted(controls):
        _argv0, on, off, flag_on, flag_off, _pre = controls[key]
        if on == "n/a" and off == "n/a":
            lines.append(f"| `{key}` | *(pass-through wrapper)* | |")
            continue
        on_cell = f"`{' '.join(flag_on)}`" if on == "flag" and flag_on else _ON_WORD[on]
        off_cell = (
            f"`{' '.join(flag_off)}`" if off == "flag" and flag_off else _OFF_WORD[off]
        )
        lines.append(f"| `{key}` | {on_cell} | {off_cell} |")
    return _COLOUR_PAGE.format(table="\n".join(lines))


@tasks.task
def prime(
    only: Annotated[str, doc("prime just this tool")] = "",
    count: Annotated[int, doc("how many releases back to read")] = 20,
    keep: Annotated[bool, doc("leave the throwaway environments behind")] = False,
    prefix: Annotated[str, doc("drive the tiers from this prefix's bin/")] = "",
) -> None:
    """Read past releases into the option history, deepening each chain.

    Reaches below each tool's floor, up to `--count` releases further back.
    Nothing already written is touched, and a release the chain already has
    is skipped — so a prime interrupted by a rate limit is resumed by
    running it again.

    The releases are gathered **in parallel**, a bounded wave at a time —
    installing a release and reading its `--help` depends on no other
    release, and the chain assembles whatever order the observations arrive
    in. A release that will not install, or whose binary will not describe
    itself, is a **hole**: named in the report, filled by a later run, and
    never the end of the tool's walk.

    `--prefix` points at a `fm toolroom.provision` directory, and the tiers are
    driven from *its* binaries. That is not the same nicety it is on `sync`:
    uv carries CPython's download index inside itself, so a stale uv reports
    a stale newest python and the walk silently starts too low.
    """
    import shutil
    import tempfile

    from livery.toolroom_registry import _toolfetch

    _bounce_bare_call("prime")
    scratch = Path(tempfile.mkdtemp(prefix="footman-prime-"))
    lines: list[str] = []
    try:
        with _on_path(prefix), _sandboxed(scratch):
            drivers, skipped = _curated(only, _toolfetch)
            with _github_token():
                listings, unreachable = _list_phase(drivers, _toolfetch)
            skipped += [f"{key} ({why})" for key, why in sorted(unreachable.items())]

            plans: dict[str, list[_toolfetch.Release]] = {}
            records: dict[str, Record] = {}
            for driver in drivers:
                if driver.key not in listings:
                    continue
                record = _surfaces.load(_record_path(driver.key))
                if record is None or not _surfaces.versions(record):
                    skipped.append(f"{driver.key} (no record — run `sync` first)")
                    continue
                planned, refused = _plan_prime(record, listings[driver.key], count)
                if refused:
                    lines.append(
                        f"{driver.key} +0 (from {_surfaces.floor(record)}) — {refused}"
                    )
                    continue
                records[driver.key] = record
                plans[driver.key] = planned

            work = [(d, r) for d in drivers if d.key in plans for r in plans[d.key]]
            surfaces = _gather(work, scratch)
            for driver in drivers:
                if driver.key not in plans:
                    continue
                record, fresh, holes = _assemble(
                    driver, records[driver.key], plans[driver.key], surfaces
                )
                note = f" — holes: {', '.join(holes)}" if holes else ""
                lines.append(
                    f"{driver.key} +{len(fresh)} (from {_surfaces.floor(record)}){note}"
                )
    finally:
        if not keep:
            shutil.rmtree(scratch, ignore_errors=True)
    for line in lines:
        print(line)
    if skipped:
        print(f"skipped: {', '.join(skipped)}")


OBSERVATION_SCHEMA = 1
"""The observation document's shape. Bumped when a reader must know."""


@dataclass(frozen=True)
class Gathered:
    """What one platform saw, as data — the document a matrix leg hands on.

    Deliberately portable rather than a CI internal: written by
    `fm toolroom.gather --out=…`, copied off a Windows box by hand if that is
    how the week goes, and folded by `fm toolroom.assemble` wherever the store
    lives. Self-describing, because the machine that reads it is not the
    machine that wrote it.
    """

    platform: str
    """Who looked — the one fact every observation in this document shares."""
    observations: dict[str, dict[str, dict[str, Any]]]
    """`tool -> version -> {date, tag, surface}`: what this platform found."""
    holes: dict[str, list[str]] = dataclasses.field(default_factory=dict)
    """Releases this platform meant to read and could not. Carried rather
    than dropped: the assembler reports them, a later run fills them."""
    unreachable: dict[str, str] = dataclasses.field(default_factory=dict)
    """Indexes that would not answer here. Carried so the assembler can tell
    "this leg saw nothing new" from "this leg could not look"."""
    skipped: list[str] = dataclasses.field(default_factory=list)
    """Tools with no index, or no history to add to, on this platform."""

    def document(self) -> dict[str, Any]:
        return {"schema": OBSERVATION_SCHEMA, **dataclasses.asdict(self)}


@tasks.task
def gather(
    only: Annotated[str, doc("gather just this tool")] = "",
    prefix: Annotated[str, doc("drive the tiers from this prefix's bin/")] = "",
    out: Annotated[str, doc("write the observation document here")] = "",
    count: Annotated[int, doc("also reach this many releases below the floor")] = 0,
    exclude_newer: Annotated[
        str,
        doc(
            "minimum release age or UTC cutoff before observing new releases"
            " (default: workspace exclude-newer or 7d; 'none' disables)"
        ),
    ] = "",
) -> Gathered:
    """Observe every release this platform has not yet accounted for.

    Half of a refresh, and the half that must happen *on* the platform: a
    Linux box cannot tell you what a tool's `--help` says on Windows. It
    writes no store — only a document saying what this machine saw — so the
    three platforms of a matrix can run at once and nothing races for the
    files.

    What it observes: every release newer than each tool's base, every hole
    the chain reports, and the base itself when this platform has not looked
    at it yet — that last one is what makes a new platform's coverage
    converge on the versions people are actually running, in one pass.
    `--count` also reaches below the floor, for deepening a platform's
    history the way `prime` does.

    `--out` writes the document for another machine to fold; without it the
    document is returned (and printed under `--json`), which is what
    `refresh` uses when both halves run in one process.
    """
    import shutil
    import tempfile

    from livery.toolroom_registry import _toolfetch

    _bounce_bare_call("gather")
    scratch = Path(tempfile.mkdtemp(prefix="footman-gather-"))
    observations: dict[str, dict[str, dict[str, Any]]] = {}
    holes: dict[str, list[str]] = {}
    try:
        with _on_path(prefix), _sandboxed(scratch):
            with _github_token():
                work, skipped, unreachable = (
                    _work_to_do(only, count, _toolfetch, exclude_newer=exclude_newer)
                    if exclude_newer
                    else _work_to_do(only, count, _toolfetch)
                )
            surfaces = _gather(work, scratch)
            for driver, release in work:
                surface = surfaces.get(driver.key, {}).get(release.version)
                if surface is None:
                    holes.setdefault(driver.key, []).append(release.version)
                    continue
                observations.setdefault(driver.key, {})[release.version] = {
                    "date": release.date,
                    "tag": release.tag,
                    "surface": surface,
                }
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    found = Gathered(
        platform=_platform(),
        observations=observations,
        holes={key: sorted(v) for key, v in holes.items()},
        unreachable=unreachable,
        skipped=skipped,
    )
    if out:
        target = Path(out).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(found.document(), indent=1, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        print(f"wrote {target}")
    _report_gather(found)
    return found


DEFAULT_REFRESH_COOLDOWN = "7d"
"""Default minimum release age before automated refreshes observe a new release."""


def _resolve_refresh_cooldown(raw: str = "", *, root: Path | None = None) -> str | None:
    """Resolve the release-age cooldown for `gather`/`owed`/`refresh`.

    Precedence: explicit CLI *raw* (`'none'`/`'off'`/`'0'` disables), then
    workspace `[toolroom] exclude-newer`, then `[dependencies] exclude-newer`,
    then `DEFAULT_REFRESH_COOLDOWN`.
    """
    cleaned = raw.strip()
    if cleaned:
        if cleaned.lower() in ("none", "off", "0"):
            return None
        return cleaned
    ws = root if root is not None else project_root()
    if ws is not None:
        contract_file = ws / "workshop.toml"
        if contract_file.is_file():
            import tomllib

            try:
                data = tomllib.loads(contract_file.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError):
                data = {}
            for section in ("toolroom", "dependencies"):
                table = data.get(section)
                if isinstance(table, dict):
                    val = str(table.get("exclude-newer") or "").strip()
                    if val:
                        return val
    return DEFAULT_REFRESH_COOLDOWN


def _release_timestamp(release: _toolfetch.Release) -> Any:
    """UTC publication timestamp for *release*, or None when undated."""
    from datetime import UTC, datetime

    raw = (release.published or release.date).strip()
    if not raw:
        return None
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        try:
            return datetime.strptime(raw, "%Y-%m-%d").replace(
                hour=23, minute=59, second=59, tzinfo=UTC
            )
        except ValueError:
            return None
    try:
        iso = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        parsed = datetime.fromisoformat(iso)
    except ValueError:
        return None
    return (
        parsed.astimezone(UTC)
        if parsed.tzinfo is not None
        else parsed.replace(tzinfo=UTC)
    )


def _work_to_do(
    only: str,
    count: int,
    fetch: ModuleType,
    *,
    exclude_newer: str = "",
    now: Any = None,
) -> tuple[list[tuple[_drivers.Driver, _toolfetch.Release]], list[str], dict[str, str]]:
    """Every (driver, release) this platform still owes a reading of.

    The listing phase and the plan, with nothing installed and nothing
    read — what `gather` does before it starts working, and all a caller
    needs to know whether there is any work at all.
    """
    cooldown = _resolve_refresh_cooldown(exclude_newer)
    drivers, skipped = _curated(only, fetch)
    listings, unreachable = _list_phase(drivers, fetch)
    work = []
    for driver in drivers:
        if driver.key not in listings:
            continue
        record = _surfaces.load(_record_path(driver.key))
        if record is None or not _surfaces.versions(record):
            skipped.append(f"{driver.key} (no record — run `sync` first)")
            continue
        work += [
            (driver, r)
            for r in _plan_gather(
                record,
                listings[driver.key],
                count,
                extractor=_surfaces.extractor_for(driver.extractor),
                exclude_newer=cooldown,
                now=now,
            )
        ]
    return work, skipped, unreachable


@dataclass(frozen=True)
class Owed:
    """What a gather would read, without reading any of it."""

    releases: dict[str, list[str]]
    """Versions this platform owes a reading of, per tool."""
    unreachable: dict[str, str]
    """Indexes that would not answer. Not the same as nothing to do — a
    walk that cannot see an index cannot say the index has nothing new."""
    skipped: list[str]
    """Tools with no index to read, or no record to add to."""

    @property
    def total(self) -> int:
        return sum(len(v) for v in self.releases.values())


@tasks.task(effect="query")
def owed(
    only: Annotated[str, doc("ask about just this tool")] = "",
    prefix: Annotated[str, doc("drive the tiers from this prefix's bin/")] = "",
    count: Annotated[int, doc("also reach this many releases below the floor")] = 0,
    exclude_newer: Annotated[
        str,
        doc(
            "minimum release age or UTC cutoff before observing new releases"
            " (default: workspace exclude-newer or 7d; 'none' disables)"
        ),
    ] = "",
) -> Owed:
    """What this platform would read, without installing anything.

    A gather provisions every tool and then discovers there is nothing to
    observe — which is most weeks, since a store that is current stays
    current until something ships. Listing is network and nothing else, so
    the question "is there any work" can be answered before the work is
    prepared for.

    One tool must be current for the answer to be true: uv carries
    CPython's download index inside the binary, so a stale uv reports a
    stale newest python and this says "nothing owed" about a release it
    cannot see. Provision uv, ask this, and only then provision the rest.

    An index that would not answer is *not* nothing to do — `unreachable`
    is reported separately for exactly that reason.
    """
    from livery.toolroom_registry import _toolfetch

    _bounce_bare_call("owed")
    with _github_token(), _on_path(prefix):
        work, skipped, unreachable = (
            _work_to_do(only, count, _toolfetch, exclude_newer=exclude_newer)
            if exclude_newer
            else _work_to_do(only, count, _toolfetch)
        )
    releases: dict[str, list[str]] = {}
    for driver, release in work:
        releases.setdefault(driver.key, []).append(release.version)
    found = Owed(
        releases={k: sorted(v) for k, v in sorted(releases.items())},
        unreachable=unreachable,
        skipped=skipped,
    )
    if found.unreachable:
        for key, why in sorted(found.unreachable.items()):
            print(f"unreachable: {key} ({why})")
    if found.total:
        for tool, versions in found.releases.items():
            print(f"{tool}: {len(versions)} to read")
    print(f"owed: {found.total}")
    return found


def _report_gather(found: Gathered) -> None:
    """Say what this leg saw, and refuse to call a wreck a result.

    The line used to read `wrote obs-linux.json — 33 observations`, which is
    the same line a complete run prints, and the exit status was 0 with 330
    of 363 releases unread. A run that reports success while observing
    almost nothing is worse than one that fails: the document looks
    foldable, and folding it would record a platform where the tools do not
    exist.

    So the counts are always stated together — a truncated read still shows
    both — and a run whose holes outnumber its observations ends non-zero.
    Not any hole: one release whose asset has gone is ordinary, and failing
    on it would teach a weekly job's readers to ignore the exit code. Holes
    in the majority mean the machine, not the tools.
    """
    from livery.footman import fail

    seen = sum(len(v) for v in found.observations.values())
    missed = sum(len(v) for v in found.holes.values())
    print(f"{found.platform}: {seen} observed, {missed} holes")
    for key, versions in sorted(found.holes.items()):
        print(f"  holes in {key}: {', '.join(versions)}")
    for key, why in sorted(found.unreachable.items()):
        print(f"  could not read {key}: {why}")
    if found.skipped:
        print(f"  skipped: {', '.join(found.skipped)}")
    if missed and missed >= seen:
        fail(
            f"{missed} of {missed + seen} releases went unread — this is a "
            "picture of the machine, not of the tools. Fold it and the store "
            "learns that these releases do not exist here.",
            code=75,  # EX_TEMPFAIL: look again, as an unreachable index does
        )


def _plan_gather(
    record: Record,
    listing: list[_toolfetch.Release],
    count: int,
    *,
    extractor: int | None = None,
    exclude_newer: Any = DEFAULT_REFRESH_COOLDOWN,
    now: Any = None,
) -> list[_toolfetch.Release]:
    """Everything this platform still owes an answer on, newest first.

    Four kinds. Releases the chain has never seen (subject to the minimum
    release-age cooldown *exclude_newer*); releases it has seen but
    *this* platform has not (the base above all, since that is the version
    people run); releases whose reading predates the current extractor; and
    when asked, releases below the floor, the way `prime` reaches back.
    """
    from datetime import UTC, datetime

    from livery.toolroom import parse_exclude_newer

    cutoff: datetime | None = None
    if isinstance(exclude_newer, datetime):
        cutoff = (
            exclude_newer.astimezone(UTC)
            if exclude_newer.tzinfo is not None
            else exclude_newer.replace(tzinfo=UTC)
        )
    elif isinstance(exclude_newer, str):
        cleaned = exclude_newer.strip()
        if cleaned and cleaned.lower() not in ("none", "off", "0"):
            cutoff = parse_exclude_newer(
                cleaned, now=now, where="toolroom.gather --exclude-newer"
            )

    here = _platform()
    target_extractor = _surfaces.EXTRACTOR if extractor is None else extractor
    known = set(_surfaces.versions(record))
    floor = _surfaces.floor(record)
    wanted = []
    for release in listing:
        if release.version not in known and _version_tuple(
            release.version
        ) >= _version_tuple(floor):
            if cutoff is not None:
                published = _release_timestamp(release)
                if published is None or published > cutoff:
                    continue
            wanted.append(release)
    for release in listing:
        found = _surfaces.observation(record, release.version)
        if found is None:
            continue
        if here not in found.platforms or found.extractor < target_extractor:
            wanted.append(release)
    if count:
        wanted += _plan_prime(record, listing, count)[0]
    seen, unique = set(), []
    for release in wanted:
        if release.version not in seen:
            seen.add(release.version)
            unique.append(release)
    return unique


@tasks.task
def assemble(
    documents: Annotated[list[str], doc("observation documents to fold in")],
    changelog: Annotated[bool, doc("write the events into CHANGELOG.md")] = True,
) -> Refreshed:
    """Fold gathered observations into the store — the single-writer half.

    Every platform's reading of one release is folded into one surface and
    one sidecar *before* the chain is touched, so a matrix run never writes
    the churn of an option being inserted, dropped and resurrected as each
    leg's turn comes. Then releases go in oldest first, and a release the
    chain already holds is merged rather than replaced.

    One process, one owner per file. Three machines committing to
    `tool-history/` on their own would be three whole-file conflicts a week:
    git is not a merge engine for this, and the algebra is.
    """
    return _finish(
        _assemble_documents([_read_document(name) for name in documents]), changelog
    )


def _additions_only(events: dict[str, list[str]]) -> bool:
    """Whether every announced event span only added surface.

    `changes()` is a step back from newest to the predecessor, so its
    `add` key holds what the newer releases *removed* — pure forward
    additions means every span's `add` is empty. Empty events answer
    False: the graded trigger asks "is this safe to ship unattended",
    and nothing to ship is not an answer.
    """
    if not any(events.values()):
        return False
    for key, versions in events.items():
        record = _surfaces.load(_record_path(key))
        if record is None:
            continue
        span = _surfaces.changes(
            record, since=_predecessor(record, versions[0]), until=versions[-1]
        )
        if span.get("add"):
            return False
    return True


def _ingest_versions(
    versions_by_tool: dict[str, list[str]],
) -> tuple[dict[str, list[str]], bool, int]:
    """Verify every listed version that has a host or is a download record.

    Every host of the version is staged through the machine's store from any
    machine, so the checks run wherever the refresh runs. A fresh download
    version with zero hosts is a failing finding rather than a silent skip.
    """
    from livery.toolroom import DOWNLOAD_KINDS
    from livery.toolroom_registry import _ingest

    lines: dict[str, list[str]] = {}
    ok = True
    checked = 0
    store: Store | None = None
    for key, versions in sorted(versions_by_tool.items()):
        record = _surfaces.load(_record_path(key))
        if record is None:
            continue
        for version in versions:
            if not record.hosts_of(version) and record.kind not in DOWNLOAD_KINDS:
                continue
            if store is None:
                store = _bench_store()
            report = _ingest.verify(record, version, store=store)
            checked += 1
            lines.setdefault(key, []).extend(_ingest.summary(report))
            ok = ok and report.passed
    return lines, ok, checked


def _ingest_events(events: dict[str, list[str]]) -> tuple[dict[str, list[str]], bool]:
    """Verify every event version that has a host or is a download record."""
    lines, ok, _checked = _ingest_versions(events)
    return lines, ok


def _merged_versions(
    primary: dict[str, list[str]], secondary: dict[str, list[str]]
) -> dict[str, list[str]]:
    """Ordered deduplicated union of two ``{tool: [version, ...]}`` mappings."""
    merged: dict[str, list[str]] = {}
    for key in sorted({*primary, *secondary}):
        combined: list[str] = []
        for source in (primary, secondary):
            for version in source.get(key, ()):
                if version not in combined:
                    combined.append(version)
        if combined:
            merged[key] = combined
    return merged


def _finish(found: Refreshed, changelog: bool) -> Refreshed:
    """Write the note, say what happened, and refuse to call ignorance news.

    Shared by `assemble` and `refresh` rather than one calling the other: a
    nested task buffers its own output, and the report belongs to whichever
    of the two the caller actually asked for.
    """
    to_check = _merged_versions(found.read, found.events)
    if to_check:
        additions = _additions_only(found.events) if found.events else True
        ingest, ingest_ok, checked = _ingest_versions(to_check)
        found = replace(
            found,
            additions_only=additions,
            ingest=ingest,
            ingest_ok=ingest_ok and not found.rejected,
            ingest_checked=checked,
        )
    elif found.rejected:
        found = replace(found, ingest_ok=False)
    if changelog and found.events:
        entries = [
            _entry_for(key, record, versions)
            for key, versions in sorted(found.events.items())
            for record in (_surfaces.load(_record_path(key)),)
            if record is not None
        ]
        found = replace(found, wrote_changelog=_write_changelog(entries))
    _report_refresh(found)
    if found.unreachable:
        from livery.footman import fail

        fail(
            f"{len(found.unreachable)} index(es) would not answer: "
            f"{', '.join(sorted(found.unreachable))}",
            code=75,  # EX_TEMPFAIL: try again, rather than "nothing to do"
        )
    return found


def _read_document(name: str) -> dict[str, Any]:
    """One observation document, refused rather than guessed at when wrong."""
    from livery.footman import fail

    try:
        payload: dict[str, Any] = json.loads(
            Path(name).expanduser().read_text(encoding="utf-8")
        )
    except (OSError, ValueError) as bad:
        fail(f"{name}: not a readable observation document ({bad})", code=64)
    if payload.get("schema") != OBSERVATION_SCHEMA or not payload.get("platform"):
        fail(f"{name}: not an observation document this footman understands", code=64)
    return payload


def _attributed(who_skipped: dict[str, list[str]], legs: int) -> list[str]:
    """Each skip, and — where it was not unanimous — who said it.

    A skip every leg reported is a fact about the tool: the six shells are
    hand-written wherever you ask. A skip only some legs reported is a fact
    about *those boxes*, and reads as the first kind unless it says so.
    Windows has no `man`, so it alone skips the tools read from their
    manuals; unattributed, `git (no man to read the pages with)` in a
    refresh PR looks exactly like a tier nobody is refreshing, when git's
    pages had in fact been read twice over — the same bytes on Linux and
    macOS, which is all a manual has to be read on.
    """
    lines = []
    for line, who in who_skipped.items():
        unanimous = len(who) == legs
        lines.append(line if unanimous else f"{line} — {_and(sorted(who))} only")
    return lines


def _assemble_documents(documents: list[dict[str, Any]]) -> Refreshed:
    """The fold-then-insert core, shared by `assemble` and `refresh`."""
    by_release: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    meta: dict[str, dict[str, dict[str, Any]]] = {}
    unreachable: dict[str, str] = {}
    who_skipped: dict[str, list[str]] = {}
    holes: dict[str, list[str]] = {}
    for document in documents:
        platform = document["platform"]
        unreachable.update(document.get("unreachable", {}))
        for tool, missing in document.get("holes", {}).items():
            holes[tool] = sorted({*holes.get(tool, []), *missing})
        for line in document.get("skipped", []):
            who_skipped.setdefault(line, []).append(platform)
        for tool, versions in document.get("observations", {}).items():
            for version, seen in versions.items():
                by_release.setdefault(tool, {}).setdefault(version, {})[platform] = (
                    seen["surface"]
                )
                meta.setdefault(tool, {})[version] = seen

    skipped = _attributed(who_skipped, len(documents))
    read: dict[str, list[str]] = {}
    events: dict[str, list[str]] = {}
    artifacts: dict[str, list[str]] = {}
    rejected: dict[str, list[str]] = {}
    any_saved = False
    for tool, versions in sorted(by_release.items()):
        driver = _drivers.find(tool)
        record = _surfaces.load(_record_path(tool))
        if driver is None or record is None:
            skipped.append(f"{tool} (no record — run `sync` first)")
            continue
        # What the record already reached, before this fold. A release
        # above it is news; one below it is history being filled in.
        before_record = record
        highest = (_surfaces.versions(record) or [""])[0]
        record, fresh, touched = _fold_into(
            record,
            versions,
            meta[tool],
            extractor=_surfaces.extractor_for(driver.extractor),
        )
        if fresh:
            if _artifacts.lists_assets(driver) and not driver.base:
                # A verb-bound view (`ruff_format`) reads another driver's
                # binary; that driver's record carries the artifacts.
                record, lines, refused = _record_artifacts(
                    record, driver, fresh, meta[tool]
                )
                artifacts[tool] = lines
                if refused:
                    rejected[tool] = [f"{v}: {reason}" for v, reason in refused]
                    refused_versions = {v for v, _ in refused}
                    fresh = [v for v in fresh if v not in refused_versions]
                    record = _drop_versions(record, refused_versions)
                    touched = record != before_record
            if fresh:
                read[tool] = fresh
        if touched:
            # Saved for a widened coverage too, not only a new release: a
            # week where three platforms merely agreed about what they see
            # is exactly the week whose findings would otherwise be
            # recomputed from scratch every Monday.
            _surfaces.save(record, _record_path(tool))
            any_saved = True
        if fresh and (moved := _events_of(record, fresh, above=highest)):
            events[tool] = moved
    if any_saved:
        _maybe_sync_ledger(_records_dir())
    return Refreshed(
        read=read,
        events=events,
        unreachable=unreachable,
        skipped=skipped,
        holes=holes,
        artifacts=artifacts,
        rejected=rejected,
    )


def _drop_versions(record: Record, versions: set[str]) -> Record:
    """Return *record* with *versions* removed and remaining deltas resequenced."""
    kept = [
        replace(d, sequence=idx)
        for idx, d in enumerate(
            (d for d in record.deltas if d.version not in versions), start=1
        )
    ]
    return replace(record, deltas=tuple(kept))


def _record_artifacts(
    record: Record,
    driver: _drivers.Driver,
    fresh: list[str],
    meta: dict[str, dict[str, Any]],
) -> tuple[Record, list[str], list[tuple[str, str]]]:
    """Record every fresh version's artifacts; return record, lines, and refusals.

    A version whose artifact fails its `verify` rule or `allowed_origins`
    is refused and returned in the third element so the assembler omits
    it from the saved record and built index. Other transient fetch
    errors keep the surface reading so a later run can backfill hosts.
    """
    lines: list[str] = []
    refused: list[tuple[str, str]] = []
    for version in fresh:
        tag = str(meta.get(version, {}).get("tag", ""))
        try:
            record, done = _artifacts.record_version(
                record, driver, version, tag, store=_bench_store()
            )
        except _artifacts.VerificationRejectedError as error:
            lines.append(f"  REFUSED {error}")
            refused.append((version, str(error)))
            continue
        except _artifacts.ArtifactError as error:
            lines.append(f"  {error}")
            continue
        lines.extend(done.lines(driver.key))
    return record, lines, refused


def _fold_into(
    record: Record,
    versions: dict[str, dict[str, dict[str, Any]]],
    meta: dict[str, dict[str, Any]],
    *,
    extractor: int | None = None,
) -> tuple[Record, list[str], bool]:
    """Fold every platform's reading of each release into one record.

    Oldest first, so a release's delta is computed against the release that
    actually precedes it. Returns the record, what it *gained* and whether
    anything moved at all: widened coverage is not news, and must never
    read as a new release, but it is still a finding, and a finding that
    is not written down is one every Monday pays for again. A merge
    stamps the release as read by today's extractor, whatever the reading
    found; unstamped, `_plan_gather` would offer it again every run.
    """
    order = sorted(versions, key=lambda v: (_version_tuple(v), v))
    fresh: list[str] = []
    touched = False
    for version in order:
        surface, absent = _surfaces.fold(versions[version])
        platforms = sorted(versions[version])
        if _surfaces.observation(record, version) is not None:
            before = record
            record, moved = _surfaces.merge(
                record,
                version=version,
                surface=surface,
                platforms=platforms,
                absent=absent,
                extractor=extractor,
            )
            touched = touched or moved or record != before
            continue
        placed = _surfaces.place(
            record,
            version=version,
            date=meta[version]["date"],
            surface=surface,
            platforms=platforms,
            absent=absent,
            extractor=extractor,
        )
        if placed is not None:
            record = placed
            fresh.append(version)
            touched = True
    return record, fresh, touched


@dataclass(frozen=True)
class Refreshed:
    """What a refresh found — the release decision, as data.

    Returned rather than printed, so `fm --json toolroom.refresh` hands a
    scheduled job the same answer a person reads.
    """

    read: dict[str, list[str]]
    """Releases newly observed, per tool, oldest first."""
    events: dict[str, list[str]]
    """The subset of those that are *newer than anything seen before* and
    changed the tool's surface. This is the release decision and the
    CHANGELOG line at once — so a backfill, which reaches only downwards,
    is saved and reported but never announced."""
    unreachable: dict[str, str]
    """Indexes that would not answer, and why. Not the same as a tool with
    nothing new — see `_toolfetch.Unreachable`."""
    skipped: list[str]
    """Tools with no index to read, or no record to add to."""
    holes: dict[str, list[str]] = field(default_factory=dict)
    """Releases that were listed but could not be observed — an install that
    failed, a binary that would not describe itself. A hole is not an error:
    the record stays whole by construction, a later run fills it, and until
    then a change the missing release carried reads as arriving at the next
    release actually read."""
    wrote_changelog: bool = False
    """Whether the events reached `CHANGELOG.md`. False with nothing to say,
    and false when the file has no `[Unreleased]` section to write into —
    which a caller should notice rather than assume the notes got written."""
    release: bool = False
    """Whether any tool's surface moved — decision 4, in one line. A field
    rather than a property, and recomputed from `events` on construction:
    `dataclasses.asdict` serialises fields only, and this is the one value
    the scheduled job reads out of `fm --json toolroom.refresh`."""

    additions_only: bool = False
    """Whether every surface change across every announced event only ADDED
    to a tool's surface — nothing dropped, no verb withdrawn. Half of the
    graded release trigger's green light: additions cannot break a caller.
    False when there are no events at all (nothing to ship is not
    "safe to ship"). Rewordings count as additions-safe: they change what a
    stub *says*, never what a tool accepts."""

    ingest: dict[str, list[str]] = field(default_factory=dict)
    """Per announced tool, the ingest verification's lines: the verdict,
    each finding and each host's structural diff, for every event version
    that has a host (`livery.toolroom_registry._ingest`). Empty for a tool
    whose versions have no host, since there is nothing to stage."""

    ingest_ok: bool = True
    """Whether every ingest check passed on every host of every checked
    version: the other half of the green light. True when nothing had a
    host to check, so a tool read but never downloaded arms as before."""
    ingest_checked: int = 0
    """How many (tool, version) pairs ran through `_ingest.verify`."""
    artifacts: dict[str, list[str]] = field(default_factory=dict)
    """Per tool read from a forge tier, the artifact step's lines: the
    hosts each fresh version gained, the assets they came from, and any
    version whose artifacts could not be recorded."""
    rejected: dict[str, list[str]] = field(default_factory=dict)
    """Per tool, releases refused by origin pinning or `verify` rules and
    omitted from the saved record and built index."""

    @property
    def armed(self) -> bool:
        """Whether the pull request arms: additions only and every check passed."""
        return self.additions_only and self.ingest_ok

    def __post_init__(self) -> None:
        object.__setattr__(self, "release", any(self.events.values()))


@tasks.task(rehearse=True)
def refresh(
    only: Annotated[str, doc("refresh just this tool")] = "",
    prefix: Annotated[str, doc("drive the tiers from this prefix's bin/")] = "",
    changelog: Annotated[bool, doc("write the events into CHANGELOG.md")] = True,
    submit: Annotated[
        bool, doc("commit what moved on a branch and open its pull request")
    ] = False,
    exclude_newer: Annotated[
        str,
        doc(
            "minimum release age or UTC cutoff before observing new releases"
            " (default: workspace exclude-newer or 7d; 'none' disables)"
        ),
    ] = "",
) -> Refreshed:
    """Observe what is new on this platform, and fold it into the store.

    `gather` then `assemble`, in one process — the whole job when one
    machine is the whole matrix, and exactly the two halves the weekly
    workflow runs on three machines and one assembler. There is no third
    code path: what runs locally is what runs in CI, with the document
    handed across a function call instead of an artifact.

    Nothing new anywhere means nothing to release, and that is the whole
    exit condition. An index that would not answer is reported and exits
    non-zero rather than counting as "nothing new": a rename or a moved repo
    would otherwise make a tool silently untracked while the job kept
    reporting success.

    With `--submit`, a refresh that recorded any new version is committed on
    the day's branch and submitted as a pull request: armed when every change
    only added to a surface and every ingest check passed, and left for a
    person otherwise. A day's branch that origin already holds with every file
    this refresh wrote means the day's refresh is already submitted. Nothing
    moved means no branch and no pull request. A refresh asked to submit
    submits from the history of origin's default branch alone, so on another
    checkout, a branch a rehearsal runs on among them, it observes nothing and
    says so.
    """
    import livery.tools as toolroom

    if submit and not _on_default_branch(
        toolroom.git.opts(nofail=True, recorded=False)
    ):
        print(
            "  the checkout is not on origin's default branch, so the refresh"
            " observes nothing: it submits from the default branch alone"
        )
        return Refreshed(read={}, events={}, unreachable={}, skipped=[])
    found = (
        gather(only=only, prefix=prefix, exclude_newer=exclude_newer)
        if exclude_newer
        else gather(only=only, prefix=prefix)
    )
    with _github_token():
        finished = _finish(_assemble_documents([found.document()]), changelog)
    if submit:
        for line in submit_refresh(finished):
            print(line)
    return finished


def submit_refresh(
    found: Refreshed,
    *,
    git: Callable[..., Result] | None = None,
    submit: Callable[[list[str]], int] | None = None,
    on: date | None = None,
    dry_run: bool | None = None,
) -> list[str]:
    """Commit a refresh that moved something and open its pull request.

    The branch is `chore/tools-refresh-<date>`, cut from HEAD, and a
    refresh submits only from the history of origin's default branch:
    on another checkout it submits nothing and says so, and the files it
    wrote stand. When origin already
    holds the day's branch, from an earlier refresh on another machine
    or in another job, the refresh compares and moves nothing: when
    that branch holds every file this refresh wrote, with the same
    content, it submits nothing and says the day's refresh is already
    submitted; otherwise it stops, naming the branch and the files that
    differ, for a person to merge or close that pull request and run
    the refresh again. The checkout stays on its own tree either way:
    the run reads its code and declarations from the checkout after the
    refresh, and the day's branch can be cut from an older main. Origin
    is asked before anything in the checkout changes, so a refresh that
    cannot ask it leaves the checkout as the walk left it.

    The pull request is armed when `Refreshed.armed` holds, every change
    an addition and every ingest check passed, and unarmed otherwise, so
    a dropped verb or a deployment that does not stand waits for a
    person. The commit body carries the ingest lines,
    so the pull request's summary is the structural diff. A refresh that
    moved nothing opens nothing and says so. Under a dry run nothing is
    committed or submitted: the lines say what would happen, the arming
    decision included.

    *git*, *submit*, *on* and *dry_run* are the seams the tests drive;
    the defaults are the git tool handle, the runner's own submit verb,
    today, and the run's own dry-run flag. *git* answers each command
    with its exit code and output and never raises; a code this does
    not expect fails the refresh in git's own words.

    Returns:
        The lines to print, one per step.
    """
    import livery.tools as tools

    updated = sorted(
        {
            *(key for key, versions in found.events.items() if versions),
            *(key for key, versions in found.read.items() if versions),
        }
    )
    if not updated:
        return ["  nothing moved: no branch, no pull request"]
    when = on or date.today()
    branch = f"chore/tools-refresh-{when:%Y%m%d}"
    moved = ", ".join(updated)
    title = f"chore(toolroom): tool refresh {when:%Y-%m-%d}"
    reason = (
        "additions only, every ingest check passed"
        if found.armed
        else "a surface lost something, a person decides"
        if found.ingest_ok
        else "an ingest check found something, a person decides"
    )
    rehearsal = current().dry_run if dry_run is None else dry_run
    if rehearsal:
        return [
            f"  would refresh {moved} on {branch}",
            f"  would submit {'armed' if found.armed else 'unarmed'}: {reason}",
        ]
    run_git: Callable[..., Result] = git or tools.git.opts(nofail=True, recorded=False)
    body = "\n".join(
        [
            moved,
            f"ingest checks: {found.ingest_checked} version(s) checked",
            *(
                line.strip()
                for key in sorted(found.ingest)
                for line in found.ingest[key]
            ),
        ]
    )
    message = f"{title}\n\n{body}"
    tracking = f"refs/remotes/origin/{branch}"
    held = _origin_holds(run_git, branch)
    if not _on_default_branch(run_git):
        return [
            "  the checkout is not on origin's default branch, so nothing is"
            " submitted: a refresh submits from the default branch alone, and"
            " the files it wrote stand in the checkout"
        ]
    if held:
        _git_step(run_git, "fetch", "origin", f"+refs/heads/{branch}:{tracking}")
    _git_step(run_git, "switch", "-c", branch)
    _git_step(run_git, "add", "-A")
    _git_step(run_git, "commit", "-m", message)
    if held:
        differ = _differing(run_git, tracking)
        if not differ:
            return [
                f"  the day's refresh is already submitted: {branch} on origin"
                " holds every file this one wrote, so nothing is submitted"
            ]
        fail(
            f"{branch} on origin holds an earlier refresh, and this one wrote"
            f" {', '.join(differ)} differently. Merge or close that pull"
            " request, then run the refresh again; this refresh's commit"
            f" stands on the local branch {branch}."
        )
    argv = [_prog(), "submit", f"--title={title}"]
    if found.armed:
        argv.append("--armed")
    code = (submit or _run_submit)(argv)
    if code != 0:
        fail(f"the refresh's submit exited {code}; the branch {branch} stands")
    return [
        f"  refreshed {moved} on {branch}",
        f"  submitted {'armed' if found.armed else 'unarmed'}: {reason}",
    ]


def _on_default_branch(run: Callable[..., Result]) -> bool:
    """Whether HEAD is on the history of origin's default branch.

    A refresh cuts the day's branch from HEAD, so a checkout of another
    branch, a feature branch a dispatched nightly runs on among them,
    would put that branch's commits into the refresh's pull request.
    Origin's default branch is fetched as `HEAD`, so the check needs no
    branch name and holds on a checkout a merge moved on since.
    """
    _git_step(run, "fetch", "origin", "HEAD")
    answer = run("merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD")
    if answer.code not in (0, 1):
        _git_failed(("merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD"), answer)
    return answer.code == 0


def _origin_holds(run: Callable[..., Result], branch: str) -> bool:
    """Whether origin holds *branch*, asked of origin itself.

    Never read from the remote-tracking ref: a fetch does not prune, so
    the ref of a branch origin deleted at its merge would still answer.
    `git ls-remote --exit-code` answers 2 for a ref origin does not
    have; any other failure is origin not answering, and fails here.
    """
    answer = run("ls-remote", "--exit-code", "origin", f"refs/heads/{branch}")
    if answer.code in (0, 2):
        return answer.code == 0
    said = (answer.stderr or answer.stdout).strip()
    fail(
        f"could not ask origin for {branch}: git ls-remote exited {answer.code}:"
        f" {said}\n  nothing is committed; the files this refresh wrote stand"
        " in the checkout"
    )


def _differing(run: Callable[..., Result], tracking: str) -> list[str]:
    """The files the refresh's commit wrote that *tracking* holds differently.

    HEAD is the refresh's commit on the checkout's own history, and
    *tracking* is origin's tip of the day's branch, fetched. Only the
    files the commit changed are compared, a deletion included; the
    commits main gained since the branch was cut are no change of the
    refresh's. Nothing in the checkout moves.

    Returns:
        The differing files in git's order; empty when origin's branch
        holds every file the refresh wrote.
    """
    ours = _paths(
        _git_step(run, "diff-tree", "-r", "-z", "--name-only", "HEAD~1", "HEAD")
    )
    if not ours:
        return []
    return _paths(
        _git_step(
            run,
            "--literal-pathspecs",
            "diff",
            "-z",
            "--name-only",
            tracking,
            "HEAD",
            "--",
            *ours,
        )
    )


def _paths(answer: Result) -> list[str]:
    """The paths a `-z` listing names, in its order."""
    return [path for path in answer.stdout.split("\0") if path]


def _git_step(run: Callable[..., Result], *args: str) -> Result:
    """Run one git command that must succeed; its answer."""
    answer = run(*args)
    if answer.code != 0:
        _git_failed(args, answer)
    return answer


def _git_failed(args: tuple[str, ...], answer: Result) -> NoReturn:
    """Fail the refresh naming the git command and what git said."""
    command = next((arg for arg in args if not arg.startswith("-")), "")
    said = (answer.stderr or answer.stdout).strip()
    fail(f"git {command} exited {answer.code}: {said}")


def _bench_store() -> Store:
    """The bench's own store, under its room in the runner's data directory."""
    from livery.toolroom import Home, Store

    return Store(Home(default_prefix() / "store"))


def _prog() -> str:
    import livery.footman as footman

    return footman.prog()


def _run_submit(argv: list[str]) -> int:
    """Run the runner's submit named by *argv*; its exit code.

    The runner is started as this interpreter's own module, never by
    the name *argv* carries: the task's environment on a hosted runner
    has no path to the runner's console script, and the module form
    needs none. The interpreter must still exist when the submit
    starts, so nothing the refresh runs before it may delete the run's
    own environment; the walk deletes only the directories it made.
    """
    import subprocess
    import sys

    cwd, env = _spawn_context()
    command = [sys.executable, "-m", "livery.footman", *argv[1:]]
    return subprocess.run(command, check=False, cwd=cwd, env=env).returncode


def _spawn_context() -> tuple[Path, dict[str, str]]:
    """The directory and environment a raw spawn runs in, handed over on purpose.

    Inside a run they are the task's own, the overlay included, so a
    provisioned prefix's ruff is the one that formats; outside a run they
    are the process's. Passed explicitly, because a spawn the runner has
    to fill in is a note it refuses.
    """
    import os

    from livery.footman import host

    ctx = current()
    running = host()
    if running is not None and running.active:
        return Path(ctx.cwd or Path.cwd()), dict(ctx.env)
    return Path.cwd(), dict(os.environ)


# The changelog stays a checkout fact: the release-note writer edits
# the repository, never an installed copy.
_CHANGELOG = Path(_tools.__file__).resolve().parents[3] / "CHANGELOG.md"


def _entry_for(key: str, record: Record, versions: list[str]) -> str:
    """One CHANGELOG bullet for one tool's refresh.

    Per tool rather than per release: a reader cares that prek gained
    `--glob`, not which patch carried it, and a tool that moved three times
    would otherwise take three bullets to say one thing.

    The span runs from the release *before* the earliest change to the
    newest — a release compared against itself is empty by construction, so
    the predecessor is what makes the first change visible.

    Added and dropped options are named, because they are few and they are
    what someone acts on. Rewordings are counted rather than listed: a
    release can reword half a dozen descriptions without changing what the
    tool accepts, and spelling those out would make the entry a diff dump.
    """
    since = _predecessor(record, versions[0])
    span = _surfaces.changes(record, since=since, until=versions[-1])
    newest = versions[-1]
    # Two keys can share a spelling — a flag on the bare command and on one
    # of its verbs — and a reader wants to be told about `--glob` once.
    added = sorted(
        set(_surfaces.spellings(record, newest, span.get("drop", ())).values())
    )
    dropped = sorted(
        set(_surfaces.spellings(record, since, span.get("add", {})).values())
    )
    # `None` means the newer release added the verb. Anything else is a verb
    # the step back restores or amends, and which of those it is says so in
    # the newer surface rather than in the shape of the payload.
    now = (_surfaces.at(record, newest) or {}).get("verbs", {})
    gained, lost, amended = [], [], 0
    for name, moved in span.get("verbs", {}).items():
        if moved is None:
            gained.append(name)
        elif name not in now:
            lost.append(name)
        else:
            amended += 1
    reworded = len(span.get("revert", {})) + amended

    said: list[str] = []
    if added:
        said.append(f"adds {_names(added)}")
    if dropped:
        said.append(f"drops {_names(dropped)}")
    if gained:
        said.append(
            f"gains the {_names(sorted(gained))} {_plural('command', len(gained))}"
        )
    if lost:
        said.append(
            f"withdraws the {_names(sorted(lost))} {_plural('command', len(lost))}"
        )
    if reworded:
        said.append(f"rewords {reworded} {_plural('description', reworded)}")
    if "help" in span:
        said.append("restates its own description")
    if not said:  # pragma: no cover - only versions with events are offered
        said.append("changes its option surface")

    over = "" if len(versions) == 1 else f", over {len(versions)} releases"
    rest = f" It also {_and(said[1:])}." if len(said) > 1 else ""
    return f"- **{key} {newest}** {said[0]}{over}.{rest}"


def _predecessor(record: Record, version: str) -> str:
    """The observed release just older than *version*, or the oldest there is."""
    chain = _surfaces.versions(record)  # newest first
    if version in chain and chain.index(version) + 1 < len(chain):
        return chain[chain.index(version) + 1]
    return chain[-1]


def _plural(word: str, count: int) -> str:
    return word if count == 1 else f"{word}s"


def _names(items: list[str]) -> str:
    """`a`, `a` and `b`, `a`, `b` and `c` — with the flags in code spans."""
    quoted = [f"`{item}`" for item in items]
    if len(quoted) == 1:
        return quoted[0]
    return f"{', '.join(quoted[:-1])} and {quoted[-1]}"


def _and(clauses: list[str]) -> str:
    if len(clauses) == 1:
        return clauses[0]
    return f"{', '.join(clauses[:-1])} and {clauses[-1]}"


def _write_changelog(entries: list[str], path: Path | None = None) -> bool:
    """Put *entries* under `[Unreleased]` → `### Changed`, in place.

    Written rather than printed because the refresh already edits the
    records and has to land through a PR either way —
    a scheduled job that emitted release notes to stdout would be producing
    them for nobody. `### Changed` because a tool gaining a flag changes
    footman's *stub*; footman itself added nothing.
    """
    path = path or _CHANGELOG
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    lines = text.split("\n")
    try:
        start = next(
            i for i, line in enumerate(lines) if line.startswith("## [Unreleased]")
        )
    except StopIteration:
        return False
    # The next release heading bounds the section; the file may hold only one.
    end = next(
        (
            i
            for i, line in enumerate(lines[start + 1 :], start + 1)
            if line.startswith("## ")
        ),
        len(lines),
    )
    changed = next(
        (
            i
            for i, line in enumerate(lines[start:end], start)
            if line.strip() == "### Changed"
        ),
        -1,
    )
    if changed == -1:
        # Keep a Changelog's order, so a new section lands where a reader
        # expects it rather than at whichever end is easiest to append to.
        after = next(
            (
                i
                for i, line in enumerate(lines[start:end], start)
                if line.strip()
                in ("### Deprecated", "### Removed", "### Fixed", "### Security")
            ),
            end,
        )
        lines[after:after] = ["### Changed", "", *entries, ""]
    else:
        lines[changed + 2 : changed + 2] = entries
    path.write_text("\n".join(lines), encoding="utf-8")
    return True


def _report_refresh(found: Refreshed) -> None:
    """The human-readable half of what `Refreshed` carries."""
    for key, versions in found.read.items():
        moved = found.events.get(key, [])
        note = f" — events in {', '.join(moved)}" if moved else " — no change"
        print(f"{key} +{len(versions)} ({', '.join(versions)}){note}")
    if not found.read:
        print("nothing new")
    print(f"release warranted: {'yes' if found.release else 'no'}")
    for key in sorted(found.artifacts):
        for line in found.artifacts[key]:
            print(line)
    for key in sorted(found.ingest):
        for line in found.ingest[key]:
            print(line)
    if found.events or found.read or found.rejected:
        checked_note = f" ({found.ingest_checked} version(s) checked)"
        status = (
            "every check passed"
            if found.ingest_ok
            else "a finding holds the pull request for a person"
        )
        print(f"ingest checks: {status}{checked_note}")
    for key, missing in sorted(found.holes.items()):
        print(f"holes in {key}: {', '.join(missing)} — a later run fills them")
    for key, why in sorted(found.unreachable.items()):
        print(f"could not read {key}: {why}")
    if found.skipped:
        print(f"skipped: {', '.join(found.skipped)}")


def _bounce_bare_call(task: str) -> None:
    """Refuse to gather outside a run, with directions rather than a race.

    Every isolation property the parallel gather leans on — the environ
    router, the per-call env copy at the task boundary, the subprocess env
    injection — belongs to a run. Called bare, all three are absent: the
    observations would share the one real environment across threads, which
    is exactly the cross-contamination this engine exists to remove. One
    implementation, and a bouncer — never a degraded twin.
    """
    from livery.footman import fail, host

    running = host()
    if running is None or not running.active:
        fail(
            f"toolroom.{task} gathers releases in parallel and needs a run — "
            f"invoke `fm toolroom.{task}`, or drive it with "
            "livery.footman.testing.Runner in tests"
        )


def _curated(only: str, fetch: ModuleType) -> tuple[list[_drivers.Driver], list[str]]:
    """The drivers a walk can work on, and the ones it names as skipped."""
    chosen: list[_drivers.Driver] = []
    skipped: list[str] = []
    for driver in _drivers.DRIVERS:
        if only and driver.key != only:
            continue
        if not fetch.can_list(driver):
            # A hand-written stub carries the *default* provision kind, so
            # asking it names the `uv` tier for a shell nobody fetches. What
            # makes it unlistable is that nothing reads it at all.
            why = "hand-written" if driver.source == "manual" else driver.provision.kind
            skipped.append(
                f"{driver.key} ({why} tier)"
                if why != "hand-written"
                else f"{driver.key} (hand-written)"
            )
            continue
        if driver.provision.kind == "node" and (
            shutil.which("node") is None
            or (driver.provision.runtime == "bun" and shutil.which("bun") is None)
        ):
            # The same distinction, one tier over. A node-tier package is
            # installed through its runtime and its launcher runs on node,
            # so without them *every* release of the tool fails to install,
            # and each failure was recorded as a hole, which says those
            # releases could not be had. A macOS gather reported 23 of them
            # across cspell and markdownlint; with the runtime in a prefix
            # the same walk read all 23 with none missing.
            missing = "node" if shutil.which("node") is None else "bun"
            skipped.append(f"{driver.key} (no {missing} to install with)")
            continue
        if driver.provision.kind == "nuget" and shutil.which("dotnet") is None:
            # The same again for a .NET tool: the SDK installs it and
            # runs its shim, so without one every release reads as a hole.
            skipped.append(f"{driver.key} (no dotnet to install with)")
            continue
        if driver.provision.kind == "man" and shutil.which("man") is None:
            # The pages are the reading, and rendering them takes `man`.
            # Windows has no such thing, and that is not a hole: a hole
            # says a release could not be had, where this says the reader
            # is missing. The pages are the same bytes on every platform,
            # so a box that skips them loses nothing another box records.
            skipped.append(f"{driver.key} (no man to read the pages with)")
            continue
        chosen.append(driver)
    return chosen, skipped


def _list_phase(
    drivers: list[_drivers.Driver], fetch: ModuleType
) -> tuple[dict[str, list[_toolfetch.Release]], dict[str, str]]:
    """Every tool's release listing, fetched concurrently.

    Network-bound and environment-free, so plain thunks are enough.
    `Unreachable` is collected per tool rather than aborting the sweep — the
    tools that could be read still deserve their walk, and the caller
    decides what an unreadable index costs.
    """
    from livery.footman import parallel, step

    listings: dict[str, list[_toolfetch.Release]] = {}
    unreachable: dict[str, str] = {}
    lock = threading.Lock()

    def look(driver: _drivers.Driver) -> Callable[[], None]:
        def call() -> None:
            try:
                found = fetch.releases(driver)
            except fetch.Unreachable as blocked:
                with lock:
                    unreachable[driver.key] = str(blocked)
                return
            with lock:
                listings[driver.key] = found

        call.__name__ = f"list:{driver.key}"
        return call

    calls = [step(look(driver))() for driver in drivers]
    if calls:
        parallel(*calls, keep_going=True)
    return listings, unreachable


def _plan_prime(
    record: Record, listing: list[_toolfetch.Release], count: int
) -> tuple[list[_toolfetch.Release], str]:
    """Up to *count* releases below the floor — the backward walk's work.

    The floor is positioned in the *listing*, never compared by date: a base
    carries the date it was observed, so on a first prime a date test admits
    every release ever published. A floor the listing cannot place refuses
    the tool with directions rather than guessing where it belongs.
    """
    known = set(_surfaces.versions(record))
    floor = _surfaces.floor(record)
    below = [index for index, release in enumerate(listing) if release.version == floor]
    if listing and not below:
        return [], f"{floor} is not among the listed releases (sync it forward first)"
    start = below[0] + 1 if below else 0
    return [release for release in listing[start:] if release.version not in known][
        :count
    ], ""


@tasks.task(hidden=True)
def observe(
    tool: str,
    version: str,
    tag: str = "",
    date: str = "",
    published: str = "",
    requires_python: str = "",
    scratch: str = "",
) -> dict[str, Any] | None:
    """Install one release, read what it accepts, and throw it away.

    The unit of the gather, pure in (tool, version): requests for the same
    release dedupe on the futures work key, and arrival order is nobody's
    business: the record places each version at its own position whatever
    order these finish in.

    A real task deliberately, not a helper. The task boundary is what buys
    each observation its own environment: a body call copies the caller's
    overlay, so the `PATH` written around extraction here is this
    observation's alone, while the sandbox variables and prefix `PATH` the
    caller set flow in — and on into every subprocess the tiers spawn.

    `None` — a release that would not install, or a binary that would not
    describe itself — is a hole for the caller to report, never an error:
    the chain stays contiguous by construction, and a later run fills it.
    """
    from livery.toolroom_registry import _toolfetch

    driver = _drivers.find(tool)
    if driver is None or not scratch:  # pragma: no cover - engine-supplied
        return None
    # Every Release field crosses the task boundary, or a fix to the walk
    # silently reverts inside it: the publishing-window cutoff never reached
    # _install_pypi through here, so cmake 4.3.1 kept resolving at the near
    # edge and holing — while the identical install ran clean by hand.
    release = _toolfetch.Release(
        version=version,
        tag=tag,
        date=date,
        published=published,
        requires_python=requires_python,
    )
    into = Path(scratch) / f"{tool}-{version}"
    placed = _toolfetch.install(driver, release, into)
    if placed is None:
        _refuse_a_broken_environment(Path(scratch))
        return None
    try:
        with _reading(driver, placed):
            # The home this walk made, never the one a lookup would find.
            spec = _extract(driver, home=_fetched_home(driver, placed))
    finally:
        _discard(into)
    if not _describes_itself(spec):
        return None
    if spec.version and not _same_release(spec.version, version):
        # The one lie _describes_itself cannot see: a faithful description
        # of the *wrong* binary. When the release's own directory is missing
        # from PATH (or its install left no binary), the extractor resolves
        # some ambient tool instead and reads it under this release's label —
        # the help-path twin of the guard _from_click already carries. A
        # reading that names a different version is a hole, not an
        # observation.
        return None
    return _surfaces.surface_of(spec)


def _same_release(reported: str, requested: str) -> bool:
    """Whether the binary's self-reported version names *requested*.

    Repack wheels append their own component to the version they wrap —
    PyPI's ninja 1.11.1.4 carries a binary that answers `1.11.1` — so the
    reported version may be a dotted prefix of the requested one. Never the
    other way round: a binary reporting *more* components than the release
    it is supposed to be is some other binary.
    """
    return requested == reported or requested.startswith(f"{reported}.")


_ROOM_TO_WORK = 512 * 1024 * 1024
"""Free space below which an install failure stops meaning anything about
the release it was trying to fetch."""


def _refuse_a_broken_environment(scratch: Path) -> None:
    """Stop the walk when the machine, not the release, is what failed.

    A hole says something specific: *this* release could not be had — its
    asset is gone, its wheel will not build. A disk with no room says
    nothing about any release, and every observation after it fails for the
    same reason. Recorded as holes, that reads as a platform where the tools
    do not exist, and folded, it would encode exactly that lie.

    So the run ends where the disk did, with the same exit code an
    unreachable index uses: try again, rather than believe this.
    """
    import shutil as _shutil

    from livery.footman import fail

    try:
        free = _shutil.disk_usage(scratch).free
    except OSError:  # pragma: no cover - the path we just wrote to
        return
    if free < _ROOM_TO_WORK:
        fail(
            f"only {free // (1024 * 1024)} MB free under {scratch} — an install "
            "failed for want of room, and every release after it would too. "
            "Nothing was recorded: a hole means a release could not be had, "
            "not that the disk ran out.",
            code=75,  # EX_TEMPFAIL, as an unreachable index uses
        )


def _describes_itself(spec: ToolSpec) -> bool:
    """Whether a reading is a description of a tool at all.

    "It printed something" is not the test. A tool whose launcher is missing
    its interpreter still exits with prose on stdout — a Linux box without
    `node` read every npm-tier release as one bare verb, no options, help
    text reading `/usr/bin/env: 'node': No such file or directory` — and the
    extractor faithfully turned that into a surface. Recorded, it says the
    tool accepts nothing, which then folds as an absence on that platform:
    855 options "missing on Linux" for a tool that was never once run.

    So a reading must carry at least one option somewhere, and its prose must
    not be a launcher complaining. Both, because a tool with genuinely no
    options is imaginable while one whose help is an exec error is not.
    """
    if not spec.verbs:
        return False
    if not any(verb.options for verb in spec.verbs):
        return False
    lowered = (spec.help or "").lower()
    return not any(
        broken in lowered
        for broken in (
            "no such file or directory",
            "command not found",
            "is not recognized as an internal or external command",
            "cannot execute",
            "permission denied",
        )
    )


def _gather(
    work: list[tuple[_drivers.Driver, _toolfetch.Release]], scratch: Path
) -> dict[str, dict[str, dict[str, Any] | None]]:
    """Observe every (driver, release) in *work*, a bounded wave at a time.

    Each observation is a body call into `observe` — the task boundary is
    the isolation — and the wave width caps concurrent downloads and peak
    disk in one number: at most that many releases exist on disk at any
    moment. Results land keyed by tool and version, in whatever order the
    pool finishes; an observation that crashes outright simply never
    reports, which reads as a hole exactly like a release that would not
    install, with the traceback in the wave's output.
    """
    from livery.footman import current, parallel, step

    surfaces: dict[str, dict[str, dict[str, Any] | None]] = {}
    lock = threading.Lock()

    def observing(
        driver: _drivers.Driver, release: _toolfetch.Release
    ) -> Callable[[], None]:
        def call() -> None:
            surface = observe(
                tool=driver.key,
                version=release.version,
                tag=release.tag,
                date=release.date,
                published=release.published,
                requires_python=release.requires_python,
                scratch=str(scratch),
            )
            with lock:
                surfaces.setdefault(driver.key, {})[release.version] = surface

        call.__name__ = f"{driver.key}=={release.version}"
        return call

    calls = [step(observing(driver, release))() for driver, release in work]
    width = current().jobs or 8
    for start in range(0, len(calls), width):
        parallel(*calls[start : start + width], keep_going=True)
    return surfaces


def _assemble(
    driver: _drivers.Driver,
    record: Record,
    planned: list[_toolfetch.Release],
    surfaces: dict[str, dict[str, dict[str, Any] | None]],
) -> tuple[Record, list[str], list[str]]:
    """Place whatever the gather brought home; say what is missing.

    Single-threaded on purpose: the arithmetic is microseconds against the
    installs, and one writer per record means the save needs no
    coordination. Returns the record, the fresh releases oldest first,
    the order a reader tells the story in, and the holes.
    """
    observed_here = surfaces.get(driver.key, {})
    extractor = _surfaces.extractor_for(driver.extractor)
    fresh: list[str] = []
    holes: list[str] = []
    for release in planned:
        surface = observed_here.get(release.version)
        if surface is None:
            holes.append(release.version)
            continue
        placed = _surfaces.place(
            record,
            version=release.version,
            date=release.date,
            surface=surface,
            platforms=[_platform()],
            extractor=extractor,
        )
        if placed is not None:
            record = placed
            fresh.append(release.version)
    if fresh:
        chain = _surfaces.versions(record)  # newest first
        fresh.sort(key=chain.index, reverse=True)  # oldest first
        _surfaces.save(record, _record_path(driver.key))
    return record, fresh, holes


def _events_of(record: Record, fresh: list[str], *, above: str = "") -> list[str]:
    """Which of *fresh* changed the tool's surface — the release decision.

    Answered from the record rather than remembered from arrival order:
    a release's own changes are its delta against the release read
    before it. A hole just below a release makes that delta span the gap,
    so the change is attributed to the release actually read — the
    record's standing imprecision, reported as the hole.

    Only releases newer than *above* — the newest the record held before
    this fold — are considered. A walk that reaches backwards changes the
    surface at every step it takes, and every one of those steps is a
    change the tool made years ago: filling git's history announced that
    2.44.0 "adds `--no-checkout`" as though it had happened this week. What
    a changelog reports is a release nobody had seen before, not a release
    footman had not got around to reading.
    """
    ceiling = _version_tuple(above) if above else ()
    return [
        version
        for version in fresh
        # Below the ceiling is history being filled in, not news.
        if not (ceiling and _version_tuple(version) <= ceiling)
        and _surfaces.changed(record, version)
    ]


def _discard(release: Path) -> None:
    """Delete one release's directory once its surface has been read.

    The walk needs the surface, not the binary, and the surface is in hand by
    the time this is called. Without it a prime holds every release it has
    ever fetched until the run ends — ruff alone would stand up 416
    environments at once — so this is the difference between peak disk being
    one release and being all of them.

    *release* is the directory the walk made for the release under its
    scratch, never one derived from what the install answered. An
    install can answer a directory outside it, as `uv python find`
    without `--system` answers the checkout's own `.venv` when its
    interpreter is the version asked; deleting that deletes the
    interpreter the run itself runs on.
    """
    import shutil

    shutil.rmtree(release, ignore_errors=True)


index_tasks = tasks.group("index", help="The published index of the tool records")


@tasks.task(name="verify", effect="query")
def tools_verify(
    tool: Annotated[str, doc("the curated tool, as its record is named")],
    version: Annotated[
        str, doc("the version to check; the newest with a host when empty")
    ] = "",
) -> None:
    """Run the ingest checks on one version of a tool for every host, from here.

    Each host's artifact is staged through the bench's store and looked
    at; the verdict, each finding and each host's structural diff
    against the version before it print, and a finding is red.
    """
    from livery.toolroom_registry import _ingest

    record = _surfaces.load(_record_path(tool))
    if record is None:
        fail(f"no record of {tool}; the records are {', '.join(_record_names())}")
    chosen = version or next(
        (delta.version for delta in reversed(record.deltas) if delta.hosts), ""
    )
    if not chosen:
        fail(f"{tool} has no version with a host; nothing to stage")
    report = _ingest.verify(record, chosen, store=_bench_store())
    for line in _ingest.summary(report):
        print(line)
    if not report.passed:
        fail(f"{tool} {chosen}: {len(report.findings)} finding(s)")


def _record_names() -> list[str]:
    from livery.toolroom import records_in

    return [path.stem for path in records_in(_records_dir())]


@tasks.task(name="artifacts")
def tools_artifacts(
    tool: Annotated[str, doc("the curated tool, as its record is named")],
    version: Annotated[str, doc("the version to record; the newest when empty")] = "",
) -> None:
    """Record a version's release artifacts per host, then run the ingest checks.

    For a tool read from a forge tier: the release's asset for each
    host is downloaded once, hashed and written on the version line,
    a host the release has no asset for is left absent, and the nine
    checks then run on every host recorded. The record is saved before
    the checks, so a finding is red with the artifacts in place for
    the fix. A version already read from another index, as a tool has
    before it moves to its own release, is addressed by its version
    when no forge tag is known for it.
    """
    from livery.toolroom import RecordError
    from livery.toolroom_registry import _ingest, _toolfetch

    try:
        record = _surfaces.load(_record_path(tool))
    except RecordError as error:
        fail(f"{_record_path(tool)}: {error}")
    if record is None:
        fail(f"no record of {tool}; the records are {', '.join(_record_names())}")
    driver = _drivers.find(tool)
    if driver is None:
        fail(f"no driver for {tool}")
    if driver.base:
        fail(
            f"{tool} is a view of {driver.name}'s binary bound to"
            f" `{' '.join(driver.base)}`; record {driver.name}"
        )
    chosen = version or (_surfaces.versions(record) or [""])[0]
    if not chosen:
        fail(f"{tool} has no version; read one first")
    with _github_token():
        tag = ""
        if _artifacts.lists_assets(driver):
            tag = next(
                (r.tag for r in _toolfetch.releases(driver) if r.version == chosen), ""
            )
        store = _bench_store()
        try:
            record, done = _artifacts.record_version(
                record, driver, chosen, tag, store=store
            )
        except _artifacts.ArtifactError as error:
            fail(str(error))
    _surfaces.save(record, _record_path(tool))
    _maybe_sync_ledger(_records_dir())
    for line in done.lines(tool):
        print(line)
    report = _ingest.verify(record, chosen, store=store)
    for line in _ingest.summary(report):
        print(line)
    if not report.passed:
        fail(f"{tool} {chosen}: {len(report.findings)} finding(s)")


@tasks.task(name="convert", rehearse=True)
def tools_convert(
    only: Annotated[
        str, doc("convert only this tool (or comma-separated tool names)")
    ] = "",
    mise: Annotated[
        str, doc("local mise registry directory (or repo root containing registry/)")
    ] = "",
    aqua: Annotated[
        str, doc("local aqua-registry pkgs/ directory (or repo root containing pkgs/)")
    ] = "",
    out: Annotated[
        str, doc("output records directory; omitted = registry records/")
    ] = "",
    version: Annotated[
        str, doc("convert a specific release version instead of the latest")
    ] = "",
    overwrite: Annotated[
        bool, doc("replace existing record files under out instead of skipping them")
    ] = False,
) -> dict[str, object]:
    """Convert download-only tool definitions from mise and aqua into records.

    Accepts only download backends (`aqua`, `github`, `gitlab`, `http`,
    `packslip`), producing pure-data download-only records with no
    `--help` surface extraction. Refuses plugin (`asdf`, `vfox`),
    script, and language-installer backends, naming each refused
    backend. Existing record files under *out* are skipped by default
    unless *overwrite* is set, protecting curated records. Preserves
    upstream attribution, `allowed_origins`, and verification rules
    (marking tools lacking vendor verification explicitly as
    `pin-on-first-sight`).
    """
    from livery.toolroom_registry import _convert

    mise_path = Path(mise).expanduser().resolve() if mise else None
    aqua_path = Path(aqua).expanduser().resolve() if aqua else None
    out_path = Path(out).expanduser().resolve() if out else _records_dir()
    wanted = [item.strip() for item in only.split(",") if item.strip()]
    is_dry = dry_run()
    with _github_token():
        try:
            report = _convert.convert_mise_directory(
                mise_path,
                aqua_dir=aqua_path,
                only=wanted,
                version=version,
                out_dir=out_path,
                dry_run=is_dry,
                overwrite=overwrite,
                store=_bench_store(),
            )
        except _convert.ConversionError as error:
            fail(str(error))

    if not is_dry and report.converted:
        _maybe_sync_ledger(out_path)
    for item in report.converted:
        print(
            f"converted {item.name} {item.version}"
            f" ({item.source}, verify={item.verify_method},"
            f" {len(item.hosts)} host(s))"
        )
    for name, reason in sorted(report.skipped.items()):
        print(f"skipped {name}: {reason}")
    for name, reason in sorted(report.refused.items()):
        print(f"refused {name}: {reason}")
    for name, reason in sorted(report.failed.items()):
        print(f"failed {name}: {reason}")
    if wanted and (report.refused or report.failed):
        details = "; ".join(
            [
                *(f"{k}: {v}" for k, v in sorted(report.refused.items())),
                *(f"{k}: {v}" for k, v in sorted(report.failed.items())),
            ]
        )
        fail(details)
    return {
        "converted": [item.name for item in report.converted],
        "refused": dict(report.refused),
        "failed": dict(report.failed),
        "skipped": dict(report.skipped),
    }


@tasks.task(name="yank")
def tools_yank(
    tool: Annotated[str, doc("the curated tool, as its record is named")],
    version: Annotated[str, doc("the published version to mark yanked")],
    reason: Annotated[
        str, doc("non-empty reason explaining why this release is yanked")
    ],
) -> str:
    """Mark a published version yanked without mutating its artifact digests."""
    cleaned = reason.strip()
    if not cleaned:
        fail("--reason must be non-empty")
    path = _record_path(tool)
    record = _surfaces.load(path)
    if record is None:
        fail(f"no record of {tool}; the records are {', '.join(_record_names())}")
    if version not in record.versions:
        fail(f"{tool} does not track version {version}")
    deltas = tuple(
        replace(delta, yanked=cleaned) if delta.version == version else delta
        for delta in record.deltas
    )
    updated = replace(record, deltas=deltas)
    _surfaces.save(updated, path)
    print(f"yanked {tool} {version}: {cleaned}")
    return f"{tool} {version}: {cleaned}"


def _maybe_sync_ledger(records_dir: Path) -> None:
    """Append newly recorded artifact tuples when an adjacent ledger exists."""
    ledger_path = records_dir.parent / _index.IMMUTABILITY_LEDGER
    if not ledger_path.is_file():
        return
    try:
        _index.sync_immutability_ledger(records_dir, ledger_path)
    except _index.ImmutabilityError as error:
        fail(str(error))


@index_tasks.task(name="ledger")
def index_ledger(
    check: Annotated[
        bool, doc("verify records against the immutability ledger without writing")
    ] = False,
    out: Annotated[
        str, doc("ledger file path; omitted = immutability.jsonl beside records/")
    ] = "",
) -> dict[str, int]:
    """Update or check the append-only artifact immutability ledger."""
    records_dir = _records_dir()
    ledger_path = (
        Path(out).expanduser().resolve()
        if out
        else records_dir.parent / _index.IMMUTABILITY_LEDGER
    )
    if check:
        problems = _index.validate_immutability_ledger(records_dir, ledger_path)
        if problems:
            fail("toolroom immutability check failed:\n  " + "\n  ".join(problems))
        total = len(_index.read_immutability_ledger(ledger_path))
        print(f"immutability ledger ok: {total} tuple(s) verified ({ledger_path})")
        return {"added": 0, "total": total}
    try:
        added, total = _index.sync_immutability_ledger(records_dir, ledger_path)
    except _index.ImmutabilityError as error:
        fail(str(error))
    print(
        f"immutability ledger updated: +{added} tuple(s), {total} total ({ledger_path})"
    )
    return {"added": added, "total": total}


@index_tasks.task(name="build")
def index_build(
    into: Annotated[
        str, doc("the index root; omitted = docs/tools in the workspace")
    ] = "",
    from_genesis: Annotated[
        bool, doc("ignore the build already there and materialise every tool")
    ] = False,
    previous: Annotated[
        str,
        doc(
            "previous published index directory or HTTP(S) base URL to enforce"
            " digest immutability against"
        ),
    ] = "",
    from_contract: Annotated[
        bool,
        doc(
            "read [toolroom-publish] index-url and root-key from root workshop.toml"
            " when omitted"
        ),
    ] = False,
    root_key: Annotated[
        str,
        doc(
            "comma-separated root public key(s) verifying live --previous"
            " pointer.cbor (default: DEFAULT_INDEX_KEYS)"
        ),
    ] = "",
    bootstrap: Annotated[
        bool,
        doc(
            "allow HTTP 404 on live --previous pointer.cbor for first-time index"
            " bootstrap"
        ),
    ] = False,
) -> _index.Built:
    """Materialise every record into the index: a strongroom store and its pointer.

    The index is a strongroom store served as static files, one core
    blob per tool holding the tool axis, versions, and every host's
    resolved deployment, plus a separate optional surface tree for tools
    with CLI surface observations, and beside it `pointer.cbor` and
    `THIRD-PARTY-LICENSES`. A build into a directory that already holds
    one reads its pointer and reuses every tool whose record did not
    move; `--from-genesis` ignores cached reuse and rebuilds every tool,
    while still refusing any mutation of a previously published artifact
    digest.
    """
    workspace = project_root() or Path(__file__).resolve().parents[5]
    if into:
        target = Path(into).expanduser().resolve()
    elif _RECORDS is not None:
        target = _RECORDS.parent / "docs" / "tools"
    else:
        target = workspace / "docs" / "tools"
    prev_arg = previous.strip()
    root_key_arg = root_key.strip()
    if from_contract and (not prev_arg or not root_key_arg):
        contract_file = workspace / "workshop.toml"
        if contract_file.is_file():
            import tomllib

            raw_contract = tomllib.loads(contract_file.read_text(encoding="utf-8"))
            pub = raw_contract.get("toolroom-publish")
            if isinstance(pub, dict):
                if not prev_arg:
                    prev_arg = str(pub.get("index-url") or "").strip()
                if not root_key_arg:
                    root_key_arg = str(pub.get("root-key") or "").strip()
    prev_ref: Path | str | None
    if not prev_arg:
        prev_ref = None
    elif prev_arg.startswith(("http://", "https://")):
        prev_ref = prev_arg
    else:
        prev_ref = Path(prev_arg).expanduser().resolve()
    built = _index.build(
        _records_dir(),
        target,
        from_genesis=from_genesis,
        previous_index=prev_ref,
        root_keys=root_key_arg or None,
        bootstrap=bootstrap,
    )
    for name in built.rebuilt:
        print(f"built {name} {built.tools[name]}")
    if built.reused:
        print(f"reused {len(built.reused)}: {', '.join(built.reused)}")
    if built.dropped:
        print(f"dropped: {', '.join(built.dropped)}")
    print(f"pointer: {target / _index.POINTER} ({len(built.tools)} tools)")
    return built


def _git_repo_ancestor(path: Path) -> Path | None:
    """Return the enclosing git repository root of *path*, or ``None``."""
    for ancestor in (path.parent, *path.parent.parents):
        if (ancestor / ".git").exists():
            return ancestor
    return None


@index_tasks.task(name="keygen")
def index_keygen(
    out: Annotated[
        str,
        doc(
            "destination file for the 64-char hex Ed25519 signing seed"
            " (written with 0600 permissions; keep outside git)"
        ),
    ],
    overwrite: Annotated[
        bool,
        doc("allow replacing an existing seed file at --out"),
    ] = False,
) -> str:
    """Generate a rotating online CI Ed25519 pointer signing keypair.

    Writes the 32-byte seed (as 64 lowercase hex characters) to *out* with
    owner-only permissions (``0600`` on POSIX) and prints only the public key
    and ``keyid``; private seed bytes are never echoed to stdout. Refuses
    destinations inside a git repository so secret seeds are never committed
    accidentally.
    """
    import os

    from livery.toolroom import generate_keypair, key_id

    dest = Path(out).expanduser().resolve()
    repo = _git_repo_ancestor(dest)
    if repo is not None:
        fail(
            f"{dest}: refusing to write private signing seed inside git"
            f" repository {repo}; choose a path outside git"
        )
    if dest.exists() and not overwrite:
        fail(f"{dest}: already exists (pass --overwrite to replace)")
    dest.parent.mkdir(parents=True, exist_ok=True)
    seed, pub = generate_keypair()
    if os.name == "posix":
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.chmod(fd, 0o600)
            os.write(fd, (seed.hex() + "\n").encode("ascii"))
        finally:
            os.close(fd)
    else:  # pragma: no cover - Windows ACLs differ from POSIX mode bits
        dest.write_text(seed.hex() + "\n", encoding="ascii")
    kid = key_id(pub)
    print(f"seed:       {dest}")
    print(f"public-key: {pub}")
    print(f"keyid:      {kid}")
    return pub


def _resolve_root_pub(raw: str) -> str:
    """Accept a canonical key string, an OpenSSH .pub line, or a .pub file path."""
    from livery.toolroom import (
        KEY_PREFIX,
        SK_KEY_PREFIX,
        parse_openssh_public_key,
        validate_public_key,
    )

    cleaned = raw.strip()
    if not cleaned:
        fail("root public key is empty")
    if cleaned.startswith((KEY_PREFIX, SK_KEY_PREFIX)):
        validate_public_key(cleaned)
        return cleaned
    candidate = Path(cleaned).expanduser()
    if candidate.is_file():
        cleaned = candidate.read_text(encoding="utf-8").strip()
        if cleaned.startswith((KEY_PREFIX, SK_KEY_PREFIX)):
            validate_public_key(cleaned)
            return cleaned
    return parse_openssh_public_key(cleaned)


def _resolve_expiry(raw: str, *, now: datetime | None = None) -> str:
    """Resolve and validate an RFC 3339 UTC timestamp or ``<N>d`` duration."""
    from datetime import UTC, datetime, timedelta

    instant = (now or datetime.now(tz=UTC)).astimezone(UTC).replace(microsecond=0)
    cleaned = raw.strip()
    if not cleaned:
        fail("--expires is required (RFC 3339 UTC timestamp or '<N>d', e.g. '365d')")
    if cleaned.endswith("d") and cleaned[:-1].isdigit():
        days = int(cleaned[:-1])
        if days < 1:
            fail("--expires duration must be at least 1d")
        return (instant + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not cleaned.endswith("Z"):
        fail(f"--expires {cleaned!r} must be RFC 3339 UTC (ending in 'Z') or '<N>d'")
    try:
        parsed = datetime.fromisoformat(cleaned[:-1] + "+00:00")
    except ValueError as error:
        fail(f"--expires {cleaned!r} is not a valid RFC 3339 UTC timestamp: {error}")
    if parsed <= instant:
        fail(f"--expires {cleaned!r} is already expired (must be in the future)")
    return cleaned


def _onepassword_agent_sockets() -> tuple[Path, ...]:
    """Candidate 1Password SSH agent socket paths for the current platform."""
    home = Path.home()
    return (
        home
        / "Library"
        / "Group Containers"
        / "2BUA8C4S2C.com.1password"
        / "t"
        / "agent.sock",
        home / ".1password" / "agent.sock",
    )


def _ssh_sign_environments(
    ssh_agent: str,
    *,
    uses_agent: bool,
    base_env: dict[str, str],
) -> list[tuple[dict[str, str], str]]:
    """Return ordered ``(env, note)`` attempts for ``ssh-keygen -Y sign``."""
    import sys

    explicit = ssh_agent.strip()
    if explicit:
        sock_path = Path(explicit).expanduser()
        if sys.platform != "win32" and not sock_path.exists():
            fail(f"{sock_path}: SSH agent socket not found")
        env = dict(base_env)
        env["SSH_AUTH_SOCK"] = str(sock_path)
        return [(env, f"explicit SSH agent ({sock_path})")]

    current_sock = base_env.get("SSH_AUTH_SOCK", "").strip()
    discovered = [
        sock
        for sock in _onepassword_agent_sockets()
        if sock.exists() and str(sock) != current_sock
    ]
    attempts: list[tuple[dict[str, str], str]] = []
    if uses_agent and not current_sock and discovered:
        for sock in discovered:
            env = dict(base_env)
            env["SSH_AUTH_SOCK"] = str(sock)
            attempts.append((env, f"1Password SSH agent ({sock})"))
        attempts.append((dict(base_env), ""))
        return attempts

    attempts.append((dict(base_env), ""))
    if uses_agent:
        for sock in discovered:
            env = dict(base_env)
            env["SSH_AUTH_SOCK"] = str(sock)
            attempts.append((env, f"1Password SSH agent ({sock})"))
    return attempts


@index_tasks.task(name="delegate")
def index_delegate(
    public_key: Annotated[
        str,
        doc("delegated online CI pointer signing public key (ed25519:<base64>)"),
    ],
    expires: Annotated[
        str,
        doc("expiry as RFC 3339 UTC timestamp or '<N>d' duration (default: 365d)"),
    ] = "365d",
    out: Annotated[
        str,
        doc(
            "destination keys.cbor path (default: packages/toolroom-registry/keys.cbor)"
        ),
    ] = "packages/toolroom-registry/keys.cbor",
    root_ssh_key: Annotated[
        str,
        doc(
            "path to an OpenSSH key / .pub file, or an inline OpenSSH public"
            " key line (runs `ssh-keygen -Y sign -n livery-toolroom-keys` or"
            " --ssh-program for SSH agents like 1Password)"
        ),
    ] = "",
    ssh_program: Annotated[
        str,
        doc(
            "SSH signing program implementing `-Y sign` (default: ssh-keygen;"
            " e.g. /Applications/1Password.app/Contents/MacOS/op-ssh-sign)"
        ),
    ] = "ssh-keygen",
    ssh_agent: Annotated[
        str,
        doc(
            "SSH agent socket path (sets SSH_AUTH_SOCK; when omitted and"
            " signing via a public key, auto-discovers 1Password's SSH agent"
            " socket if the active agent does not hold the key)"
        ),
    ] = "",
    root_pub: Annotated[
        str,
        doc(
            "root public key string (sk-ssh-ed25519:... / ed25519:...) or path"
            " to an OpenSSH .pub file (inferred from --root-ssh-key when omitted)"
        ),
    ] = "",
    root_sig: Annotated[
        str,
        doc(
            "path to a pre-computed OpenSSH .sig file (air-gapped hardware-key"
            " signing) instead of invoking ssh-keygen"
        ),
    ] = "",
    root_seed_env: Annotated[
        str,
        doc(
            "environment variable holding a 32-byte raw Ed25519 root seed"
            " (hex or base64, for software/PIV root keys)"
        ),
    ] = "",
    append: Annotated[
        bool,
        doc("keep existing non-expired keys from --out for zero-downtime rotation"),
    ] = False,
    root_key: Annotated[
        str,
        doc(
            "comma-separated pinned root public key(s) verifying existing"
            " keys.cbor on --append (defaults to DEFAULT_INDEX_KEYS plus the"
            " signing root)"
        ),
    ] = "",
) -> str:
    """Write and verify a root-signed `keys.cbor` delegating an online signing key.

    Supports three signing paths:

    1. **SSH / 1Password / FIDO2 key (`--root-ssh-key`):** invokes
       ``ssh-keygen -Y sign -n livery-toolroom-keys`` (or ``--ssh-program``,
       such as 1Password's ``op-ssh-sign``) over the deterministic CBOR unsigned
       `keys.cbor` payload bytes so the offline private key never touches disk or
       leaves the hardware token/agent. Accepts a private/FIDO2 key file, a
       ``.pub`` file, or an inline ``ssh-ed25519 ...`` /
       ``sk-ssh-ed25519@openssh.com ...`` public key line.
    2. **Pre-computed air-gapped SSHSIG (`--root-sig` + `--root-pub`):**
       attaches and verifies an already-produced SSHSIG file.
    3. **Raw Ed25519 seed (`--root-seed-env`):** signs with a 32-byte Ed25519
       seed from the named environment variable.

    When ``--append`` is set, verifies the existing `keys.cbor` signature
    against pinned roots before carrying existing keys forward, bumps the
    monotonic ``version`` field, prints every key ID and expiry being signed,
    and verifies the resulting `keys.cbor` with ``verify_keys_document``
    before writing to *out*.
    """
    import base64
    import os
    import subprocess
    import tempfile
    from datetime import UTC, datetime

    from livery.strongroom import cbor
    from livery.toolroom import (
        DEFAULT_INDEX_KEYS,
        KEYS_SCHEMA,
        ROLE_KEYS,
        SSHSIG_KEYS_NAMESPACE,
        DelegatedKey,
        SignatureError,
        attach_sshsig,
        decode_envelope,
        decode_keys_payload,
        decode_public_key,
        ed25519_public_key,
        encode_public_key,
        key_id,
        parse_root_keys,
        sign_keys_document,
        verify_keys_document,
    )

    try:
        decode_public_key(public_key.strip())
    except SignatureError as error:
        fail(f"invalid --public-key: {error}")

    now = datetime.now(tz=UTC)
    exp_iso = _resolve_expiry(expires, now=now)
    dest = Path(out).expanduser().resolve()

    methods = sum(bool(x) for x in (root_ssh_key, root_sig, root_seed_env))
    if methods != 1:
        fail(
            "specify exactly one root signing method: --root-ssh-key,"
            " --root-sig (with --root-pub), or --root-seed-env"
        )

    seed: bytes | None = None
    key_path: Path | None = None
    inline_pub = False
    cleaned_key = root_ssh_key.strip()
    try:
        if root_seed_env:
            raw_seed = os.environ.get(root_seed_env, "").strip()
            if not raw_seed:
                fail(
                    f"root signing seed environment variable {root_seed_env!r}"
                    " is unset or empty"
                )
            try:
                seed = (
                    bytes.fromhex(raw_seed)
                    if len(raw_seed) == 64
                    else base64.b64decode(raw_seed, validate=True)
                )
            except ValueError as error:
                fail(f"{root_seed_env}: malformed Ed25519 seed ({error})")
            resolved_root = encode_public_key(ed25519_public_key(seed))
        elif root_sig:
            if not root_pub:
                fail("--root-sig requires --root-pub")
            resolved_root = _resolve_root_pub(root_pub)
        else:
            inline_pub = cleaned_key.startswith(
                ("ssh-ed25519 ", "sk-ssh-ed25519@openssh.com ")
            )
            if inline_pub:
                pub_source = root_pub or cleaned_key
            else:
                key_path = Path(cleaned_key).expanduser().resolve()
                if not key_path.is_file():
                    fail(f"{key_path}: SSH key file not found")
                default_pub = (
                    str(key_path)
                    if key_path.suffix == ".pub"
                    else str(Path(f"{key_path}.pub"))
                )
                pub_source = root_pub or default_pub
            resolved_root = _resolve_root_pub(pub_source)
    except SignatureError as error:
        fail(f"invalid root key: {error}")

    prior_version = 0
    delegated: list[DelegatedKey] = []
    if append and dest.is_file():
        try:
            existing_bytes = dest.read_bytes()
        except OSError as error:
            fail(f"{dest}: cannot read existing keys.cbor ({error})")
        try:
            verify_roots = (
                parse_root_keys(root_key)
                if root_key.strip()
                else parse_root_keys((*DEFAULT_INDEX_KEYS, resolved_root))
            )
            verify_keys_document(existing_bytes, verify_roots, now=now)
            existing_payload, _sigs = decode_envelope(existing_bytes, where=str(dest))
            existing_doc = decode_keys_payload(existing_payload, where=str(dest))
        except SignatureError as error:
            fail(
                f"{dest}: refusing --append on untrusted or tampered keys.cbor"
                f" ({error})"
            )
        raw_prior = existing_doc.get("version")
        if (
            isinstance(raw_prior, int)
            and not isinstance(raw_prior, bool)
            and raw_prior > 0
        ):
            prior_version = raw_prior
        for item in existing_doc.get("keys", []):
            if not isinstance(item, dict):
                continue
            key_str = str(item.get("key") or "")
            exp_str = str(item.get("expires") or "")
            role_str = str(item.get("role") or "pointer")
            if not key_str or key_str == public_key.strip():
                continue
            try:
                exp_dt = datetime.fromisoformat(exp_str.replace("Z", "+00:00"))
            except ValueError:
                continue
            if exp_dt > now:
                delegated.append(DelegatedKey(key_str, exp_str, role=role_str))
    elif dest.is_file():
        try:
            existing_bytes = dest.read_bytes()
            existing_payload, _sigs = decode_envelope(existing_bytes, where=str(dest))
            existing_doc = decode_keys_payload(existing_payload, where=str(dest))
        except (OSError, SignatureError):
            existing_doc = None
        if isinstance(existing_doc, dict):
            raw_prior = existing_doc.get("version")
            if (
                isinstance(raw_prior, int)
                and not isinstance(raw_prior, bool)
                and raw_prior > 0
            ):
                prior_version = raw_prior

    next_version = prior_version + 1
    delegated.append(DelegatedKey(public_key.strip(), exp_iso))
    unsigned_doc: dict[str, Any] = {
        "schema": KEYS_SCHEMA,
        "role": ROLE_KEYS,
        "version": next_version,
        "keys": [item.to_json() for item in delegated],
    }

    print(f"signing keys.cbor (version {next_version}, {len(delegated)} key(s)):")
    for item in delegated:
        print(f"  {key_id(item.key)}  role={item.role}  expires={item.expires}")

    try:
        if root_seed_env:
            assert seed is not None
            signed = sign_keys_document(seed, delegated, version=next_version)
        elif root_sig:
            sig_path = Path(root_sig).expanduser().resolve()
            if not sig_path.is_file():
                fail(f"{sig_path}: signature file not found")
            signed = attach_sshsig(
                unsigned_doc,
                resolved_root,
                sig_path.read_text(encoding="utf-8"),
                expected_namespace=SSHSIG_KEYS_NAMESPACE,
            )
        else:
            payload = cbor.encode(unsigned_doc)
            program = ssh_program.strip() or "ssh-keygen"
            uses_agent = inline_pub or (
                key_path is not None and key_path.suffix == ".pub"
            )
            attempts = _ssh_sign_environments(
                ssh_agent,
                uses_agent=uses_agent,
                base_env=dict(os.environ),
            )
            with tempfile.TemporaryDirectory(prefix="livery-delegate-") as tmpdir:
                sign_key_path = key_path
                if sign_key_path is None:
                    sign_key_path = Path(tmpdir) / "root.pub"
                    sign_key_path.write_text(cleaned_key + "\n", encoding="utf-8")
                payload_path = Path(tmpdir) / "keys-unsigned.cbor"
                payload_path.write_bytes(payload)
                cmd = [
                    program,
                    "-Y",
                    "sign",
                    "-f",
                    str(sign_key_path),
                    "-n",
                    SSHSIG_KEYS_NAMESPACE,
                    str(payload_path),
                ]
                proc: subprocess.CompletedProcess[str] | None = None
                for env, note in attempts:
                    if note:
                        print(f"  signing via {note}")
                    proc = subprocess.run(
                        cmd,
                        capture_output=True,
                        text=True,
                        check=False,
                        cwd=tmpdir,
                        env=env,
                    )
                    if proc.returncode == 0:
                        break
                assert proc is not None
                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout).strip()
                    fail(f"{program} -Y sign failed ({proc.returncode}): {detail}")
                sig_file = Path(f"{payload_path}.sig")
                if sig_file.is_file():
                    sig_text = sig_file.read_text(encoding="utf-8")
                elif "-----BEGIN SSH SIGNATURE-----" in proc.stdout:
                    sig_text = proc.stdout
                else:
                    fail(f"{program} -Y sign produced no .sig file")
                signed = attach_sshsig(
                    unsigned_doc,
                    resolved_root,
                    sig_text,
                    expected_namespace=SSHSIG_KEYS_NAMESPACE,
                )
        active = verify_keys_document(signed, resolved_root, now=now)
    except SignatureError as error:
        fail(f"keys.cbor verification failed: {error}")

    if not active:
        fail("keys.cbor contains no active non-expired pointer key")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(signed)
    print(
        f"wrote {dest} (version {next_version}, {len(active)} active key(s),"
        f" root {resolved_root})"
    )
    return str(dest)


KEY_EXPIRY_MIN_DAYS = 30
"""Minimum remaining lifetime in days required on active delegated pointer keys."""


def validate_index_keys_file(
    keys_path: Path,
    *,
    root_keys: str | Sequence[str] = (),
    now: datetime | None = None,
    min_days: int = KEY_EXPIRY_MIN_DAYS,
) -> list[str]:
    """Validate *keys_path* against *root_keys* and check 30-day expiry margin."""
    from datetime import UTC, datetime, timedelta

    from livery.toolroom import (
        DEFAULT_INDEX_KEYS,
        SignatureError,
        decode_envelope,
        decode_keys_payload,
        verify_keys_document,
    )

    if not keys_path.is_file():
        return [f"{keys_path}: keys.cbor not found"]
    try:
        raw = keys_path.read_bytes()
    except OSError as error:
        return [f"{keys_path}: cannot read keys.cbor ({error})"]

    roots: str | Sequence[str] = root_keys or DEFAULT_INDEX_KEYS
    instant = (now or datetime.now(tz=UTC)).astimezone(UTC)
    try:
        active = verify_keys_document(raw, roots, now=instant)
        payload_bytes, _sigs = decode_envelope(raw, where=str(keys_path))
        doc = decode_keys_payload(payload_bytes, where=str(keys_path))
    except SignatureError as error:
        return [f"{keys_path}: {error}"]
    if not active:
        return [
            f"{keys_path}: no active delegated pointer key;"
            " rotate via `fm toolroom.index.delegate --append`"
        ]

    best_exp: tuple[datetime, str, str] | None = None
    for entry in doc.get("keys", ()):
        if not isinstance(entry, dict):
            continue
        kid = str(entry.get("keyid") or "")
        if kid not in active:
            continue
        exp_str = str(entry.get("expires") or "")
        exp_dt = datetime.fromisoformat(exp_str[:-1] + "+00:00")
        if best_exp is None or exp_dt > best_exp[0]:
            best_exp = (exp_dt, kid, exp_str)
    assert best_exp is not None
    remaining = best_exp[0] - instant
    if remaining <= timedelta(days=min_days):
        days_left = max(0, remaining.days)
        return [
            f"{keys_path}: active delegated pointer key {best_exp[1]} expires at"
            f" {best_exp[2]} ({days_left} day(s) remaining, below {min_days}-day"
            " gate floor); rotate via `fm toolroom.index.delegate --append`"
        ]
    return []


def check_index_keys(ctx: Any) -> None:
    """Gate step checking `keys.cbor` signature validity and 30-day expiry margin."""
    import tomllib

    root = Path(ctx.root)
    contract_path = root / "workshop.toml"
    keys_rel = ""
    root_key_cfg = ""
    if contract_path.is_file():
        try:
            raw = tomllib.loads(contract_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            raw = {}
        pub = raw.get("toolroom-publish")
        if isinstance(pub, dict):
            keys_rel = str(pub.get("keys") or "").strip()
            root_key_cfg = str(pub.get("root-key") or "").strip()
    if keys_rel:
        keys_path = (root / keys_rel).resolve()
    else:
        keys_path = root / "packages" / "toolroom-registry" / "keys.cbor"
        if not keys_path.is_file():
            return
    problems = validate_index_keys_file(keys_path, root_keys=root_key_cfg)
    if problems:
        fail("toolroom index keys check failed:\n  " + "\n  ".join(problems))


def _normalize_baseline_components(
    root: Path,
    commit: str,
    ledger_path: Path,
    baseline: dict[tuple[str, str, str], _index.LedgerEntry],
    records_dir: Path | None = None,
) -> dict[tuple[str, str, str], _index.LedgerEntry]:
    """Recompute legacy JSON composite digests in *baseline* using CBOR digests.

    Temporary: replaced by native CBOR composite digests on origin/main (Phase 7).
    """
    import hashlib
    import json
    import os
    import subprocess

    from livery.toolroom import VERSION_VAR, Component, components_digest

    rec_dir = records_dir if records_dir is not None else ledger_path.parent / "records"
    if not rec_dir.is_dir():
        return baseline
    try:
        records_rel = rec_dir.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return baseline

    candidates: set[str] = set()
    for tool in {k[0] for k in baseline}:
        path = rec_dir / f"{tool}.jsonl"
        if path.is_file() and '"components"' in path.read_text(encoding="utf-8"):
            candidates.add(tool)
    if not candidates:
        return baseline

    aliases = {
        "macos-arm": "macos-arm64",
        "linux-arm": "linux-arm64",
        "windows-arm": "windows-arm64",
    }
    updated = dict(baseline)
    git_env = dict(os.environ)
    for tool in sorted(candidates):
        proc = subprocess.run(
            ["git", "show", f"{commit}:{records_rel}/{tool}.jsonl"],
            cwd=root,
            env=git_env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            continue
        for raw in proc.stdout.splitlines():
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except ValueError:
                continue
            if not isinstance(obj, dict) or not isinstance(obj.get("version"), str):
                continue
            version = obj["version"]
            artifacts = obj.get("artifacts")
            if not isinstance(artifacts, dict):
                continue
            for raw_host, raw_art in artifacts.items():
                if not isinstance(raw_art, dict):
                    continue
                raw_comps = raw_art.get("components")
                if not isinstance(raw_comps, list) or not raw_comps:
                    continue
                host = aliases.get(str(raw_host), str(raw_host))
                entry = updated.get((tool, version, host))
                if entry is None:
                    continue
                try:
                    raw_tuple = tuple(
                        Component.from_json(
                            item, where=f"{tool} {version} ({host}) components[{i}]"
                        )
                        for i, item in enumerate(raw_comps)
                    )
                except ValueError:
                    continue
                resolved_tuple = tuple(
                    Component(
                        comp.url,
                        comp.sha256,
                        comp.root.replace(VERSION_VAR, version),
                    )
                    for comp in raw_tuple
                )

                def _legacy_json_sha(comps: tuple[Component, ...]) -> str:
                    payload = json.dumps(
                        [c.to_json() for c in comps],
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=False,
                        allow_nan=False,
                    ).encode("utf-8")
                    return hashlib.sha256(payload).hexdigest()

                if entry.sha256 in (
                    _legacy_json_sha(raw_tuple),
                    _legacy_json_sha(resolved_tuple),
                ):
                    updated[(tool, version, host)] = _index.LedgerEntry(
                        entry.tool,
                        entry.version,
                        entry.host,
                        components_digest(resolved_tuple),
                        entry.published_at,
                    )
    return updated


def _git_baseline_ledger(
    root: Path, ledger_path: Path, *, records_dir: Path | None = None
) -> dict[tuple[str, str, str], _index.LedgerEntry] | None:
    """Read the baseline immutability ledger from `origin/main` when available."""
    import os
    import subprocess

    try:
        rel = ledger_path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return None
    git_env = dict(os.environ)
    try:
        base = subprocess.run(
            ["git", "merge-base", "HEAD", "origin/main"],
            cwd=root,
            env=git_env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if base.returncode != 0 or not base.stdout.strip():
            return None
        commit = base.stdout.strip()
        blob = subprocess.run(
            ["git", "show", f"{commit}:{rel}"],
            cwd=root,
            env=git_env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if blob.returncode != 0:
            return None
        # Temporary: replaced by native *-arm64 / published_at / CBOR ledger (Phase 7).
        normalized = (
            blob.stdout.replace('"macos-arm"', '"macos-arm64"')
            .replace('"linux-arm"', '"linux-arm64"')
            .replace('"windows-arm"', '"windows-arm64"')
            .replace('"published-at"', '"published_at"')
        )
        parsed = _index.parse_immutability_ledger(normalized, label=f"{commit}:{rel}")
        return _normalize_baseline_components(
            root, commit, ledger_path, parsed, records_dir=records_dir
        )
    except (OSError, subprocess.SubprocessError, _index.ImmutabilityError):
        return None


def check_index_immutability(ctx: Any) -> None:
    """Gate step enforcing the append-only artifact immutability ledger."""
    import tomllib

    root = Path(ctx.root)
    contract_path = root / "workshop.toml"
    ledger_rel = ""
    if contract_path.is_file():
        try:
            raw = tomllib.loads(contract_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            raw = {}
        pub = raw.get("toolroom-publish")
        if isinstance(pub, dict):
            ledger_rel = str(pub.get("immutability") or "").strip()
    if ledger_rel:
        ledger_path = (root / ledger_rel).resolve()
    else:
        ledger_path = (
            root / "packages" / "toolroom-registry" / _index.IMMUTABILITY_LEDGER
        )
        if not ledger_path.is_file():
            return
    records_dir = ledger_path.parent / "records"
    if not records_dir.is_dir():
        records_dir = root / "packages" / "toolroom-registry" / "records"
    baseline = _git_baseline_ledger(root, ledger_path, records_dir=records_dir)
    problems = _index.validate_immutability_ledger(
        records_dir, ledger_path, baseline_entries=baseline
    )
    if problems:
        fail("toolroom immutability check failed:\n  " + "\n  ".join(problems))


# The golden records and the stubs they render to, checked in beside the
# registry's tests. A render change fails the gate until
# `fm toolroom.goldens` moves them in the same change.
_GOLDENS = Path(__file__).resolve().parents[3] / "tests" / "goldens"


def golden_records() -> list[Record]:
    """The golden records, small and shaped to exercise the renderer."""
    return _index.load_records(_GOLDENS / "records")


def golden_path(record: Record, version: str) -> Path:
    """Where *record*'s stub at *version* is checked in."""
    return _GOLDENS / "stubs" / record.name / f"{version}.pyi.golden"


@tasks.task
def goldens(
    check: Annotated[bool, doc("report what differs instead of writing")] = False,
) -> dict[str, list[str]]:
    """Render the golden records, the golden stubs and the records' schema.

    A golden is a small record shaped to exercise the renderer, and its
    stub at every version is checked in, rendered as a consumer renders
    the version it locks. The test compares each render with its golden
    byte for byte, so a change to the renderer fails the gate until this
    verb moves the goldens in the same change, which is what keeps a
    render change deliberate. `records/record.schema.json` is the same
    kind of file, exported from the record's shape and compared by a
    test, so it moves here too. `--check` names what would move and
    writes nothing.
    """
    from livery.toolroom import Catalogue, export_schema, render_python_observation

    wrote: list[str] = []
    unchanged: list[str] = []
    schema = _records_dir() / "record.schema.json"
    scratch = schema.with_name("record.schema.json.new")
    export_schema(scratch)
    fresh = scratch.read_text(encoding="utf-8")
    scratch.unlink()
    if schema.is_file() and schema.read_text(encoding="utf-8") == fresh:
        unchanged.append("record schema")
    else:
        if not check:
            schema.write_text(fresh, encoding="utf-8")
        wrote.append("record schema")
    catalogue = Catalogue.of_records(_GOLDENS / "records")
    for record in golden_records():
        for version in _surfaces.versions(record):
            path = golden_path(record, version)
            text = render_python_observation(
                record.name, catalogue.observation(record.name, version)
            )
            if path.is_file() and path.read_text(encoding="utf-8") == text:
                unchanged.append(f"{record.name} {version}")
                continue
            if not check:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            wrote.append(f"{record.name} {version}")
    verb = "would move" if check else "wrote"
    print(f"{verb} {len(wrote)}: {', '.join(wrote) or 'none'}")
    if unchanged:
        print(f"unchanged: {len(unchanged)}")
    return {"wrote": wrote, "unchanged": unchanged}


@tasks.task
def provision(
    only: Annotated[str, doc("provision just this tool")] = "",
    prefix: Annotated[
        Path | None,
        doc("directory to materialise into; omitted = footman's data dir"),
    ] = None,
    sync_: Annotated[
        bool, doc("run `tools read` against the prefix afterwards")
    ] = False,
    clean: Annotated[bool, doc("remove the prefix when done")] = False,
    strict: Annotated[bool, doc("fail if any tier could not be provisioned")] = False,
) -> None:
    """Fetch the latest curated tools into an isolated prefix — no pollution.

    The records are read from installed binaries, so syncing against the newest
    release means having it on PATH. This gathers the latest of every curated
    tool under one isolated prefix — `uv tool install` for the PyPI wheels
    (the Rust and C++ tools included), bun's own release then `bun add` for the
    node CLIs, a release asset for the Go ones — touching nothing outside it.
    Omitted, the prefix is the `toolroom-registry` room in footman's data directory,
    which every empty-prefix reading looks in first, so provisioning once
    serves every later `sync`/`audit` on this machine. `--sync` reads the
    records against the prefix; `--clean` deletes it, which is the whole undo.

    `--strict` turns a failed tier into a failed run. Without it the table
    names what did not arrive and the run still succeeds, which is right
    for a person deciding what to do next and wrong for a job that will
    read the prefix and believe it.
    """
    from livery.toolroom_registry import _provision

    # Absolute: bun errors `ReadOnlyFileSystem` on a relative BUN_INSTALL, and
    # an absolute prefix keeps every tier's launchers and env vars unambiguous.
    # Omitted, the binaries land in the default room — the same place every
    # empty-prefix reading looks first.
    prefix = (
        Path(prefix).expanduser().resolve() if prefix is not None else default_prefix()
    )
    outcomes = _provision.provision(_drivers.DRIVERS, prefix, only=only)
    _print_outcomes(outcomes)
    if strict:
        from livery.footman import fail

        # A person at a terminal reads the table and decides what to do
        # next, so a failed tier is named and the rest carries on. A step
        # whose whole purpose is to leave a prefix complete has no such
        # judgement: a run where bun hit a rate limit still said `ok`, and
        # a half-provisioned prefix went into the gather unremarked.
        failed = [out for out in outcomes if out.status == "fail"]
        if failed:
            fail(
                "could not provision "
                + ", ".join(f"{out.key} ({out.detail})" for out in failed),
                code=70,  # EX_SOFTWARE: the prefix is not what was asked for
            )
    if sync_:
        _sync_against(prefix, only)
    else:
        print(
            f'\nput them on PATH:\n  export PATH="{_provision.bin_dir(prefix)}:$PATH"'
        )
    if clean:
        import shutil

        shutil.rmtree(prefix, ignore_errors=True)
        print(f"removed {prefix}")


_MARK = {"ok": "ok", "fail": "FAIL", "skip": "—", "deferred": "parked"}


def _print_outcomes(outcomes: list[_provision.Outcome]) -> None:
    """The provisioning result, one aligned line per tool."""
    width = max((len(o.key) for o in outcomes), default=4)
    for out in outcomes:
        mark = _MARK.get(out.status, out.status)
        print(f"{mark:<6} {out.key.ljust(width)}  {out.kind:<8} {out.detail}")


def _sync_against(prefix: Path, only: str) -> None:
    """Run `sync` with the prefix on PATH, so it reads the fresh binaries."""
    read(only=only, prefix=str(prefix))


# `platform` is everyone who read the release — "Linux", or "Linux and
# macOS", or all three — so it matches up to the sentence's full stop rather
# than a single word. It was one word when only one machine ever looked, and
# a header naming two silently stopped parsing: every stub read as
# hand-written, which is what the reference table then published.
STUBS_MODULE = "toolroom_stubs"
"""The module the docs pages' stubs are rendered as, for the docs build's renderer."""

_INDEX = """\
---
icon: lucide/layout-grid
---

# Tools

Import a tool by name (`from livery.tools import git`) and call it,
`git.commit(…)`. No declaration needed: [the bridge](../../usage.md)
translates keyword arguments into flags mechanically, and every tool on
your PATH already works. These pages document the **stubs**: what each
curated tool accepted at the versions its record was read from, with that
tool's own help text per flag.

Nothing here is a wrapper. The records are read by `fm toolroom.read`, which
asks the installed binaries what they take, and `fm toolroom.audit` reports
which tools have released a newer version since; a workspace materialises
the stubs the records render to with `fm toolroom.restub`. A flag missing
from a stub still runs — every verb ends in `**flags: Any`, so a stub can
suggest but never forbid.

Where a flag defaults *on*, its documentation names the spelling that
turns it off, because that is the one thing the bridge cannot infer:
`clean=off` emits `mkdocs build --dirty`, not `--no-clean`.

The **In-process** column is a deliberate choice, not a capability dump.
Tasks run concurrently as threads, and a tool call is normally a subprocess —
isolated, trivially parallel. A Python tool with a `[console_scripts]` entry
point *can* run in footman's own process instead, skipping the spawn:

- **default** — footman prefers in-process. `mkdocs` (macOS strips `DYLD_*`
  from subprocesses, so cairo only resolves in-process), `zensical` and
  `coverage` (pure Python) qualify, and their entry points accept an argument
  list, so they stay parallel.
- **available** — an entry point exists but running it in-process buys
  nothing: `basedpyright` ships a Python launcher that just spawns node, so
  footman subprocesses it anyway.
- **no** — a Rust/Go/Node binary with no Python entry point; always a
  subprocess.

See [the footman host page](../../footman.md) for how in-process
tools stay parallel (and the one case that can't).

{table}
"""


def _verb_tree(path: Path) -> dict[str, object]:
    """A stub's verbs, nested the way its classes are.

    A subcommand group is a nested class holding an attribute of that type
    (`class Compose` + `compose: Compose`), so the attribute name is the verb
    and the class is what hangs under it.
    """
    import ast

    def walk(node: ast.ClassDef) -> dict[str, object]:
        classes = {
            item.name: item for item in node.body if isinstance(item, ast.ClassDef)
        }
        out: dict[str, object] = {}
        for item in node.body:
            if isinstance(item, ast.FunctionDef) and not item.name.startswith("_"):
                # `flags` and `argv` are footman's own accessors, written into
                # the classes by the generator — not verbs of the tool, and
                # listing them once per class buries the real ones.
                if item.name not in ("flags", "argv"):
                    out[item.name] = None
            elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                # `build: Build[_R]` — every verb is a class, parameterised by
                # what a call returns, so the annotation is a Subscript.
                ann = item.annotation
                if isinstance(ann, ast.Subscript):
                    ann = ann.value
                if isinstance(ann, ast.Name) and ann.id in classes:
                    # A class with nothing under it is a leaf verb; one that
                    # still holds names is a subcommand group.
                    out[item.target.id] = walk(classes[ann.id]) or None
        return out

    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots = [n for n in tree.body if isinstance(n, ast.ClassDef)]
    return walk(roots[0]) if roots else {}


def _verbs_of(path: Path) -> list[str]:
    """The verbs a stub declares, dotted, for the index table.

    Dotted because that is how they are called: `compose.up`, `pip.install`,
    `tool.install`. Flattened to bare names they read as `up` and collide —
    uv's two `install` verbs are not one verb.
    """
    found: list[str] = []

    def walk(node: dict[str, object], prefix: str) -> None:
        for name, child in node.items():
            if isinstance(child, dict):
                # cast: isinstance narrows to dict[Unknown, Unknown], which
                # invariant-dict checkers refuse to pass on; the tree is
                # str-keyed by construction.
                walk(cast("dict[str, object]", child), f"{prefix}{name}.")
            else:
                found.append(f"{prefix}{name}")

    walk(_verb_tree(path), "")
    return sorted(found)


def pages(
    out: Path,
    nav: Path | None = None,
    stubs: Path | None = None,
) -> None:
    """Write one reference page per tool, plus the index table.

    Rendered from the records rather than from the installed tools, so
    the docs build needs nothing on PATH and says exactly what the records
    hold. The stubs the pages point at are written as the module
    `toolroom_stubs` under *stubs*, `<out>/../stubs/toolroom_stubs` by
    default, a search path the docs build adds for its renderer. Tools
    are ordered alphabetically. With *nav*, the Tools nav block is
    emitted into that generated tree too, so the sidebar can never fall
    behind the drivers again.
    """
    out.mkdir(parents=True, exist_ok=True)
    module = stubs if stubs is not None else out.parent / "stubs" / STUBS_MODULE
    module.mkdir(parents=True, exist_ok=True)
    (module / "__init__.pyi").write_text("", encoding="utf-8")
    stubbed: list[tuple[_drivers.Driver, Record]] = []
    for driver in sorted(_drivers.DRIVERS, key=lambda d: d.key):
        record = _surfaces.load(_record_path(driver.key))
        if record is None:
            continue
        if _surfaces.versions(record):
            (module / f"{driver.key}.pyi").write_text(
                _stub_from(driver, record), encoding="utf-8"
            )
        stubbed.append((driver, record))
    for stale in module.glob("*.pyi"):
        if stale.stem != "__init__" and stale.stem not in {d.key for d, _ in stubbed}:
            stale.unlink()
    rows = ["| Tool | Read from | In-process | Verbs |", "| --- | --- | --- | --- |"]
    for driver, record in stubbed:
        rows.append(_row(driver, record, module / f"{driver.key}.pyi"))
        (out / f"{driver.key}.md").write_text(_page(driver), encoding="utf-8")
    (out / "index.md").write_text(
        _INDEX.format(table="\n".join(rows)), encoding="utf-8"
    )
    if nav is not None:
        write_tools_nav(nav, [d.key for d, _ in stubbed])
    print(f"wrote {len(stubbed)} tool page(s) into {out}")


# The tool entries of the docs nav are emitted as the `tools` nav block
# beside the pages, so a new driver never needs a hand-edit; `nav_keys`
# reads them back for the test that fails when the sidebar falls behind
# `DRIVERS`.
_NAV_ENTRY = _re.compile(r'\{\s*"(?P<key>[^"]+)"\s*=\s*"_generated/tools/')


def write_tools_nav(generated: Path, keys: list[str]) -> Path:
    """Emit the Tools nav block's entries from *keys* into *generated*; the path.

    The block is data the docs site reads: `nav.tools.toml` beside the
    pages, a `nav` list of one-key tables, each a label to its page. The
    bench writes the file itself, since only an extension that requires
    another imports it, and the bench is no extension.
    """
    entries = "".join(f'{{ "{k}" = "_generated/tools/{k}.md" }},\n' for k in keys)
    generated.mkdir(parents=True, exist_ok=True)
    path = generated / "nav.tools.toml"
    path.write_text(
        "# The 'tools' nav block, emitted by toolroom.docs; the authored"
        f" nav.toml places it.\nnav = [\n{entries}]\n",
        encoding="utf-8",
    )
    return path


def nav_keys(block: Path) -> list[str]:
    """The tool keys the emitted Tools nav block at *block* lists, in order."""
    if not block.is_file():
        return []
    return [m["key"] for m in _NAV_ENTRY.finditer(block.read_text(encoding="utf-8"))]


def _row(driver: _drivers.Driver, record: Record, path: Path) -> str:
    """One line of the index table: what it is, and what it was read from."""
    verbs = _verbs_of(path)
    listed = ", ".join(f"`{v}`" for v in verbs[:5]) or "the tool itself"
    if len(verbs) > 5:
        listed += f", … ({len(verbs)} in all)"
    read = _surfaces.versions(record)
    if not read:
        home = f" ([docs]({driver.url}))" if driver.url else ""
        return (
            f"| [`{driver.key}`]({driver.key}.md){home} | not read yet |"
            " | the tool itself |"
        )
    newest = read[0]
    version = f"{newest} ({_and(_surfaces.platforms_of(record, newest))})"
    mode = _mode(driver, _surfaces.union(record, name=driver.name))
    home = f" ([docs]({driver.url}))" if driver.url else ""
    return (
        f"| [`{driver.key}`]({driver.key}.md){home} | {version} | {mode} | {listed} |"
    )


def _page(driver: _drivers.Driver) -> str:
    """One tool's reference page — mkdocstrings renders it from the stub.

    One directive is enough: a subcommand group is a *nested* class, which is
    a member, and the renderer walks members. `docker compose up` and its
    flags come along without the page having to name `Docker.Compose`.
    """
    home = f"[{driver.name} documentation]({driver.url})\n\n" if driver.url else ""
    return (
        f"# {driver.key}\n\n{home}"
        f"::: {STUBS_MODULE}.{driver.key}.{_class_name(driver.key)}\n"
        "    options:\n"
        "      show_root_full_path: false\n"
        "      show_source: false\n"
    )


__all__ = ["tasks"]
