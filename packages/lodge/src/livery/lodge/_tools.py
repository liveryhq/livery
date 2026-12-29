"""Per-lodge ``toolroom.toml`` + ``toolroom.lock`` + ``.toolroom`` via ``toolroom-env``.

Each lodge writes its own standalone ``toolroom.toml`` under
``<footman.data_dir()>/lodge/envs/<name>/toolroom.toml`` declaring only
minimum compatible floors for the tools that lodge needs, resolves
``toolroom.lock`` through ``livery.toolroom.resolve_lock``, and
provisions binaries through ``Env`` backed by the shared machine-wide
``<footman.data_dir()>/toolroom`` store.

When invoked inside a workspace that configures ``[toolroom]`` (such as
local ``records`` or ``sources``), those catalogue/source settings are
inherited with resolved absolute paths so the lodge's ``toolroom.toml``
works identically from any directory.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, cast

from livery.footman import data_dir, fail

if TYPE_CHECKING:
    from livery.lodge._paths import Lodge
    from livery.toolroom import ToolReceipt

#: Minimum compatible toolroom floors required by ``livery-lodge``.
#: ``resolve_lock`` picks the newest signed version satisfying each floor.
TOOL_FLOORS: dict[str, str] = {
    "gitea": "28.0.0",
    "gitea_runner": "4.0.0",
    "gitlab_runner": "19.1.1",
}

_URL_PREFIXES = ("http://", "https://", "file://")


def this_host() -> str:
    """Return this machine's toolroom host key (for example ``macos-arm64``)."""
    from livery.toolroom import host_key

    return host_key()


def _nearest_toolroom_root(start: Path | None = None) -> Path | None:
    """Walk upward from *start* for ``workshop.toml`` or ``toolroom.toml``."""
    current = (start or Path.cwd()).resolve()
    for candidate in (current, *current.parents):
        if (candidate / "workshop.toml").is_file() or (
            candidate / "toolroom.toml"
        ).is_file():
            return candidate
    return None


def _resolve_local_path(value: str, base: Path) -> str:
    """Resolve a relative directory path against *base*, leaving URLs verbatim."""
    if not value or value.startswith(_URL_PREFIXES):
        return value
    path = Path(value)
    if path.is_absolute():
        return str(path)
    return str((base / path).resolve())


def _inherited_toolroom_settings(start: Path | None = None) -> dict[str, object]:
    """Read catalogue/source settings from the nearest ``[toolroom]`` table."""
    from livery.toolroom import TableError, read_table

    ws_root = _nearest_toolroom_root(start)
    if ws_root is None:
        return {}
    try:
        table = read_table(ws_root)
    except TableError:
        return {}
    inherited: dict[str, object] = {}
    for key in ("index", "records"):
        raw = table.get(key)
        if isinstance(raw, str) and raw.strip():
            inherited[key] = _resolve_local_path(raw.strip(), ws_root)
    index_key = table.get("index-key")
    if isinstance(index_key, str) and index_key.strip():
        inherited["index-key"] = index_key.strip()
    overrides = table.get("overrides")
    if isinstance(overrides, list) and overrides:
        inherited["overrides"] = [str(item) for item in overrides]
    sources = table.get("sources")
    if isinstance(sources, list) and sources:
        inherited["sources"] = [
            _resolve_local_path(str(item).strip(), ws_root)
            for item in sources
            if str(item).strip()
        ]
    return inherited


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_strs(values: Sequence[str]) -> str:
    return "[" + ", ".join(_toml_str(item) for item in values) + "]"


def render_toolroom_toml(
    tools: Sequence[str],
    *,
    hosts: Sequence[str],
    inherited: Mapping[str, object] | None = None,
) -> str:
    """Render standalone ``toolroom.toml`` declaring *tools* on *hosts*."""
    requires: list[str] = []
    for name in dict.fromkeys(tools):
        floor = TOOL_FLOORS.get(name, "")
        requires.append(f"{name}>={floor}" if floor else name)
    ordered_hosts = list(dict.fromkeys(hosts))
    lines = ["[toolroom]"]
    if ordered_hosts:
        lines.append(f"hosts = {_toml_strs(ordered_hosts)}")
    lines.append(f"requires = {_toml_strs(requires)}")
    extra = inherited or {}
    for key in ("index", "index-key", "records"):
        raw = extra.get(key)
        if isinstance(raw, str) and raw:
            lines.append(f"{key} = {_toml_str(raw)}")
    for key in ("overrides", "sources"):
        raw = extra.get(key)
        if isinstance(raw, list) and raw:
            lines.append(f"{key} = {_toml_strs([str(item) for item in raw])}")
    return "\n".join(lines) + "\n"


def _write_if_changed(path: Path, text: str) -> None:
    if path.is_file() and path.read_text("utf-8") == text:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def sync_lodge_tools(
    target: Lodge,
    *,
    tools: Sequence[str],
    hosts: Sequence[str],
    materialize: Sequence[str] | None = None,
    offline: bool = False,
) -> dict[str, str]:
    """Write ``toolroom.toml``, resolve ``toolroom.lock``, and provision ``.toolroom``.

    Returns a mapping ``{tool_name: locked_version}`` for every tool locked in
    ``target.toolroom_lock``. Re-runs keep existing locked versions pinned via
    ``resolve_lock(..., keep=existing)``.
    """
    unique_tools = tuple(dict.fromkeys(tools))
    if not unique_tools:
        return {}
    from livery.toolroom import (
        Catalogue,
        CatalogueError,
        Env,
        EnvError,
        Home,
        Lock,
        LockError,
        Requirement,
        Store,
        StoreError,
        TableError,
        read_table,
        resolve_lock,
        sources_from_table,
    )

    unique_hosts = tuple(dict.fromkeys(hosts or (this_host(),)))
    home = Home(data_dir() / "toolroom")

    # Preserve existing catalogue settings on re-runs (e.g. from another cwd),
    # otherwise inherit from the nearest workspace if present.
    inherited: dict[str, object] = {}
    if target.toolroom_toml.is_file():
        try:
            existing_table = read_table(target.directory, path=target.toolroom_toml)
        except TableError:
            existing_table = {}
        for key in ("index", "index-key", "records", "overrides", "sources"):
            if key in existing_table:
                inherited[key] = existing_table[key]
    if not inherited:
        inherited = _inherited_toolroom_settings()

    toml_text = render_toolroom_toml(
        unique_tools, hosts=unique_hosts, inherited=inherited
    )
    _write_if_changed(target.toolroom_toml, toml_text)

    try:
        table = read_table(target.directory, path=target.toolroom_toml)
        listing = Catalogue.from_table(
            target.directory, table, home=home, offline=offline
        )
        raw_requires = cast("list[str]", table.get("requires", []))
        requirements = [Requirement.parse(spec) for spec in raw_requires]
        keep: Lock | None = None
        if target.toolroom_lock.is_file():
            keep = Lock.load(target.toolroom_lock)
        lock = resolve_lock(listing, requirements, hosts=unique_hosts, keep=keep)
        lock_text = lock.to_toml()
        _write_if_changed(target.toolroom_lock, lock_text)

        wanted = (
            unique_tools if materialize is None else tuple(dict.fromkeys(materialize))
        )
        if wanted:
            store_sources = sources_from_table(table, target.directory)
            probe = Store(home, sources=store_sources, offline=offline)
            native_names = tuple(
                name
                for name in wanted
                if name in lock.tools
                and probe.host in lock.hosts
                and lock.tools[name].applies(probe.host)
            )
            if native_names:
                Env.for_project(target.directory).create(
                    lock,
                    listing,
                    home=home,
                    sources=store_sources,
                    offline=offline,
                    names=native_names,
                    lock_path=target.toolroom_lock,
                    config_path=target.toolroom_toml,
                )
    except (
        CatalogueError,
        LockError,
        StoreError,
        TableError,
        EnvError,
        ValueError,
    ) as error:
        fail(f"lodge {target.name}: toolroom sync failed: {error}")

    return {name: entry.version for name, entry in lock.tools.items()}


def _exe_candidates(name: str) -> tuple[str, ...]:
    """Return candidate executable filenames for *name* on this host."""
    import sys

    if sys.platform == "win32" and not name.lower().endswith((".exe", ".cmd", ".bat")):
        return (f"{name}.exe", f"{name}.cmd", f"{name}.bat", name)
    return (name,)


def _resolve_receipt_binary(receipt: ToolReceipt, name: str) -> Path | None:
    """Resolve *name*'s executable from *receipt* without consulting ``env.bin_dir``."""
    preferred = (name, name.replace("_", "-")) if "_" in name else (name,)
    ordered = tuple(dict.fromkeys((*preferred, *receipt.entry_points)))
    candidates = tuple(
        dict.fromkeys(cand for item in ordered for cand in _exe_candidates(item))
    )
    if receipt.source in ("host", "env") and receipt.stamp is not None:
        stamped = Path(receipt.stamp.path)
        if stamped.is_file() and stamped.name.lower() in {
            cand.lower() for cand in candidates
        }:
            return stamped
    search_dirs: list[Path] = [Path(entry) for entry in receipt.paths]
    if receipt.tool_dir:
        tool_dir = Path(receipt.tool_dir)
        search_dirs.extend((tool_dir, tool_dir / "bin"))
    for directory in search_dirs:
        for cand in candidates:
            candidate = directory / cand
            if candidate.is_file():
                return candidate
    return None


def binary(
    target: Lodge,
    name: str,
    *,
    host: str = "",
    offline: bool = False,
) -> Path:
    """Return the provisioned executable for *name* from ``toolroom.lock``."""
    from livery.toolroom import (
        Catalogue,
        CatalogueError,
        Env,
        EnvError,
        Home,
        Lock,
        LockError,
        Store,
        StoreError,
        TableError,
        read_table,
        sources_from_table,
    )

    home = Home(data_dir() / "toolroom")
    if not target.toolroom_lock.is_file():
        fail(
            f"lodge {target.name}: missing {target.toolroom_lock};"
            f" run `fm lodge.up --name={target.name}`"
        )
    try:
        lock = Lock.load(target.toolroom_lock)
    except LockError as error:
        fail(f"lodge {target.name}: invalid {target.toolroom_lock}: {error}")
    locked = lock.tools.get(name)
    if locked is None:
        fail(f"lodge {target.name}: {name!r} is not locked in {target.toolroom_lock}")

    native_host = this_host()
    target_host = host or native_host
    env = Env.for_project(target.directory)

    if target_host == native_host:
        receipt = env.receipts().get(name)
        if (
            receipt is not None
            and receipt.version == locked.version
            and receipt.host == native_host
            and receipt.entry_points
        ):
            candidate = _resolve_receipt_binary(receipt, name)
            if candidate is not None:
                return candidate

    try:
        table = (
            read_table(target.directory, path=target.toolroom_toml)
            if target.toolroom_toml.is_file()
            else {}
        )
        listing = Catalogue.from_table(
            target.directory, table, home=home, offline=offline
        )
        store_sources = sources_from_table(table, target.directory) if table else ()
        if target_host == native_host:
            materialised = env.create(
                lock,
                listing,
                home=home,
                sources=store_sources,
                offline=offline,
                names=(name,),
                lock_path=target.toolroom_lock,
                config_path=target.toolroom_toml
                if target.toolroom_toml.is_file()
                else None,
            )
            prov_receipt = materialised[0].receipt
            if prov_receipt is None or not prov_receipt.entry_points:
                fail(f"tool {name}@{locked.version} declares no entry point executable")
            resolved = _resolve_receipt_binary(prov_receipt, name)
            if resolved is not None:
                return resolved
            return Path(prov_receipt.tool_dir) / prov_receipt.entry_points[0]

        store = Store(home, sources=store_sources, offline=offline)
        deployment = listing.deployment(name, locked.version, target_host)
        ensured = store.supply(name, "download", locked.version, deployment)
    except (
        CatalogueError,
        KeyError,
        StoreError,
        TableError,
        EnvError,
        ValueError,
    ) as error:
        fail(
            f"lodge {target.name}: could not supply {name}@{locked.version}"
            f" for {target_host}: {error}"
        )
    if not deployment.entry_points:
        fail(f"tool {name}@{locked.version} declares no entry point executable")
    return ensured.tool_dir / deployment.entry_points[0]


#: Testable seam replacing per-lodge toolroom sync in unit tests.
SYNC_TOOLS: Callable[..., dict[str, str]] = sync_lodge_tools

#: Testable seam replacing locked binary lookup in unit tests.
BINARY: Callable[..., Path] = binary
