"""The store's home: one directory per machine, shared by every checkout.

Under the home: `store/`, the strongroom store with the `tools` and
`urls` namespaces; `tools/<name>@<version>/`, the views of the tools'
trees a shell runs from; `uv/` and `npm/`, the delegated kinds'
directories; `locks/`, one file per tool version, which a supply holds
so that one process at a time supplies that version. Nothing here
reads an environment variable: the caller passes the home, toolroom's
machinery its data directory, hse its own.

Reach for [livery.toolroom.Home][] and its `open_store`.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import stat
import sys
import time
import uuid
from collections.abc import Iterable, Mapping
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
    cbor,
    digest_of,
    silent,
)
from livery.toolroom._exclusive import exclusive

if TYPE_CHECKING:
    from livery.toolroom._env import ToolReceipt
    from livery.toolroom._lock import Graph

LAYOUT_VERSION: int = 1
"""Version of the on-disk directory layout under [livery.toolroom.Home][].

Bump whenever a change to `Home`'s directory naming, ref metadata, or
delegated-tool placement makes an earlier cache tree miss or rebuild on
restore. CI workflow renderers embed ``v{LAYOUT_VERSION}`` in the tool
store cache key so a layout change starts a fresh cache instead of
staying pinned to a stale primary hit.
"""

ROOT_LEASE_SCHEMA: int = 1
"""Schema version of ``<home>/roots/<sha256>.cbor`` environment lease files."""

_SHA256_BYTES = 32
_SECONDS_PER_DAY = 86400

CACHE_DIRS: tuple[str, ...] = ("store", "uv", "npm", "dotnet", "graphs", "indexes")
"""Subdirectories under [livery.toolroom.Home][] archived by CI caches.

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


def default_home(override: str = "") -> Home:
    r"""Resolve the machine-wide toolroom home directory.

    Precedence: explicit *override* (``--home``), ``TOOLROOM_HOME``
    environment variable, then the platform user data directory
    (``%LOCALAPPDATA%\\toolroom`` on Windows,
    ``$XDG_DATA_HOME/toolroom`` or ``~/.local/share/toolroom`` on POSIX).
    """
    if override:
        return Home(Path(override).expanduser().resolve())
    env_home = os.environ.get("TOOLROOM_HOME", "").strip()
    if env_home:
        return Home(Path(env_home).expanduser().resolve())
    if sys.platform == "win32":  # pragma: no cover - platform-specific
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Home((Path(base) / "toolroom").resolve())
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Home((Path(base) / "toolroom").resolve())


def short_digest(value: Digest | str) -> str:
    """First 12 lowercase hex characters of *value*, used in view and ref names."""
    raw = value.encoded if isinstance(value, Digest) else value
    if ":" in raw:
        _, _, raw = raw.partition(":")
    return raw[:12]


@dataclass(frozen=True)
class GcReport:
    """Summary counters returned by [livery.toolroom.Home.gc][]."""

    pruned_leases: int
    kept_leases: int
    removed_views: int
    removed_delegated: int
    swept_objects: int
    bytes_reclaimed: int
    compacted_packs: int


def _tree_bytes(path: Path) -> int:
    """Sum file sizes under *path* without following symlinks."""
    if path.is_symlink() or path.is_file():
        try:
            return path.lstat().st_size
        except OSError:
            return 0
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        root_path = Path(root)
        for filename in files:
            try:
                total += (root_path / filename).lstat().st_size
            except OSError:
                continue
    return total


def _remove_path(path: Path) -> None:
    """Remove *path* (file, symlink, or directory tree), clearing read-only bits."""
    if path.is_symlink() or path.is_file():
        with contextlib.suppress(OSError):
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        path.unlink(missing_ok=True)
        return
    if not path.exists():
        return
    for root, dirs, files in os.walk(path, followlinks=False):
        root_path = Path(root)
        with contextlib.suppress(OSError):
            os.chmod(root_path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        for dirname in dirs:
            candidate = root_path / dirname
            if not candidate.is_symlink():
                with contextlib.suppress(OSError):
                    os.chmod(candidate, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        for filename in files:
            candidate = root_path / filename
            if not candidate.is_symlink():
                with contextlib.suppress(OSError):
                    os.chmod(candidate, stat.S_IWRITE | stat.S_IREAD)
    shutil.rmtree(path)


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

    @property
    def roots(self) -> Path:
        """Environment root lease files under this machine's home, `roots/*.cbor`."""
        return self.root / "roots"

    def root_lease_path(self, env_dir: Path) -> Path:
        """Lease file path for *env_dir* under `self.roots`."""
        digest = hashlib.sha256(str(env_dir.resolve()).encode("utf-8")).hexdigest()
        return self.roots / f"{digest}.cbor"

    def write_root_lease(
        self,
        env_dir: Path,
        host: str,
        receipts: Mapping[str, ToolReceipt],
    ) -> Path:
        """Atomically record *env_dir*'s active tool receipts as a GC root lease."""
        tools_map: dict[str, cbor.Value] = {}
        for name, rec in sorted(receipts.items()):
            entry: dict[str, cbor.Value] = {
                "kind": rec.kind,
                "version": rec.version,
            }
            if rec.digest:
                entry["digest"] = bytes.fromhex(rec.digest.split(":", 1)[1])
            if rec.tree:
                entry["tree"] = bytes.fromhex(rec.tree.split(":", 1)[1])
            if rec.tool_dir and rec.source == "store":
                entry["view"] = Path(rec.tool_dir).name
            tools_map[name] = entry
        doc: dict[str, cbor.Value] = {
            "env_dir": str(env_dir.resolve()),
            "host": host,
            "schema": ROOT_LEASE_SCHEMA,
            "tools": tools_map,
            "updated_at": int(time.time()),
        }
        target = self.root_lease_path(env_dir)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            with tmp.open("wb") as handle:
                handle.write(cbor.encode(doc))
                handle.flush()
            os.replace(tmp, target)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return target

    def remove_root_lease(self, env_dir: Path) -> bool:
        """Remove *env_dir*'s GC root lease if present; return True if removed."""
        target = self.root_lease_path(env_dir)
        if target.is_file() or target.is_symlink():
            target.unlink()
            return True
        return False

    def gc(
        self,
        *,
        dry_run: bool = False,
        max_age_days: int | None = None,
    ) -> GcReport:
        """Prune stale root leases, unreferenced views/delegated dirs, and store junk.

        Retains every live lease's content tree digest as an ``extra_roots``
        entry when calling strongroom's sweeper so deleted views can still be
        re-materialised offline from the store. Compacts packs after a live
        sweep.
        """
        if max_age_days is not None and max_age_days < 0:
            raise ValueError("max_age_days must be >= 0")
        from livery.strongroom import FormatError, ViewRecord, compact
        from livery.strongroom import sweep as strongroom_sweep

        pruned_leases = 0
        kept_leases = 0
        removed_views = 0
        removed_delegated = 0
        swept_objects = 0
        bytes_reclaimed = 0
        compacted_packs = 0
        extra_roots: set[bytes] = set()
        live_views: set[str] = set()
        live_delegated: set[str] = set()
        live_graphs: set[str] = set()
        removed_view_paths: set[str] = set()

        with exclusive(self.locks / "gc.lock"):
            now = int(time.time())
            if self.roots.is_dir():
                for lease_path in sorted(self.roots.glob("*.cbor")):
                    try:
                        doc = cbor.decode(lease_path.read_bytes())
                    except (OSError, cbor.CodecError):
                        doc = None
                    stale = not isinstance(doc, dict)
                    if not stale:
                        assert isinstance(doc, dict)
                        schema = doc.get("schema")
                        env_dir_raw = doc.get("env_dir")
                        updated_at = doc.get("updated_at")
                        tools_raw = doc.get("tools")
                        if (
                            isinstance(schema, bool)
                            or schema != ROOT_LEASE_SCHEMA
                            or not isinstance(env_dir_raw, str)
                            or not env_dir_raw
                            or isinstance(updated_at, bool)
                            or not isinstance(updated_at, int)
                            or not isinstance(tools_raw, dict)
                            or not (Path(env_dir_raw) / "state.cbor").is_file()
                            or (
                                max_age_days is not None
                                and now - updated_at > max_age_days * _SECONDS_PER_DAY
                            )
                        ):
                            stale = True
                    if stale:
                        if not dry_run:
                            lease_path.unlink(missing_ok=True)
                        pruned_leases += 1
                        continue
                    assert isinstance(doc, dict)
                    tools_map = doc["tools"]
                    assert isinstance(tools_map, dict)
                    kept_leases += 1
                    for name, entry in tools_map.items():
                        if not isinstance(name, str) or not isinstance(entry, dict):
                            continue
                        tree_raw = entry.get("tree")
                        if (
                            isinstance(tree_raw, bytes)
                            and len(tree_raw) == _SHA256_BYTES
                        ):
                            extra_roots.add(tree_raw)
                        view_name = entry.get("view")
                        if isinstance(view_name, str) and view_name:
                            live_views.add(view_name)
                            live_delegated.add(view_name)
                        version = entry.get("version")
                        if isinstance(version, str) and version:
                            live_views.add(f"{name}@{version}")
                            live_delegated.add(f"{name}@{version}")
                            digest_raw = entry.get("digest")
                            if (
                                isinstance(digest_raw, bytes)
                                and len(digest_raw) == _SHA256_BYTES
                            ):
                                qualified = f"{name}@{version}-{digest_raw.hex()[:12]}"
                                live_views.add(qualified)
                                live_delegated.add(qualified)
                                live_graphs.add(digest_raw.hex())

            if self.tools.is_dir():
                for entry in sorted(self.tools.iterdir()):
                    if entry.name.startswith((".build-", ".viewing-")):
                        try:
                            age = now - entry.lstat().st_mtime
                        except OSError:
                            continue
                        if age <= 3600:
                            continue
                        bytes_reclaimed += _tree_bytes(entry)
                        if entry.is_dir():
                            removed_views += 1
                        if not dry_run:
                            _remove_path(entry)
                        continue
                    if not entry.is_dir():
                        continue
                    if entry.name in live_views:
                        continue
                    bytes_reclaimed += _tree_bytes(entry)
                    removed_views += 1
                    removed_view_paths.add(str(entry))
                    with contextlib.suppress(OSError):
                        removed_view_paths.add(str(entry.resolve()))
                    if not dry_run:
                        _remove_path(entry)

            if removed_view_paths and not dry_run:
                views_dir = self.store / "index" / "views"
                if views_dir.is_dir():
                    for rec_path in sorted(views_dir.glob("*.cbor")):
                        try:
                            rec = ViewRecord.decode(rec_path.read_bytes())
                        except (OSError, FormatError, ValueError):
                            continue
                        if rec.at in removed_view_paths:
                            rec_path.unlink(missing_ok=True)

            if self.graphs.is_dir():
                for entry in sorted(self.graphs.iterdir()):
                    if not (entry.is_file() or entry.is_symlink()):
                        continue
                    if entry.name.startswith("."):
                        try:
                            age = now - entry.lstat().st_mtime
                        except OSError:
                            continue
                        if age <= 3600:
                            continue
                        bytes_reclaimed += _tree_bytes(entry)
                        if not dry_run:
                            entry.unlink(missing_ok=True)
                        continue
                    if any(hex_digest in entry.name for hex_digest in live_graphs):
                        continue
                    bytes_reclaimed += _tree_bytes(entry)
                    if not dry_run:
                        entry.unlink(missing_ok=True)

            for delegated_root in (
                self.uv / "tools",
                self.npm / "tools",
                self.dotnet / "tools",
            ):
                if not delegated_root.is_dir():
                    continue
                for entry in sorted(delegated_root.iterdir()):
                    if not entry.is_dir():
                        continue
                    if entry.name in live_delegated:
                        continue
                    bytes_reclaimed += _tree_bytes(entry)
                    removed_delegated += 1
                    if not dry_run:
                        _remove_path(entry)

            if (self.store / "strongroom.cbor").is_file():
                store = self.open_store()
                try:
                    sweep_res = strongroom_sweep(
                        store.engine,
                        store.ref_engine,
                        extra_roots=extra_roots,
                        dry_run=dry_run,
                    )
                    swept_objects += sweep_res.deleted_loose + sweep_res.deleted_packs
                    bytes_reclaimed += sweep_res.bytes_reclaimed
                    if not dry_run:
                        compact_res = compact(store.engine)
                        compacted_packs = max(
                            0, compact_res.packs_before - compact_res.packs_after
                        )
                finally:
                    store.close()

        return GcReport(
            pruned_leases=pruned_leases,
            kept_leases=kept_leases,
            removed_views=removed_views,
            removed_delegated=removed_delegated,
            swept_objects=swept_objects,
            bytes_reclaimed=bytes_reclaimed,
            compacted_packs=compacted_packs,
        )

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
        `bun-lock` graphs are named `bun-<sha256>.lock`.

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
        elif graph.format == "bun-lock":
            filename = f"bun-{graph.digest.encoded}.lock"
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
