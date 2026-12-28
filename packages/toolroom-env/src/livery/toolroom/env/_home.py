"""The store's home: one directory per machine, shared by every checkout.

Under the home: `store/`, the strongroom store with the `tools` and
`urls` namespaces; `tools/<name>@<version>/`, the views of the tools'
trees a shell runs from; `uv/` and `npm/`, the delegated kinds'
directories; `locks/`, one file per tool version, which a supply holds
so that one process at a time supplies that version. Nothing here
reads an environment variable: the caller passes the home, toolroom's
machinery its data directory, hse its own.

Reach for [livery.toolroom.env.Home][] and its `open_store`.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from livery.strongroom import (
    Digest,
    LockTimeout,
    ManifestError,
    Namespace,
    Progress,
    Source,
    Store,
    StoreError,
    digest_of,
    silent,
)

if TYPE_CHECKING:
    from livery.toolroom.env._lock import Graph

LAYOUT_VERSION: int = 3
"""Version of the on-disk directory layout under [livery.toolroom.env.Home][].

Bump whenever a change to `Home`'s directory naming, ref metadata, or
delegated-tool placement makes an earlier cache tree miss or rebuild on
restore (version 2 introduced deployment-digest qualified view and
delegated-tool directories). CI workflow renderers embed
``v{LAYOUT_VERSION}`` in the tool store cache key so a layout change
starts a fresh cache instead of staying pinned to a stale primary hit.
"""

CACHE_DIRS: tuple[str, ...] = ("store", "uv", "npm", "dotnet", "graphs", "indexes")
"""Subdirectories under [livery.toolroom.env.Home][] archived by CI caches.

Excludes ``tools/`` (materialised views re-created offline from
``store/objects/`` on restore without duplicating store blobs in the cache
archive), ``locks/``, and ``envs/``.
"""

_DROP_DIRS: tuple[str, ...] = ("store", "tools", "indexes", "locks")
_DROP_ALL_DIRS: tuple[str, ...] = (*_DROP_DIRS, "graphs", "uv", "npm", "dotnet")

TOOLS = "tools"
"""The namespace of installed tools: `tools/<name>@<version>` names the
extracted archive's tree; write-once, so a version never changes under
a checkout that pinned it. `tools/index/<name>` names the tree the
catalogue last read for the tool, so a sweep keeps the records, the
versions and the surfaces a read fetched."""

URLS = "urls"
"""The namespace of URL-keyed downloads, the convention strongroom
publishes; volatile."""

NAMESPACES = (
    Namespace(TOOLS, "volatile", merge="lww", history="none"),
    Namespace(URLS, "volatile", merge="lww", history="none"),
)
"""The store's namespaces. `tools/<name>@<version>` names the tree a
version runs from and moves by compare-and-swap when the record's
layout for the version changes; the deployment that produced the tree
is recorded beside the ref. The artifact never changes under a
version, since landing verifies its bytes."""
"""The namespaces the home's store is created and opened with."""


def short_digest(value: Digest | str) -> str:
    """First 12 lowercase hex characters of *value*, used in view and ref names."""
    raw = value.encoded if isinstance(value, Digest) else value
    if ":" in raw:
        _, _, raw = raw.partition(":")
    return raw[:12]


@dataclass(frozen=True)
class Home:
    """The store's directories under one root.

    Attributes:
        root: The home: `Home.under(data_dir)` for the machinery, under
            the runner's data directory; whatever the consumer passes
            otherwise.
    """

    root: Path

    @classmethod
    def under(cls, data_dir: Path) -> Home:
        """The store's home under a runner's data directory, `toolroom` in it."""
        return cls(data_dir / "toolroom")

    @property
    def store(self) -> Path:
        """The strongroom store."""
        return self.root / "store"

    @property
    def tools(self) -> Path:
        """Where each tool version's view lives, `tools/<name>@<version>`."""
        return self.root / "tools"

    @property
    def uv(self) -> Path:
        """The uv tool installs, one directory per `<name>@<version>`, and pythons."""
        return self.root / "uv"

    @property
    def npm(self) -> Path:
        """The npm installs, one directory per `<name>@<version>`, by either runtime."""
        return self.root / "npm"

    @property
    def dotnet(self) -> Path:
        """The dotnet tool installs, one directory per `<name>@<version>`."""
        return self.root / "dotnet"

    def tool_dir(self, name: str, version: str, deployment: Digest | str = "") -> Path:
        """The view of *name* at *version*, qualified by *deployment* when given."""
        if deployment:
            return self.tools / f"{name}@{version}-{short_digest(deployment)}"
        return self.tools / f"{name}@{version}"

    @property
    def locks(self) -> Path:
        """The supply locks, one file per `<name>@<version>.lock`."""
        return self.root / "locks"

    @property
    def graphs(self) -> Path:
        """Content-addressed materialised delegated dependency graphs."""
        return self.root / "graphs"

    @property
    def indexes(self) -> Path:
        """Cached verified index pointers, keys, and rollback high-water state."""
        return self.root / "indexes"

    @property
    def cache_dirs(self) -> tuple[Path, ...]:
        """Subdirectories archived by CI caches (excluding ``tools/``)."""
        return tuple(self.root / name for name in CACHE_DIRS)

    def index_dir(self, source: str) -> Path:
        """Per-index cache directory under ``self.indexes`` for *source*."""
        normalized = (
            source.rstrip("/")
            if "://" in source
            else Path(source).expanduser().resolve().as_posix()
        )
        tag = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]
        return self.indexes / tag

    @property
    def envs(self) -> Path:
        """Named environments under this machine's home, `envs/<name>`."""
        return self.root / "envs"

    def env_dir(self, name: str) -> Path:
        """The directory of the named environment *name*."""
        return self.envs / name

    def sweep(self) -> tuple[int, str]:
        """Sweep unreached objects from the home's strongroom store.

        Returns:
            ``(removed_count, error_message)``; *error_message* is empty on
            success.
        """
        try:
            report = self.open_store().sweep()
        except (LockTimeout, StoreError, OSError) as error:
            return 0, str(error)
        return len(report.removed), ""

    def materialize_graph(self, graph: Graph) -> Path:
        """Write *graph*'s verified bytes under `self.graphs` and return its path.

        PEP 751 `pylock` graphs are named `pylock.<sha256>.toml` because
        `uv pip install --requirements` requires a PEP 751 filename.
        `npm-lock` graphs are named `npm-<sha256>.json`.

        Raises:
            ValueError: when *graph*'s content does not match its digest.
        """
        raw = graph.content.encode("utf-8")
        actual = digest_of(raw)
        if actual != graph.digest:
            raise ValueError(
                f"graph digest mismatch: expected {graph.digest}, got {actual}"
            )
        if graph.format == "pylock":
            filename = f"pylock.{graph.digest.encoded}.toml"
        elif graph.format == "npm-lock":
            filename = f"npm-{graph.digest.encoded}.json"
        else:
            filename = f"{graph.format}-{graph.digest.encoded}"
        target = self.graphs / filename
        if target.is_file() and digest_of(target.read_bytes()) == graph.digest:
            return target
        self.graphs.mkdir(parents=True, exist_ok=True)
        tmp = self.graphs / f".{filename}.{uuid.uuid4().hex[:8]}"
        tmp.write_bytes(raw)
        os.replace(tmp, target)
        return target

    def lock(self, name: str, version: str, deployment: Digest | str = "") -> Path:
        """The file a supply of *name* at *version* holds while it works."""
        if deployment:
            return self.locks / f"{name}@{version}-{short_digest(deployment)}.lock"
        return self.locks / f"{name}@{version}.lock"

    def drop(self, *, all: bool = False, dry_run: bool = False) -> tuple[str, ...]:
        """Unseal and remove cached store, tool view, index, and lock directories.

        Pass `all=True` to also remove delegated `graphs`, `uv`, `npm`, and
        `dotnet` caches. Pass `dry_run=True` to report which directories would
        be removed without modifying disk. Named environments under `self.envs` are
        preserved.

        Returns:
            Names of subdirectories under `self.root` that existed (and were
            removed unless `dry_run=True`).
        """
        names = _DROP_ALL_DIRS if all else _DROP_DIRS
        removed: list[str] = []
        for name in names:
            target = self.root / name
            if dry_run:
                if target.exists() or target.is_symlink():
                    removed.append(name)
            elif Store.drop(target, views=False):
                removed.append(name)
        return tuple(removed)

    def open_store(
        self,
        *,
        sources: Iterable[Source] = (),
        offline: bool = False,
        progress: Progress = silent,
    ) -> Store:
        """Open the home's strongroom store, creating it on first use.

        A store that exists is opened with the same namespaces it was
        created with; a directory that holds another layout refuses
        as strongroom refuses it. Two processes creating the store at
        once both open it: a creation that loses the race falls through
        to open. *sources* are the tiers the store consults for an
        object it lacks, *offline* keeps it from every origin, and
        *progress* receives any source skips strongroom reports.
        """
        if (self.store / "strongroom.json").exists() or any(
            (self.store / "refs" / ns.name).is_dir() for ns in NAMESPACES
        ):
            Store.drop(self.store, views=False)
            Store.drop(self.tools, views=False)
        if not (self.store / "strongroom.cbor").is_file():
            self.root.mkdir(parents=True, exist_ok=True)
            try:
                return Store.create(
                    self.store,
                    namespaces=NAMESPACES,
                    sources=sources,
                    offline=offline,
                    progress=progress,
                )
            except ManifestError:
                pass
        return Store.open(
            self.store,
            namespaces=NAMESPACES,
            sources=sources,
            offline=offline,
            progress=progress,
        )
