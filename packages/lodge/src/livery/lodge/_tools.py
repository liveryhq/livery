"""Standalone tool supply for ``livery-lodge`` via ``livery.toolroom.env``.

Works both inside a livery workspace (honouring ``[toolroom]`` in the nearest
``workshop.toml``, including local records directories) and outside any
workspace (falling back to the published default toolroom index).
"""

from __future__ import annotations

import platform
from collections.abc import Callable
from pathlib import Path

from livery.footman import data_dir, fail
from livery.toolroom.env import (
    Catalogue,
    CatalogueError,
    Home,
    Store,
    StoreError,
    host_key,
    read_table,
    sources_from_table,
)


def this_host() -> str:
    """Return this machine's toolroom host key (for example ``macos-arm``)."""
    return host_key(platform.system(), platform.machine())


def _nearest_workspace_root(start: Path | None = None) -> Path | None:
    """Walk upward from *start* (default cwd) for the nearest ``workshop.toml``."""
    current = (start or Path.cwd()).resolve()
    for candidate in (current, *current.parents):
        if (candidate / "workshop.toml").is_file():
            return candidate
    return None


def binary(
    name: str,
    version: str,
    *,
    host: str = "",
    offline: bool = False,
) -> Path:
    """Supply *name* at *version* for *host* (default current machine) from toolroom."""
    home = Home(data_dir() / "toolroom")
    ws_root = _nearest_workspace_root()
    table: dict[str, object] = {}
    root = Path.cwd().resolve()
    if ws_root is not None:
        root = ws_root
        try:
            table = dict(read_table(ws_root))
        except Exception:
            table = {}
    try:
        listing = Catalogue.from_table(root, table, home=home, offline=offline)
        store_sources = sources_from_table(table, root) if table else ()
        store = Store(home, sources=store_sources, offline=offline)
        target_host = host or store.host
        deployment = listing.deployment(name, version, target_host)
        ensured = store.supply(name, "download", version, deployment)
    except (CatalogueError, StoreError, KeyError, ValueError) as error:
        fail(f"lodge could not supply tool {name}@{version}: {error}")
    if not deployment.entry_points:
        fail(f"tool {name}@{version} declares no entry point executable")
    return ensured.tool_dir / deployment.entry_points[0]


#: Testable seam replacing tool supply in unit tests.
BINARY: Callable[..., Path] = binary
