"""The tools a workspace requires: six declaration sites, one lock, receipts.

A tool requirement is a name with a floor, `git` or `git>=2.40`, and
six sites declare them: the base, under `[toolroom] requires` in its
contract file, for uv, which makes the venv every step runs in; the
steps that judge a present package, each naming its tools; a listed
extension, the workspace's or one a package's set holds, under
`[toolroom] requires` in its `extension.toml`, for the tools it runs
(cmake's cmake and ninja, conan's conan), and in a `[for.<target>]`
table, for what it needs while that table applies; a plugin the
project mounts, through its `workshop.tools` entry point; a package
instance, in its `workshop.toml` under `[toolroom] requires`, for what
its extensions cannot know; and the project, in the root contract's
`[toolroom] requires`, for what belongs to the repository. The sites'
requirements union, and `toolroom.lock` at the root holds one version
per tool for the whole repository, the newest the catalogue lists that
satisfies every floor and resolves on every supported host. The root
contract's `[toolroom] hosts` names those hosts, every host key when
it is absent, and `[toolroom] index` names where the catalogue is read
from: the published index by URL, a directory holding one, or the
records that build one.

Entering the environment materialises the bundle the sites require, on
`fm sync` and on `fm toolroom.add`, into `.toolroom/` beside `.venv/`:
each locked tool is supplied through the machine's store in one of three
modes, its entry points linked into `.toolroom/bin/`, its own directories
on PATH, or no PATH at all, and a receipt in `.toolroom/state.cbor`
records the exact version, the host, the deployment's digest and what
reached PATH. A receipt is a checkout's statement of what it installed,
as the release train's receipt is a release's; `fm env.check` reads them
back and names the drift when the lock's deployment has moved under
one.

Language extensions may register workspace-level hooks on
`toolroom.post-sync`, `toolroom.check`, and `toolroom.current` to
materialise and verify language-specific tool artifacts (such as Python
type stubs) without coupling the workshop core to any language.
"""

from __future__ import annotations

import functools
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from datetime import datetime

    from livery.toolroom import (
        Catalogue,
        Env,
        Graph,
        Home,
        Listed,
        Lock,
        Locked,
        Requirement,
    )
    from livery.workshop._packages import Package

import os
import re
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, NoReturn, cast

from livery.footman import fail, prog
from livery.toolroom import (
    DEFAULT_ENV_DIR,
)
from livery.toolroom import (
    Materialised as Materialised,
)
from livery.toolroom import (
    ToolReceipt as ToolReceipt,
)
from livery.toolroom import (
    receipt_gap as receipt_gap,
)
from livery.workshop._contract import load_contract
from livery.workshop._packages import discover_packages

DEFAULT_HOSTS: tuple[str, ...] = ()
"""The hosts supported when `[toolroom] hosts` is absent; empty for
every host key, which the store names and which is read only then."""

VERDICT_PHASES = ("format", "lint", "typecheck", "typecomplete", "test")
"""The phases whose tools take no host allowance: the version is the verdict."""

PINNED_TOOLS = ("uv",)
"""The tools no allowance reaches by name: the entry pins uv."""

BASE_SITE = "the base"
"""The site of the base's own requirements, the ones every workspace has."""

_ENV_DEP_GROUPS = ("python.dev-group", "python.docs-group")
_PEP503_RE = re.compile(r"[-_.]+")
_PEP508_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_PEP508_FLOOR_RE = re.compile(r">=\s*([0-9]+(?:\.[0-9]+)*)")


def _norm_dist(name: str) -> str:
    """Normalise a distribution name per PEP 503."""
    return _PEP503_RE.sub("-", name).lower()


def _req_dist_name(spec: str) -> str:
    """Extract the PEP 503 normalised distribution name from *spec*, or empty."""
    match = _PEP508_NAME_RE.match(spec)
    return _norm_dist(match.group(1)) if match else ""


def _req_floor(spec: str) -> str:
    """Extract a ``>=X.Y`` version floor from *spec*, or empty."""
    match = _PEP508_FLOOR_RE.search(spec)
    return match.group(1) if match else ""


def _env_group_specs(root: Path) -> list[tuple[str, str]]:
    """``(query_name, requirement_spec)`` pairs from workspace dependency groups."""
    if not (root / "workshop.toml").is_file():
        return []
    from livery.workshop._queries import Query, answer

    found: list[tuple[str, str]] = []
    for query_name in _ENV_DEP_GROUPS:
        items = answer(root, Query[tuple[str, ...]](query_name))
        for item in items:
            text = item.strip()
            if text:
                found.append((query_name, text))
    return found


def _uv_lock_versions(root: Path) -> dict[str, str]:
    """Normalised package name to pinned version from ``uv.lock``; empty if absent."""
    from livery.workshop._toml import TOMLDecodeError, read_toml_section

    path = root / "uv.lock"
    if not path.is_file():
        return {}
    try:
        packages = read_toml_section(path, "package")
    except (OSError, TOMLDecodeError, UnicodeDecodeError):
        return {}
    if not isinstance(packages, list):
        return {}
    versions: dict[str, str] = {}
    for entry in packages:
        if not isinstance(entry, dict):
            continue
        raw_name = entry.get("name")
        raw_ver = entry.get("version")
        if isinstance(raw_name, str) and isinstance(raw_ver, str) and raw_ver:
            versions[_norm_dist(raw_name)] = raw_ver
    return versions


def env_tools(root: Path, listing: Catalogue) -> dict[str, str]:
    """Tools supplied by the workspace's language environment, mapped to locked version.

    Classifies every ``pypi`` tool in *listing* whose normalised distribution
    name is declared by the workspace's ``python.dev-group`` or
    ``python.docs-group`` query answers. Each matched tool maps to its pinned
    version in ``uv.lock`` (or ``""`` when ``uv.lock`` is absent or does not
    yet list it).
    """
    specs = _env_group_specs(root)
    if not specs:
        return {}
    dists = {dist for _group, spec in specs if (dist := _req_dist_name(spec))}
    if not dists:
        return {}
    uv_versions = _uv_lock_versions(root)
    matched: dict[str, str] = {}
    for name, listed in listing.tools.items():
        if listed.kind != "pypi":
            continue
        dist = _norm_dist(listed.package or name)
        if dist in dists:
            matched[name] = uv_versions.get(dist, "")
    return matched


def env_tool_floors(root: Path, listing: Catalogue) -> dict[str, tuple[str, str]]:
    """Highest ``>=`` floor per env tool from workspace dependency-group specs."""
    from livery.toolroom import version_key

    specs = _env_group_specs(root)
    if not specs:
        return {}
    by_dist: dict[str, tuple[str, str]] = {}
    for query_name, spec in specs:
        dist = _req_dist_name(spec)
        floor = _req_floor(spec)
        if not dist or not floor:
            continue
        held = by_dist.get(dist)
        if held is None or version_key(floor) > version_key(held[0]):
            by_dist[dist] = (floor, query_name)
    if not by_dist:
        return {}
    matched: dict[str, tuple[str, str]] = {}
    for name, listed in listing.tools.items():
        if listed.kind != "pypi":
            continue
        dist = _norm_dist(listed.package or name)
        if dist in by_dist:
            matched[name] = by_dist[dist]
    return matched


def tools_table(path: Path) -> dict[str, object]:
    """The `[toolroom]` table of the contract at *path*, judged; empty when absent."""
    from livery.toolroom import TABLE
    from livery.workshop._contract import (
        _package_workspace,  # pyright: ignore[reportPrivateUsage]
    )

    if not path.is_file() and _package_workspace(path) is None:
        return {}
    return dict(load_contract(path).get(TABLE) or {})


def _requires(table: dict[str, object], *, site: str) -> list[Requirement]:
    from livery.toolroom import LockError, Requirement, RequirementError

    declared = cast("list[str]", table.get("requires", []))
    try:
        return [Requirement.parse(text, site=site) for text in declared]
    except (RequirementError, LockError) as error:
        fail(str(error))


@functools.cache
def base_requirements() -> tuple[Requirement, ...]:
    """The tools the base requires in every workspace, at the site `BASE_SITE`.

    Read from the `[toolroom] requires` of the base's contract file,
    which spells them as an extension's `extension.toml` does: uv,
    which makes the venv every step runs in, so a workspace with no
    package requires it too.

    Raises:
        Failed: when an entry is not a requirement, naming it.
    """
    from livery.toolroom import TABLE
    from livery.workshop._contract_keys import base_contract

    data = base_contract()
    return tuple(_requires(dict(data.get(TABLE, {})), site=BASE_SITE))


def requirements(root: Path) -> tuple[Requirement, ...]:
    """Every requirement the six sites declare, in site order.

    The base's come first, at the site `BASE_SITE`: a workspace
    requires uv with or without a package, since its own `tasks.py`
    and tests run in the venv uv makes. The steps that judge a present
    package bring the tools they run, each requirement naming
    `step <name>` as its site, and so do the steps that judge the
    root's own files, which are judged as a package holding the root's
    set is.
    An extension's site is `extension <name>`, read from its
    ``extension.toml``'s ``[toolroom] requires`` and from each of its
    ``[for.<target>]`` tables that applies now: cmake's build tools
    are required while a package's set holds cmake, and a measurer's
    tool while the workspace lists what it measures for. An extension
    that neither the workspace lists nor a package's set holds
    declares nothing here, since listing is the only activation
    channel. A plugin the project mounts through its direct
    dependencies is `plugin <name>`, read from its entry module
    ([livery.workshop._tools.plugin_tools][]).
    """
    from livery.toolroom import LockError, Requirement, RequirementError
    from livery.workshop._extensions import extension_tools
    from livery.workshop._packages import is_sparse_checkout, package_roots

    has_packages = any(
        (root / pkg_root).is_dir() for pkg_root in package_roots(root)
    ) or is_sparse_checkout(root)
    packages = discover_packages(root) if has_packages else ()
    found: list[Requirement] = list(base_requirements())
    # The steps that judge a present package bring their tools, each
    # naming its step: unregistering a step removes its tool.
    from livery.workshop._steps import tools_for

    for tool, step in tools_for(_held(root, packages)):
        found.append(Requirement.parse(tool, site=f"step {step}"))
    try:
        declared_by_extension = extension_tools(root)
    except RuntimeError as error:
        fail(str(error))
    for extension, declared in declared_by_extension.items():
        try:
            found += [
                Requirement.parse(text, site=f"extension {extension}")
                for text in declared
            ]
        except (RequirementError, LockError) as error:
            fail(str(error))
    for plugin, declared in plugin_tools(root).items():
        try:
            found += [
                Requirement.parse(text, site=f"plugin {plugin}") for text in declared
            ]
        except (RequirementError, LockError) as error:
            fail(str(error))
    for package in packages:
        contract = package.directory / "workshop.toml"
        found += _requires(tools_table(contract), site=f"{package.path}/workshop.toml")
    found += _requires(tools_table(root / "workshop.toml"), site="workshop.toml")
    return tuple(found)


def _held(root: Path, packages: tuple[Package, ...]) -> tuple[str, ...]:
    """The extensions the root's own files and the *packages* hold.

    The root's own files, its `tasks.py` and tests, hold the root's
    set, and are judged as a package holding it is.
    """
    from livery.workshop._composition import extension_set
    from livery.workshop._extensions import root_set

    held = (name for package in packages for name in extension_set(package))
    return tuple(dict.fromkeys((*root_set(root), *held)))


def plugin_tools(root: Path) -> dict[str, tuple[str, ...]]:
    """The tools each plugin the project mounts declares, by its entry point name.

    The plugins are the ``footman.builtin`` names the project's direct
    dependencies offer, as footman's project rung mounts them. A plugin
    declares the tools its verbs need in a data module that its
    ``workshop.tools`` entry point names, under the plugin's own name:
    ``"livery.forge" = "livery.forge._dev_tools:TOOLS"``, a tuple of
    requirement strings, ``("docker?",)`` for one it can do without.
    Loading it imports that module alone, never the plugin's tasks.

    Raises:
        Failed: when a declaration is not a tuple or list of strings,
            naming the plugin.
    """
    from livery.footman import installed_entry_points, project_builtins

    declared = {entry.name: entry for entry in installed_entry_points("workshop.tools")}
    found: dict[str, tuple[str, ...]] = {}
    for name in project_builtins(root):
        entry = declared.get(name)
        if entry is None:
            continue
        value: object = entry.load()
        if not isinstance(value, (tuple, list)) or not all(
            isinstance(text, str)
            for text in value  # pyright: ignore[reportUnknownVariableType]
        ):
            fail(
                f"plugin {name}: its workshop.tools entry point ({entry.value}) is"
                ' not a tuple of requirement strings, ("docker?",)'
            )
        found[name] = tuple(str(text) for text in value)  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    return found


def host_allowed(root: Path) -> tuple[str, ...]:
    """The tools whose copy on the machine may serve: the root contract's.

    The root contract's `[toolroom] host-allowed`, each name once,
    sorted. A name no site requires yet is kept and named by the lock
    as an allowance ahead of its requirement: a workspace may allow
    `cmake` before its first C++ package arrives, and the lock's line
    is where a misspelling shows. A tool a step reads its verdict from
    refuses, naming the steps that read it: a linter that varies by
    machine makes the gate disagree with CI. `uv` refuses by name,
    since the entry pins it. A tool an extension that writes release
    notes requires refuses, naming the extension: a release's entries
    must not depend on the machine. A download whose executable is
    not named like the tool, or that has none, refuses too: the
    allowance finds the tool on PATH by its name.
    """
    from livery.toolroom import LockError, Requirement, RequirementError
    from livery.workshop._extensions import notes_tools
    from livery.workshop._steps import step_for, tools_for

    declared = cast(
        "list[str]", tools_table(root / "workshop.toml").get("host-allowed", [])
    )
    names = tuple(sorted(set(declared)))
    if not names:
        return ()
    from livery.workshop._packages import is_sparse_checkout, package_roots

    has_packages = any(
        (root / pkg_root).is_dir() for pkg_root in package_roots(root)
    ) or is_sparse_checkout(root)
    packages = discover_packages(root) if has_packages else ()
    verdicts: dict[str, set[str]] = {}
    for tool, step in tools_for(_held(root, packages)):
        if step_for(step).phase in VERDICT_PHASES:
            verdicts.setdefault(tool, set()).add(step)
    writers: dict[str, str] = {}
    for extension, requires in notes_tools(root).items():
        for line in requires:
            try:
                parsed = Requirement.parse(line, site=f"extension {extension}")
            except (RequirementError, LockError) as error:
                fail(str(error))
            writers[parsed.name] = extension
    for name in names:
        where = f"workshop.toml: [toolroom] host-allowed names {name}"
        if name in PINNED_TOOLS:
            fail(f"{where}, which takes no allowance: the entry pins {name}")
        if name in writers:
            fail(
                f"{where}, which takes no allowance: extension {writers[name]}"
                " writes the release notes with it"
            )
        if name in verdicts:
            readers = sorted(verdicts[name])
            fail(
                f"{where}, whose version is a verdict: {', '.join(readers)}"
                f" {'reads' if len(readers) == 1 else 'read'} it"
            )
    return names


def unrequired_allowances(root: Path) -> tuple[str, ...]:
    """The host-allowed names no site requires yet, sorted: allowances ahead of need."""
    required = {requirement.name for requirement in requirements(root)}
    return tuple(name for name in host_allowed(root) if name not in required)


def _host_probe_gap(listing: Catalogue, name: str, version: str, host: str) -> str:
    """Why *name* cannot be found on PATH by its own name; empty when it can."""
    from livery.toolroom import DOWNLOAD_KINDS, CatalogueError, RecordError

    listed = listing.listed(name)
    if listed.kind not in DOWNLOAD_KINDS:
        return ""
    try:
        deployment = listing.deployment(name, version, host)
    except (CatalogueError, RecordError):
        return ""
    if not deployment.entry_points:
        return (
            f"{name} has no executable; the allowance finds a tool on PATH by its name"
        )
    first = Path(deployment.entry_points[0]).name
    if first.lower().removesuffix(".exe") != name:
        return (
            f"{name}'s executable is {first}; the allowance finds a tool on PATH by"
            " its name"
        )
    return ""


def tool_names(root: Path, host: str = "") -> tuple[str, ...]:
    """The tools the sites require, each once, in the order first declared.

    With *host*, the tools required there: a requirement scoped to other
    hosts alone (``dotnet_coverage@windows``) requires nothing on it.
    """
    return tuple(
        dict.fromkeys(
            requirement.name
            for requirement in requirements(root)
            if not host or requirement.on((host,))
        )
    )


def this_host() -> str:
    """This machine's host key as the store names it: ``macos-arm64``."""
    from livery.toolroom import host_key

    return host_key()


def supported_hosts(root: Path) -> tuple[str, ...]:
    """The hosts the workspace supports and locks for, in host-key order.

    `[toolroom] hosts` names them in the requirement scope tokens:
    a family (`macos`, `linux-glibc`, `linux-musl`), a host key (`linux-arm64`),
    and either with `!` to remove it, a list of removals alone starting from
    `DEFAULT_HOSTS`. Absent, `DEFAULT_HOSTS` is supported; `"all"` expands to
    all eight `HOSTS`.

    Raises a refusal for a token that is neither a scope family nor a host
    key, and for a list that is empty or leaves no host.
    """
    from livery.toolroom import TableError, parse_hosts

    table = tools_table(root / "workshop.toml")
    try:
        return parse_hosts(
            table, where="workshop.toml: [toolroom] hosts", every=DEFAULT_HOSTS
        )
    except TableError as error:
        fail(str(error))


def index_source(root: Path) -> str:
    """Where the catalogue is read from, as `[toolroom] index` names it.

    Defaults to the published tool index when `[toolroom] index` is
    omitted. A URL is read as an index; a path, relative to the root,
    is a directory holding an index or the records that build one.
    """
    from livery.toolroom import CatalogueError
    from livery.toolroom import index_source as declared_source

    try:
        return declared_source(tools_table(root / "workshop.toml"), root)
    except CatalogueError as error:
        fail(str(error))


def has_index(root: Path) -> bool:
    """Whether *root* has a valid catalogue source (explicit or the default index)."""
    table = tools_table(root / "workshop.toml")
    if "index" not in table:
        return True
    declared = table["index"]
    return isinstance(declared, str) and bool(declared)


def store_cannot_supply(root: Path) -> str:
    """Why the store supplies nothing here; empty when it can.

    The sites require tools whatever a contract says, because the
    base requires uv: a workspace with no package still runs in the
    venv uv makes. Nothing is supplied until a lock names versions,
    and nothing can be locked until the contract names a catalogue to
    resolve against, so the two are one question with one answer a
    reader can act on.

    Empty when a lock is present, and empty for a workspace that
    requires no tool at all.
    """
    required = tool_names(root)
    if not required or current_lock(root) is not None:
        return ""
    named = ", ".join(required[:4])
    rest = f", and {len(required) - 4} more" if len(required) > 4 else ""
    lines = [
        f"the tools this workspace requires are not locked: {named}{rest}."
        " Nothing is materialised from a store without a lock, so the"
        " first verb that reaches for one fails with no executable found."
    ]
    if not has_index(root):
        lines += [
            "",
            "Name the catalogue to resolve against in workshop.toml:",
            "",
            "  [toolroom]",
            '  index = "<the published index\'s URL, or a directory of records>"',
        ]
    lines += [
        "",
        f"Then `{prog()} toolroom.lock` writes the lock and"
        f" `{prog()} sync` supplies what it names.",
    ]
    return "\n".join(lines)


def catalogue(root: Path, *, offline: bool = False) -> Catalogue:
    """The catalogue the repository resolves against.

    Reads `[toolroom] index` (or the published index by default). When
    `[toolroom] records` is configured, layers those records over the
    primary catalogue using `[toolroom] overrides`.
    """
    from livery.toolroom import (
        Catalogue,
        CatalogueError,
        index_label,
        records_source,
    )

    table = tools_table(root / "workshop.toml")
    primary = index_source(root)
    key = str(table.get("index-key", "") or "").strip()
    label = index_label(table)
    local = records_source(table, root)
    overrides = tuple(
        str(name) for name in cast("list[object]", table.get("overrides", ()))
    )
    base = _read_catalogue(primary, offline=offline, index_key=key)
    overlay = _read_records(local) if local is not None and local.is_dir() else None
    cache_key = (
        id(base),
        key,
        label,
        id(overlay) if overlay is not None else 0,
        str(local) if local is not None else "",
        overrides,
    )
    cached = _LAYERED_CATALOGUES.get(cache_key)
    if cached is not None:
        return cached
    try:
        listing = Catalogue.from_table(
            root,
            table,
            home=_home(),
            offline=offline,
            index_key=key,
            read_catalogue=lambda src, index_key="": _read_catalogue(
                src, offline=offline, index_key=index_key
            ),
            read_records=lambda _dir: (
                overlay if overlay is not None else _read_records(_dir)
            ),
        )
    except CatalogueError as error:
        fail(str(error))
    _LAYERED_CATALOGUES[cache_key] = listing
    return listing


#: The catalogues this process read, by source, mode and the source's
#: identity: one read serves every caller in the process. A sync asks
#: for the catalogue five times (the lock judged, the tools supplied,
#: the stubs written); an index by URL answers each read over the
#: network, and a records directory loads every record each time.
_CATALOGUES: dict[tuple[Any, ...], Catalogue] = {}
_LAYERED_CATALOGUES: dict[tuple[Any, ...], Catalogue] = {}


def _source_stamp(source: str) -> tuple[Any, ...] | None:
    """What identifies the catalogue at *source* now.

    None for an index by URL, whose pointer stands for the process. For
    a directory index, the pointer file's modification time and size,
    which the verbs that build an index move; for a records directory,
    every record file's. A pointer that is not there is None too, and
    the read refuses by name.
    """
    if "://" in source:
        return None
    from livery.toolroom import POINTER, records_in

    directory = Path(source)
    pointer = directory / POINTER
    if pointer.is_file():
        found = pointer.stat()
        return (found.st_mtime_ns, found.st_size)
    stamps = []
    for path in records_in(directory):
        try:
            found = path.stat()
        except OSError:
            return None
        stamps.append((path.name, found.st_mtime_ns, found.st_size))
    return tuple(stamps) or None


def forget_catalogues() -> None:
    """Drop every catalogue this process read, so the next read is fresh."""
    _CATALOGUES.clear()
    _LAYERED_CATALOGUES.clear()


def _read_catalogue(
    source: str,
    *,
    offline: bool,
    index_key: str | Sequence[str] = "",
) -> Catalogue:
    """The catalogue at *source*, records or index, with no build first.

    A source is read once per process: a second read answers from the
    first until the source's files change.
    """
    from livery.toolroom import Catalogue, CatalogueError

    norm_key = (index_key,) if isinstance(index_key, str) else tuple(index_key)
    key = (source, offline, norm_key, _source_stamp(source))
    held = _CATALOGUES.get(key)
    if held is not None:
        return held
    try:
        listing = Catalogue.at(
            source, home=_home(), offline=offline, index_key=index_key
        )
    except CatalogueError as error:
        fail(str(error))
    _CATALOGUES[key] = listing
    return listing


def _read_records(directory: Path) -> Catalogue:
    """Read a local records directory with per-process stat caching."""
    from livery.toolroom import Catalogue

    key = ("records", str(directory), _source_stamp(str(directory)))
    held = _CATALOGUES.get(key)
    if held is not None:
        return held
    listing = Catalogue.of_records(directory)
    _CATALOGUES[key] = listing
    return listing


def _home() -> Home:
    return store_home()


def store_home() -> Home:
    """The tool store's home on this machine, where every checkout's tools are.

    Returns the unified ``default_home()`` (honouring ``TOOLROOM_HOME`` first).
    When ``TOOLROOM_HOME`` is unset and ``FOOTMAN_DATA_DIR`` is set or
    ``data_dir()`` differs from its default location, falls back to
    ``Home.under(data_dir().resolve())``.
    """
    from livery.footman import data_dir
    from livery.toolroom import Home, default_home

    if os.environ.get("TOOLROOM_HOME", "").strip():
        return default_home()
    actual_data = data_dir()
    xdg = os.environ.get("XDG_DATA_HOME")
    default_data = (Path(xdg) if xdg else Path.home() / ".local" / "share") / "footman"
    if os.environ.get("FOOTMAN_DATA_DIR", "").strip() or actual_data != default_data:
        return Home.under(actual_data.resolve())
    return default_home()


def clear_tool_caches(root: Path | None) -> None:
    """Clear in-process catalogue caches and *root*'s tool receipts."""
    _CATALOGUES.clear()
    _LAYERED_CATALOGUES.clear()
    if root is not None:
        tool_env(root).clear_receipts()


def lock_path(root: Path) -> Path:
    """The lock's file, `toolroom.lock` at the root."""
    from livery.toolroom import LOCK_FILE

    return root / LOCK_FILE


def current_lock(root: Path) -> Lock | None:
    """The lock as committed, or `None` when the repository has none yet."""
    from livery.toolroom import Lock, LockError

    path = lock_path(root)
    if not path.is_file():
        return None
    try:
        return Lock.load(path)
    except LockError as error:
        fail(str(error))


def try_current_lock(root: Path) -> tuple[Lock | None, str]:
    """Read the committed lock, returning ``(None, reason)`` when validation fails."""
    from livery.footman import Failed

    try:
        return current_lock(root), ""
    except Failed as error:
        return None, str(error)


_LOCK_SECTION_RE = re.compile(r'^\s*\[tools\.(?:"([^"]+)"|([A-Za-z0-9_-]+))\]\s*$')
_LOCK_VERSION_RE = re.compile(r'^\s*version\s*=\s*["\']([^"\']+)["\']')


def locked_tool_versions(root: Path) -> dict[str, str]:
    """Locked tool versions for *root*, ``toolroom.lock`` overlaying ``uv.lock``."""
    versions = dict(_uv_lock_versions(root))
    path = lock_path(root)
    if not path.is_file():
        return versions
    lock, _reason = try_current_lock(root)
    if lock is not None:
        for name, entry in lock.tools.items():
            if entry.version:
                versions[name] = entry.version
        return versions
    current_tool = ""
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        sec = _LOCK_SECTION_RE.match(line)
        if sec is not None:
            current_tool = sec.group(1) or sec.group(2) or ""
            continue
        if line.lstrip().startswith("["):
            current_tool = ""
            continue
        if current_tool:
            ver = _LOCK_VERSION_RE.match(line)
            if ver is not None:
                versions[current_tool] = ver.group(1)
    return versions


def exclude_newer_setting(root: Path) -> str:
    """Effective toolroom ``exclude-newer`` (falls back to ``[dependencies]``)."""
    explicit = str(
        tools_table(root / "workshop.toml").get("exclude-newer", "") or ""
    ).strip()
    if explicit:
        return explicit
    from livery.workshop._dependencies import dependencies_cooldown

    return dependencies_cooldown(root)


def lock_is_current(root: Path, *, offline: bool = False) -> tuple[bool, str]:
    """Whether `toolroom.lock` is what the sites resolve to now; and what moved.

    The question `--locked` and `--check` ask, and nothing is written to
    answer it. An entry that still satisfies every floor stands, so a
    newer version published since the lock was written moves nothing:
    that is what an upgrade is for. What moves the answer is a
    requirement the lock does not hold, or holds at a version that no
    longer satisfies.

    The graphs are not compared: a delegated tool's graph is resolved
    when its version enters the lock and written beside it, so a fresh
    resolution never carries one, and reading its absence as a move
    would move every delegated entry on every check.

    Returns:
        Whether the lock on disk is current, and why not when it is
        not: no lock at all, a requirement nothing satisfies, or the
        tools whose entries would move.
    """
    from livery.toolroom import LOCK_FILE, LockError, resolve_lock

    held, invalid = try_current_lock(root)
    if invalid:
        return False, invalid
    if held is None:
        return False, f"there is no {LOCK_FILE}"
    listing = catalogue(root, offline=offline)
    try:
        glibc = str(tools_table(root / "workshop.toml").get("glibc", "") or "").strip()
        resolved_env_tools = env_tools(root, listing)
        fresh = resolve_lock(
            listing,
            with_runtimes(
                tuple(requirements(root)),
                listing,
                env_tools=tuple(resolved_env_tools),
            ),
            hosts=supported_hosts(root),
            keep=held,
            host_allowed=host_allowed(root),
            env_tools=resolved_env_tools,
            exclude_newer=exclude_newer_setting(root) or None,
            glibc=glibc,
        )
    except LockError as error:
        return False, str(error)
    current, resolved = _entries(held), _entries(fresh)
    if fresh.hosts == held.hosts and resolved == current:
        return True, ""
    names = set(resolved) | set(current)
    moved = sorted(name for name in names if resolved.get(name) != current.get(name))
    return False, f"the lock would move: {', '.join(moved)}"


def _entries(lock: Lock) -> dict[str, Locked]:
    """The lock's entries without their graphs: what the current check compares."""
    return {name: replace(entry, graph=None) for name, entry in lock.tools.items()}


def write_lock(
    root: Path,
    *,
    upgrade: tuple[str, ...] = (),
    relock: tuple[str, ...] = (),
    offline: bool = False,
    exclude_newer: str = "",
) -> Lock:
    """Resolve the sites' requirements and write the lock; the lock written.

    An entry the lock already holds stands unless it is named in
    *upgrade* or no longer satisfies; a refusal names the tool, each
    floor with its site, and the host at fault. A delegated tool whose
    version entered the lock has its graph resolved with it, and one
    named in *relock* has its graph resolved again though its version
    stands, which is what an install the graph could not satisfy asks
    for.
    """
    from livery.toolroom import LockError, resolve_lock

    listing = catalogue(root, offline=offline)
    kept, _ = try_current_lock(root)
    allowed = host_allowed(root)
    cutoff = exclude_newer.strip() or exclude_newer_setting(root) or None
    glibc = str(tools_table(root / "workshop.toml").get("glibc", "") or "").strip()
    try:
        resolved_env_tools = env_tools(root, listing)
        lock = resolve_lock(
            listing,
            with_runtimes(
                tuple(requirements(root)),
                listing,
                env_tools=tuple(resolved_env_tools),
            ),
            hosts=supported_hosts(root),
            keep=kept,
            upgrade=upgrade,
            host_allowed=allowed,
            env_tools=resolved_env_tools,
            exclude_newer=cutoff,
            glibc=glibc,
        )
    except LockError as error:
        fail(str(error))
    # What the resolution left out, an optional tool it could not serve.
    for note in lock.notes:
        print(f"  {note}")
    for name in allowed:
        if name not in lock.tools or lock.tools[name].env:
            continue
        for host in lock.tools[name].on or lock.hosts:
            if gap := _host_probe_gap(listing, name, lock.tools[name].version, host):
                fail(f"workshop.toml: [toolroom] host-allowed: {gap}")
    lock, notes = with_graphs(
        root, lock, listing, kept=kept, relock=relock, exclude_newer=cutoff
    )
    lock.save(lock_path(root))
    for note in notes:
        print(f"  {note}")
    for name in unrequired_allowances(root):
        print(f"  host-allowed: {name} is allowed and no site requires it yet")
    for note in unreached_scopes(root, lock):
        print(f"  {note}")
    for line in redundant_extension_tool_warnings(root):
        print(f"  warning: {line}")
    return lock


def redundant_extension_tool_warnings(root: Path | None = None) -> tuple[str, ...]:
    """Warn when an extension re-declares a tool already required by base or ancestors.

    Checks each active extension's top-level ``[toolroom] requires`` against
    unconditional base requirements and strict transitive ``[extension]
    requires`` ancestors. A declaration that raises a version floor or applies
    to a different host scope is not reported.
    """
    from livery.toolroom import Constraint, LockError, Requirement, RequirementError
    from livery.workshop._composition import closure
    from livery.workshop._extensions import (
        _installed_meta,  # pyright: ignore[reportPrivateUsage]
        _requires_lookup,  # pyright: ignore[reportPrivateUsage]
        installed_extensions,
        resolved_targets,
    )

    active = sorted(
        resolved_targets(root) if root is not None else installed_extensions()
    )
    lookup = _requires_lookup()
    base_reqs = [req for req in base_requirements() if not req.optional]
    warnings: list[str] = []
    for ext in active:
        decl = _installed_meta(ext)
        if decl is None or not decl.tools:
            continue
        ancestors = set(closure(decl.requires, lookup)) - {ext}
        anc_reqs: list[Requirement] = list(base_reqs)
        for anc in sorted(ancestors):
            anc_decl = _installed_meta(anc)
            if anc_decl is None:
                continue
            for raw in anc_decl.tools:
                try:
                    parsed = Requirement.parse(raw, site=f"extension {anc}")
                except (RequirementError, LockError):
                    continue
                if not parsed.optional:
                    anc_reqs.append(parsed)
        for raw in decl.tools:
            try:
                req = Requirement.parse(raw, site=f"extension {ext}")
            except (RequirementError, LockError):
                continue
            for anc_req in anc_reqs:
                if anc_req.name != req.name:
                    continue
                covers_hosts = not anc_req.scope or anc_req.scope == req.scope
                if not covers_hosts:
                    continue
                if not _constraints_implied(anc_req, req, Constraint):
                    continue
                warnings.append(
                    f"extension {ext}: [toolroom] requires {raw!r} is redundant"
                    f" ({anc_req.site} already requires {anc_req})"
                )
                break
    return tuple(warnings)


def _constraints_implied(
    anc_req: Requirement, req: Requirement, constraint_cls: type[Any]
) -> bool:
    if not req.constraints:
        return True
    if not anc_req.constraints:
        return False
    anc_set = set(anc_req.constraints)
    for constraint in req.constraints:
        if constraint in anc_set:
            continue
        if (
            constraint.op == ">="
            and anc_req.floor
            and constraint_cls(">=", constraint.target).satisfied_by(anc_req.floor)
        ):
            continue
        return False
    return True


def unreached_scopes(root: Path, lock: Lock) -> list[str]:
    """One line per scoped requirement no locked host matches, and so locks nothing."""
    lines: list[str] = []
    seen: set[str] = set()
    for requirement in requirements(root):
        if not requirement.scope or requirement.name in lock.tools:
            continue
        spelled = str(requirement)
        if spelled in seen or requirement.on(lock.hosts):
            continue
        seen.add(spelled)
        described = (
            ", ".join(requirement.scope.include)
            if requirement.scope.include and not requirement.scope.exclude
            else str(requirement.scope)
        )
        lines.append(
            f"{spelled} ({requirement.site}): no locked host is {described}; not locked"
        )
    return lines


def _node_executable(root: Path) -> tuple[Path | None, str, str]:
    """Materialised node executable, version, and refusal message if absent."""
    held = tool_receipts(root).get("node")
    if held is None:
        return None, "", "node is not materialised here; the next lock writes it"
    node = Path(held.tool_dir) / "bin" / exe("node")
    if not node.is_file():
        node = Path(held.tool_dir) / exe("node")
    if not node.is_file():
        return (
            None,
            "",
            f"the node receipt names no executable under {held.tool_dir}",
        )
    return node, held.version, ""


def _bun_executable(root: Path) -> tuple[Path | None, str, str]:
    """Materialised bun executable, version, and refusal message if absent."""
    held = tool_receipts(root).get("bun")
    if held is None:
        return None, "", "bun is not materialised here; the next lock writes it"
    bun = Path(held.tool_dir) / "bin" / exe("bun")
    if not bun.is_file():
        bun = Path(held.tool_dir) / exe("bun")
    if not bun.is_file():
        return (
            None,
            "",
            f"the bun receipt names no executable under {held.tool_dir}",
        )
    return bun, held.version, ""


def resolve_graph(
    root: Path,
    name: str,
    package: str,
    version: str,
    *,
    kind: str,
    runtime: str,
    exclude_newer: datetime | str | None = None,
) -> tuple[Graph | None, str]:
    """Resolve *package* at *version* into an embedded `Graph`; the graph or why not."""
    _ = name
    from livery.toolroom import resolve_graph as env_resolve_graph
    from livery.workshop._pythons import python_floor

    if kind == "pypi":
        return env_resolve_graph(
            package,
            version,
            kind="pypi",
            python_version=python_floor(root),
            uv_version=_tool_version(root, "uv"),
            exclude_newer=exclude_newer,
        )
    if kind == "npm":
        if runtime == "node":
            node, node_version, missing = _node_executable(root)
            if node is None:
                return None, missing
            return env_resolve_graph(
                package,
                version,
                kind="npm",
                runtime=runtime,
                node=node,
                node_version=node_version,
                exclude_newer=exclude_newer,
            )
        if runtime == "bun":
            bun, bun_version, missing = _bun_executable(root)
            if bun is None:
                return None, missing
            return env_resolve_graph(
                package,
                version,
                kind="npm",
                runtime=runtime,
                bun=bun,
                bun_version=bun_version,
                exclude_newer=exclude_newer,
            )
        return None, f"a graph of a {runtime} tool is not written yet"
    return None, f"unsupported delegated graph kind {kind!r}"


def _tool_version(root: Path, name: str) -> str:
    """The version the lock pins for *name*, or empty when it holds none."""
    lock, _ = try_current_lock(root)
    held = lock.tools.get(name) if lock is not None else None
    return held.version if held is not None else ""


def exe(name: str) -> str:
    """*name* as this platform spells an executable."""
    return f"{name}.exe" if sys.platform == "win32" else name


def _graph_path(locked: Locked) -> Path | None:
    """Materialise *locked*'s embedded graph under the home store, if present."""
    if locked.graph is None:
        return None
    return _home().materialize_graph(locked.graph)


def with_graphs(
    root: Path,
    lock: Lock,
    listing: Catalogue,
    *,
    kept: Lock | None = None,
    relock: tuple[str, ...] = (),
    exclude_newer: datetime | str | None = None,
) -> tuple[Lock, list[str]]:
    """*lock* with an embedded graph per delegated tool, and what to say about it."""
    from livery.toolroom import with_graphs as env_with_graphs

    def _resolve(
        package: str,
        version: str,
        *,
        kind: str,
        runtime: str = "",
        exclude_newer: datetime | str | None = None,
        **_kwargs: Any,
    ) -> tuple[Graph | None, str]:
        return resolve_graph(
            root,
            package,
            package,
            version,
            kind=kind,
            runtime=runtime,
            exclude_newer=exclude_newer,
        )

    return env_with_graphs(
        lock,
        listing,
        kept=kept,
        relock=relock,
        exclude_newer=exclude_newer,
        resolver=_resolve,
    )


def runtime_of(listed: Listed) -> str:
    """The runtime a tool runs on: `python`, `node`/`bun`, or `dotnet`."""
    from livery.toolroom import runtime_of as env_runtime_of

    return env_runtime_of(listed)


def with_runtimes(
    found: tuple[Requirement, ...],
    listing: Catalogue,
    *,
    env_tools: Collection[str] = (),
) -> tuple[Requirement, ...]:
    """*found*, plus each runtime and installer required by tools among them.

    Delegates to `livery.toolroom.with_runtimes`, which auto-locks both
    `runtime_of(listed)` and `installer_of(listed)` (so non-`env` `pypi`
    tools pull in both `python` and `uv`), propagates host `Scope`, and
    skips tools listed in *env_tools* that are supplied by `.venv`.
    """
    from livery.toolroom import with_runtimes as env_with_runtimes

    return tuple(env_with_runtimes(found, listing, env_tools=env_tools))


def declare(root: Path, text: str) -> bool:
    """Add *text* to the project's `[toolroom] requires`; whether the contract changed.

    A requirement already declared at the project site, in the same
    spelling, is left as it is. The contract is edited in place: the
    `[toolroom]` table gains the entry, or is added at the end with it.
    """
    from livery.toolroom import TABLE, LockError, Requirement, RequirementError

    try:
        Requirement.parse(text, site="workshop.toml")
    except (RequirementError, LockError) as error:
        fail(str(error))
    path = root / "workshop.toml"
    declared = tools_table(path).get("requires", [])
    if isinstance(declared, list) and text in declared:
        return False
    source = path.read_text(encoding="utf-8") if path.is_file() else ""
    lines = source.split("\n")
    header = next(
        (n for n, line in enumerate(lines) if line.strip() == f"[{TABLE}]"), None
    )
    if header is None:
        trimmed = source.rstrip("\n")
        path.write_text(
            (trimmed + "\n\n" if trimmed else "")
            + f'[{TABLE}]\nrequires = ["{text}"]\n',
            encoding="utf-8",
        )
        return True
    end = next(
        (n for n in range(header + 1, len(lines)) if lines[n].startswith("[")),
        len(lines),
    )
    for n in range(header + 1, end):
        if lines[n].split("=", 1)[0].strip() == "requires":
            if lines[n].rstrip().endswith("]"):
                body = lines[n].split("=", 1)[1].strip()[1:-1].strip()
                items = f"{body}, " if body else ""
                lines[n] = f'requires = [{items}"{text}"]'
            else:
                close = next(m for m in range(n + 1, end) if lines[m].strip() == "]")
                lines.insert(close, f'    "{text}",')
            path.write_text("\n".join(lines), encoding="utf-8")
            return True
    lines.insert(header + 1, f'requires = ["{text}"]')
    path.write_text("\n".join(lines), encoding="utf-8")
    return True


# --- receipts and materialisation -------------------------------------------------

BIN = f"{DEFAULT_ENV_DIR}/bin"
"""The checkout's bin directory: the entry points of every tool in `link` mode."""


def tool_env(root: Path) -> Env:
    """The checkout's environment under *root*: ``<root>/.toolroom``."""
    from livery.toolroom import Env

    return Env.for_project(root)


def bin_dir(root: Path) -> Path:
    """The checkout's bin directory (``.toolroom/bin``)."""
    return tool_env(root).bin_dir


def tool_receipts(root: Path) -> dict[str, ToolReceipt]:
    """What the checkout at *root* installed of each tool, by the tool's name.

    The receipts the last sync recorded in ``.toolroom/state.cbor``, each a
    [livery.workshop.ToolReceipt][]: a receipt names the version the
    lock pins and where the tool is on this machine. Empty for a
    checkout no sync has supplied.

    Raises:
        EnvError: when ``.toolroom/state.cbor`` is corrupt or invalid.
    """
    return tool_env(root).receipts()


def mode_of(
    root: Path, name: str, kind: str, declared: str = "", *, paths: tuple[str, ...] = ()
) -> str:
    """The mode *name* materialises in: the project's say, the record's, the kind's."""
    from livery.toolroom import EnvError
    from livery.toolroom import mode_of as env_mode_of

    overrides = cast(
        "dict[str, str]", tools_table(root / "workshop.toml").get("modes", {})
    )
    try:
        return env_mode_of(
            overrides,
            name,
            kind,
            declared,
            paths=paths,
            where="workshop.toml: [toolroom] modes",
        )
    except EnvError as error:
        fail(str(error))


def sources(root: Path) -> tuple[Any, ...]:
    """The tiers consulted before an origin, `[toolroom] sources`: folders or URLs."""
    from livery.toolroom import sources_from_table

    return sources_from_table(tools_table(root / "workshop.toml"), root)


def site_floors(root: Path) -> dict[str, tuple[str, str]]:
    """The highest floor the sites declare per tool, with the site that asked."""
    from livery.toolroom import version_key

    highest: dict[str, tuple[str, str]] = {}
    for requirement in requirements(root):
        if not requirement.floor:
            continue
        held = highest.get(requirement.name)
        if held is None or version_key(requirement.floor) > version_key(held[0]):
            highest[requirement.name] = (requirement.floor, requirement.site)
    return highest


def materialise(
    root: Path,
    names: tuple[str, ...] = (),
    *,
    offline: bool = False,
    strict: bool = True,
) -> tuple[Materialised, ...]:
    """Supply every locked tool, or *names* alone, into ``.toolroom/`` via `Env`."""
    import livery.toolroom as _env

    lock = current_lock(root)
    if lock is None:
        fail(f"no {_env.LOCK_FILE}: lock the tools first with `{prog()} toolroom.lock`")
    listing = catalogue(root, offline=offline)
    env_sources = sources(root)
    probe_store = _env.Store(_home(), sources=env_sources, offline=offline)
    host = probe_store.host
    supported = supported_hosts(root)
    if host not in supported:
        reason = (
            f"this host ({host}) is not one the workspace supports;"
            f" [toolroom] hosts supports {', '.join(supported)}"
        )
        if strict or os.environ.get("CI"):
            fail(reason)
        print(f"  {reason}")
    here = lock.on_host(host)
    if not names:
        for name, entry in sorted(lock.tools.items()):
            if entry.optional and name not in here:
                print(
                    f"  {name}: optional, and not locked for this host ({host});"
                    " the verbs that need it say so"
                )
    from livery.toolroom import version_key
    from livery.workshop._env_tasks import venv_bin

    table = tools_table(root / "workshop.toml")
    modes = cast("dict[str, str]", table.get("modes", {}))
    strict_sources = bool(table.get("strict-sources", False))
    floors = dict(site_floors(root))
    for name, (floor, site) in env_tool_floors(root, listing).items():
        held = floors.get(name)
        if held is None or version_key(floor) > version_key(held[0]):
            floors[name] = (floor, site)
    try:
        return tool_env(root).create(
            lock,
            listing,
            home=_home(),
            sources=env_sources,
            offline=offline,
            strict=strict,
            strict_sources=strict_sources,
            modes=modes,
            modes_where="workshop.toml: [toolroom] modes",
            floors=floors,
            requirements=requirements(root),
            names=names,
            lock_path=lock_path(root),
            config_path=root / "workshop.toml",
            env_bin=venv_bin(root),
        )
    except _env.EnvError as error:
        fail(str(error))


def post_sync_tools(
    root: Path, *, offline: bool = False, strict: bool = True
) -> list[str]:
    """Run extension-declared ``toolroom.post-sync`` hooks and collect status lines."""
    from livery.workshop._queries import TOOLROOM_POST_SYNC, answer

    lines: list[str] = []
    for hook in answer(root, TOOLROOM_POST_SYNC):
        lines.extend(hook(root, offline=offline, strict=strict))
    return lines


def check_tool_artifacts(root: Path) -> tuple[list[str], list[str]]:
    """Run extension-declared ``toolroom.check`` hooks for `fm env.check`."""
    from livery.workshop._queries import TOOLROOM_CHECK, answer

    ok_lines: list[str] = []
    problems: list[str] = []
    for hook in answer(root, TOOLROOM_CHECK):
        ok, missing = hook(root)
        ok_lines.extend(ok)
        problems.extend(missing)
    return ok_lines, problems


def tool_artifacts_current(root: Path) -> str:
    """Run extension-declared ``toolroom.current`` hooks; first gap or empty."""
    from livery.workshop._queries import TOOLROOM_CURRENT, answer

    for hook in answer(root, TOOLROOM_CURRENT):
        why = hook(root)
        if why:
            return why
    return ""


def emission(root: Path) -> tuple[tuple[str, ...], dict[str, str]]:
    """What the receipts add to an entered shell: PATH entries and variables."""
    return tool_env(root).emission()


def drift(root: Path) -> dict[str, str]:
    """Per tool the sites require, what `fm env.check` says of its receipt.

    An empty string is a tool whose receipt matches the lock; anything
    else names the problem: no receipt, a receipt at another version
    than the lock, or a deployment the lock has moved under it.
    """
    lock = current_lock(root)
    held = tool_receipts(root)
    found: dict[str, str] = {}
    for name in tool_names(root, this_host()):
        if lock is None or name not in lock.tools:
            found[name] = f"not locked; run `{prog()} toolroom.lock`"
            continue
        locked = lock.tools[name]
        receipt = held.get(name)
        if receipt is None:
            found[name] = (
                f"no receipt for {locked.version}; run `{prog()} sync` to materialise"
            )
            continue
        if locked.env and receipt.source != "env":
            found[name] = (
                f"DRIFT: receipt is from {receipt.source}, lock requires env;"
                f" run `{prog()} sync`"
            )
            continue
        if not locked.env and receipt.source == "env":
            found[name] = (
                f"DRIFT: receipt is from env, lock requires store; run `{prog()} sync`"
            )
            continue
        if receipt.version != locked.version:
            found[name] = (
                f"receipt {receipt.version}, lock {locked.version}; run `{prog()} sync`"
            )
            continue
        expected = locked.hosts.get(receipt.host)
        if receipt.source in ("host", "env"):
            found[name] = ""
            continue
        if expected is not None and str(expected) != receipt.digest:
            rec_disp = f"{receipt.digest[:19]}..." if receipt.digest else "none"
            found[name] = (
                f"DRIFT: the deployment of {locked.version} on {receipt.host}"
                f" disagrees with toolroom.lock (receipt {rec_disp},"
                f" lock {str(expected)[:19]}...); run `{prog()} sync`"
            )
            continue
        if locked.graph is not None and str(locked.graph.digest) != receipt.digest:
            rec_disp = f"{receipt.digest[:19]}..." if receipt.digest else "none"
            found[name] = (
                f"DRIFT: the graph of {locked.version} on {receipt.host}"
                f" disagrees with toolroom.lock (receipt {rec_disp},"
                f" lock {str(locked.graph.digest)[:19]}...); run `{prog()} sync`"
            )
            continue
        found[name] = ""
    return found


def _exe_candidates(target: str) -> tuple[str, ...]:
    if sys.platform == "win32":
        return (f"{target}.exe", f"{target}.cmd", f"{target}.bat", target)
    return (target,)


def try_deployed_tool(root: Path, tool: str, binary: str = "") -> Path | None:
    """Resolve *tool* (or *binary* inside it) strictly from *root*'s ``.toolroom``.

    Checks, in order: the stamped path for ``host``/``env`` receipts (when its
    filename matches *binary*/*tool*), ``receipt.paths``, ``.toolroom/bin`` for
    ``link`` mode, and ``receipt.tool_dir`` (``scripts_dir``, ``bin``, root).
    Only a ``system`` receipt may fall back to ``shutil.which``. Never
    falls back to ambient ``PATH`` for store tools.
    """
    import shutil

    from livery.toolroom import EnvError
    from livery.workshop._pythons import scripts_dir

    try:
        receipt = tool_receipts(root).get(tool)
    except (EnvError, ValueError):
        return None
    if receipt is None:
        return None
    entry_names = tuple(Path(ep).name for ep in receipt.entry_points if ep)
    targets: tuple[str, ...]
    if binary:
        targets = (binary,)
    else:
        preferred = (tool, tool.replace("_", "-")) if "_" in tool else (tool,)
        targets = tuple(dict.fromkeys((*preferred, *entry_names)))
    names = tuple(dict.fromkeys(cand for t in targets for cand in _exe_candidates(t)))
    lower_names = {name.lower() for name in names}
    if receipt.source in ("host", "env"):
        stamped = receipt.stamp.path if receipt.stamp is not None else ""
        if stamped:
            candidate = Path(stamped)
            if candidate.name.lower() in lower_names and candidate.is_file():
                return candidate
    search_dirs: list[Path] = [Path(entry) for entry in receipt.paths]
    if receipt.mode == "link":
        search_dirs.append(bin_dir(root))
    if receipt.tool_dir:
        tdir = Path(receipt.tool_dir)
        search_dirs.extend((scripts_dir(tdir), tdir / "bin", tdir))
    for directory in search_dirs:
        for name in names:
            candidate = directory / name
            if candidate.is_file():
                return candidate
    if receipt.kind == "system":
        for target in targets:
            found = shutil.which(target)
            if found is not None:
                return Path(found)
    return None


def deployed_tool(
    root: Path, tool: str, binary: str = "", *, undeployed_name: str = ""
) -> Path:
    """Resolve *tool* strictly from *root*'s ``.toolroom``, or fail via `undeployed`."""
    found = try_deployed_tool(root, tool, binary)
    if found is not None:
        return found
    undeployed(undeployed_name or tool)


def undeployed(name: str) -> NoReturn:
    """Refuse the task: *name* is a tool of the store and is not on ``PATH``.

    Call it where a step spawns a tool of the store and the spawn
    raises ``OSError``, or where ``shutil.which`` finds nothing for a
    tool the step spawns by its path. A toolroom handle spawns its tool
    by name from ``PATH``, and the store's tools are on ``PATH`` only
    after the machine has deployed them and the shell has entered the
    environment. A traceback from the spawn names nothing a person can
    act on. This refusal names the tool and the next action: run
    ``fm sync``, then the ``env.emit`` line it prints, then run the task
    again.

    It never returns.

    Args:
        name: The tool's name, as its handle spawns it.

    Raises:
        Failed: always, naming *name* and the sync that deploys it.
    """
    fail(
        f"{name} is not on PATH: it is a tool of the store, so enter the"
        f" environment (`{prog()} sync`, then the printed"
        " env.emit line) and re-run"
    )
