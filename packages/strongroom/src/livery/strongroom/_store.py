"""High-level strongroom `Store` facade over the CBOR object and ref engines.

Composes `ObjectEngine`, `RefEngine`, `sweep`, `compact`, and `_views`
behind one `Store` API (`strongroom.cbor`, `layout = 1`), and hosts the
single `_PID_ALIVE` probe permitted by `lint.no-kill-zero`.
"""

from __future__ import annotations

import builtins
import contextlib
import ctypes
import io
import os
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, Final, Literal, cast

if TYPE_CHECKING:
    from livery.strongroom._bundle import ImportReport
    from livery.strongroom._diff import TreeDiffEntry
    from livery.strongroom._merge import MergeResult
    from livery.strongroom._views import IgnoreSpec, ViewStatus

from livery.strongroom import cbor
from livery.strongroom._backends._http import HttpTierBackend
from livery.strongroom._backends._local import (
    LocalTierBackend,
    read_bytes_retry,
    replace_atomic,
    unlink_atomic,
)
from livery.strongroom._digest import ALGORITHMS, Algorithm, Digest
from livery.strongroom._errors import (
    ErasedObject,
    FormatError,
    IntegrityError,
    ManifestError,
    MissingObject,
    Unreachable,
)
from livery.strongroom._formats._blake3 import compute_digest_bytes
from livery.strongroom._formats._manifest import (
    LAYOUT_VERSION,
    MANIFEST_NAME,
    AlgorithmName,
    Manifest,
    ProfileName,
)
from livery.strongroom._formats._policy import (
    DURABILITY_MODES,
    HISTORY_MODES,
    MERGE_MODES,
    MUTATION_MODES,
    DurabilityMode,
    HistoryMode,
    MergeMode,
    MutationMode,
    NamespaceConfig,
    StoragePolicy,
)
from livery.strongroom._formats._records import (
    Subject,
    Tombstone,
    ViewConflict,
    ViewEntry,
    ViewMarker,
    ViewRecord,
    WriterLease,
    check_timestamp,
)
from livery.strongroom._formats._tree import (
    KIND_BLOB,
    KIND_CONFLICT,
    KIND_EXECUTABLE,
    KIND_LARGE_DIR,
    KIND_SYMLINK,
    KIND_TREE,
    KIND_VERSION,
    TreeEntry,
)
from livery.strongroom._formats._tree import (
    Tree as RawTree,
)
from livery.strongroom._refs import _UNSET, _UnsetType
from livery.strongroom._sources import (
    FolderSource,
    HttpSource,
    OriginHint,
    Progress,
    Source,
    fetch_url,
)
from livery.strongroom._tier import Grant, PolicyDenied, TierBackend

MutationClass = MutationMode
"""Alias for the mutation policy mode of a namespace."""
MUTATION_CLASSES: Final[tuple[MutationMode, ...]] = MUTATION_MODES
ObjectState = Literal["present", "absent", "erased"]
"""Lifecycle state of an object digest inside a store."""
Clock = Callable[[], str]
"""Zero-argument callable returning an RFC 3339 UTC timestamp string."""
EntryKind = Literal["blob", "tree", "version", "large-dir"]
"""High-level entry kind recorded in a directory tree."""

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5
_STILL_ACTIVE = 259
_VIEWS_INDEX_DIR = "views"
_DEFAULT_POLICY: Final = StoragePolicy()

_KIND_TO_RAW: Final[dict[str, int]] = {
    "blob": KIND_BLOB,
    "executable": KIND_EXECUTABLE,
    "tree": KIND_TREE,
    "version": KIND_VERSION,
    "large-dir": KIND_LARGE_DIR,
}
_RAW_TO_KIND: Final[dict[int, EntryKind]] = {
    KIND_BLOB: "blob",
    KIND_EXECUTABLE: "blob",
    KIND_TREE: "tree",
    KIND_VERSION: "version",
    KIND_LARGE_DIR: "large-dir",
}


def now() -> str:
    """Return the current instant as RFC 3339 UTC to the second."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def silent(message: str) -> None:
    """Default progress sink: discard *message*."""


def _pid_alive_posix(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _kernel32() -> Any:
    return getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)  # noqa: B009


def _last_error() -> int:
    return int(getattr(ctypes, "get_last_error")())  # noqa: B009


def _pid_alive_windows(
    pid: int, *, kernel32: Any = None, last_error: Callable[[], int] = _last_error
) -> bool:
    dll = kernel32 if kernel32 is not None else _kernel32()
    handle = dll.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return last_error() == _ERROR_ACCESS_DENIED
    try:
        code = ctypes.c_ulong()
        if not dll.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == _STILL_ACTIVE
    finally:
        dll.CloseHandle(handle)


def _pid_alive_unknown(pid: int) -> bool:
    del pid
    return True


_PID_ALIVE: Callable[[int], bool] = {
    "posix": _pid_alive_posix,
    "nt": _pid_alive_windows,
}.get(os.name, _pid_alive_unknown)


def _to_digest(algorithm: str, raw: bytes) -> Digest:
    return Digest(algorithm, raw.hex())


def _raw_digest(value: Digest | bytes, expected_algorithm: str) -> bytes:
    if isinstance(value, bytes):
        return value
    if value.algorithm != expected_algorithm:
        raise FormatError(
            f"digest {value} uses algorithm {value.algorithm!r},"
            f" expected {expected_algorithm!r}",
            code="unknown_algorithm",
        )
    return bytes.fromhex(value.encoded)


@dataclass(frozen=True)
class Namespace:
    """Declared namespace name and orthogonal policy."""

    name: str
    mutation: MutationMode = "monotone"
    merge: MergeMode = "conflict"
    history: HistoryMode = "full"
    history_window: int | None = None
    durability: DurabilityMode = "full"
    profile: ProfileName = "portable"
    required_annotations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.name or "/" in self.name or "\x00" in self.name:
            raise FormatError(
                f"invalid namespace name {self.name!r}",
                code="invalid_key",
            )
        if self.mutation not in MUTATION_MODES:
            raise FormatError(
                f"invalid namespace mutation {self.mutation!r}",
                code="invalid_policy",
            )
        if self.merge not in MERGE_MODES:
            raise FormatError(
                f"invalid namespace merge {self.merge!r}",
                code="invalid_policy",
            )
        if self.history not in HISTORY_MODES:
            raise FormatError(
                f"invalid namespace history {self.history!r}",
                code="invalid_policy",
            )
        if self.durability not in DURABILITY_MODES:
            raise FormatError(
                f"invalid namespace durability {self.durability!r}",
                code="invalid_policy",
            )

    def to_config(self) -> NamespaceConfig:
        """Convert to a `NamespaceConfig`."""
        return NamespaceConfig(
            mutation=self.mutation,
            merge=self.merge,
            history=self.history,
            history_window=self.history_window,
            durability=self.durability,
            profile=self.profile,
            required_annotations=self.required_annotations,
        )


@dataclass(frozen=True)
class Landed:
    """Result of landing bytes into the store."""

    digest: Digest
    size: int
    fresh: bool


@dataclass(frozen=True)
class RefRecord:
    """Current ref target and metadata stored beside the namespace head."""

    digest: Digest
    by: Subject
    at: str
    meta: Mapping[str, cbor.Value] = field(default_factory=dict)
    previous: Digest | None = None


@dataclass(frozen=True)
class NamespaceOp:
    """One `SRV1` operation entry returned by `Store.namespace_history`."""

    version: Digest
    parents: tuple[Digest, ...]
    refs_root: Digest
    receipt: Digest | None
    headers: tuple[tuple[str, cbor.Value], ...]


@dataclass(frozen=True)
class SweepReport:
    """Result summary returned by `Store.sweep`."""

    kept: tuple[Digest, ...]
    removed: tuple[Digest, ...]
    reachable_objects: int
    deleted_loose: int
    deleted_packs: int
    bytes_reclaimed: int


@dataclass(frozen=True)
class DropReport:
    """Result returned by `Store.drop_view`."""

    removed: int
    view_id: str


@dataclass(frozen=True)
class ShedReport:
    """Result returned by `Store.shed`."""

    removed: bool


@dataclass(frozen=True)
class ScrubReport:
    """Result returned by `Store.scrub`."""

    checked: int
    corrupt: tuple[Digest, ...]


@dataclass(frozen=True)
class Entry:
    """High-level directory entry backed by `SRT1` `TreeEntry`."""

    name: str
    kind: EntryKind
    digest: Digest
    size: int
    executable: bool = False

    def to_tree_entry(self, algorithm: str = "sha256") -> TreeEntry:
        raw_kind = (
            KIND_EXECUTABLE
            if (self.kind == "blob" and self.executable)
            else _KIND_TO_RAW[self.kind]
        )
        return TreeEntry(
            kind=raw_kind,
            name=self.name,
            size=self.size,
            digest=_raw_digest(self.digest, algorithm),
        )

    @classmethod
    def from_tree_entry(cls, item: TreeEntry, *, algorithm: str = "sha256") -> Entry:
        if item.digest is None:
            raise FormatError(
                f"tree entry {item.name!r} has no digest",
                code="invalid_digest",
            )
        kind = _RAW_TO_KIND.get(item.kind)
        if kind is None:
            raise FormatError(
                f"unsupported tree entry kind {item.kind}",
                code="unknown_kind",
            )
        return cls(
            name=item.name,
            kind=kind,
            digest=_to_digest(algorithm, item.digest),
            size=item.size,
            executable=(item.kind == KIND_EXECUTABLE),
        )


@dataclass(frozen=True)
class Link:
    """High-level symlink entry backed by `SRT1` `TreeEntry`."""

    name: str
    target: str

    def to_tree_entry(self) -> TreeEntry:
        return TreeEntry(kind=KIND_SYMLINK, name=self.name, target=self.target)


@dataclass(frozen=True)
class Tree:
    """High-level sorted directory tree backed by deterministic `SRT1` CBOR."""

    entries: tuple[Entry | Link, ...]
    _digest_override: Digest | None = field(default=None, repr=False, compare=False)

    @classmethod
    def of(cls, entries: Iterable[Entry | Link]) -> Tree:
        ordered = tuple(sorted(entries, key=lambda e: e.name.encode("utf-8")))
        return cls(entries=ordered)

    def encode(self, *, algorithm: str = "sha256") -> bytes:
        raw_entries = [
            e.to_tree_entry() if isinstance(e, Link) else e.to_tree_entry(algorithm)
            for e in self.entries
        ]
        return RawTree.of(raw_entries).encode()

    def digest(self, *, algorithm: str = "sha256") -> Digest:
        if self._digest_override is not None:
            return self._digest_override
        return _to_digest(
            algorithm, compute_digest_bytes(self.encode(algorithm=algorithm), algorithm)
        )

    @classmethod
    def decode(cls, data: bytes, *, algorithm: str = "sha256") -> Tree:
        raw_tree = RawTree.decode(data)
        items: list[Entry | Link] = []
        for entry in raw_tree.entries:
            if entry.kind == KIND_SYMLINK:
                assert entry.target is not None
                items.append(Link(name=entry.name, target=entry.target))
            elif entry.kind in _RAW_TO_KIND:
                items.append(Entry.from_tree_entry(entry, algorithm=algorithm))
        return cls(entries=tuple(items))


def _coerce_sources(
    sources: Iterable[Source | TierBackend],
    *,
    algorithm: str,
) -> tuple[tuple[Source | TierBackend, ...], tuple[TierBackend, ...]]:
    raw_list = tuple(sources)
    backends: list[TierBackend] = []
    for src in raw_list:
        if isinstance(src, FolderSource):
            backends.append(LocalTierBackend(src.path))
        elif isinstance(src, HttpSource):
            backends.append(
                HttpTierBackend(
                    src.base_url,
                    timeout=src.connect_timeout,
                    algorithm=algorithm,
                )
            )
        elif isinstance(src, OriginHint):
            continue
        else:
            backends.append(src)
    return (raw_list, tuple(backends))


class _ProgressingSourceWrapper:
    """Thin backend proxy that forwards transport errors to a `Progress` callback."""

    def __init__(
        self,
        raw_source: Source | TierBackend,
        backend: TierBackend,
        progress: Progress,
    ) -> None:
        self._raw = raw_source
        self._backend = backend
        self._progress = progress
        self.capabilities = backend.capabilities

    def _report(self, error: Exception) -> None:
        if isinstance(error, Unreachable):
            if error.status is not None:
                self._progress(f"{self._raw}: HTTP {error.status}")
            else:
                self._progress(f"{self._raw}: {error}")
        else:
            self._progress(f"{self._raw}: {error}")

    def get(self, key: str, *, grant: Grant | None = None) -> bytes:
        try:
            return self._backend.get(key, grant=grant)
        except (MissingObject, Unreachable) as error:
            if isinstance(error, MissingObject) and isinstance(self._raw, HttpSource):
                self._progress(f"{self._raw.url(key)}: HTTP 404")
            elif isinstance(error, Unreachable):
                self._report(error)
            raise

    def get_range(
        self, key: str, offset: int, length: int, *, grant: Grant | None = None
    ) -> bytes:
        return self._backend.get_range(key, offset, length, grant=grant)

    def get_ranges(
        self, key: str, ranges: Sequence[tuple[int, int]], *, grant: Grant | None = None
    ) -> builtins.list[bytes]:
        return self._backend.get_ranges(key, ranges, grant=grant)

    def head(self, key: str, *, grant: Grant | None = None) -> Any:
        return self._backend.head(key, grant=grant)

    def list(self, prefix: str = "", *, grant: Grant | None = None) -> Any:
        return self._backend.list(prefix, grant=grant)

    def put(
        self,
        key: str,
        data: bytes,
        *,
        if_none_match: bool = False,
        grant: Grant | None = None,
    ) -> bool:
        return self._backend.put(key, data, if_none_match=if_none_match, grant=grant)

    def delete(self, key: str, *, grant: Grant | None = None) -> None:
        self._backend.delete(key, grant=grant)

    def path(self, key: str) -> Path | None:
        return self._backend.path(key)


def _upgrade_pre_freeze_store(engine: Any, ref_engine: Any) -> None:
    """Losslessly upgrade pre-freeze 64/65-byte hex refs and string view trees."""
    from livery.strongroom._formats._prolly import SCHEMA_GENERIC
    from livery.strongroom._formats._version import Version
    from livery.strongroom._prolly_map import build_from_sorted

    needs_seal = False
    refs_dir: Path = engine.root / "refs"
    if refs_dir.is_dir():
        for entry in sorted(refs_dir.iterdir(), key=lambda p: p.name):
            if (
                not entry.is_file()
                or entry.name.startswith(".")
                or entry.name.endswith(".lock")
            ):
                continue
            raw = read_bytes_retry(entry)
            stripped = raw[:-1] if len(raw) == 65 and raw.endswith(b"\n") else raw
            if len(stripped) != 64 or not all(
                48 <= b <= 57 or 97 <= b <= 102 for b in stripped
            ):
                continue
            ver_digest = bytes.fromhex(stripped.decode("ascii"))
            old_ver = Version.decode(engine.get(ver_digest))
            legacy_meta: dict[str, cbor.Value] | None = None
            if "ref_meta" not in old_ver.attachments:
                for hk, hv in old_ver.headers:
                    if hk == "ref_meta" and type(hv) is dict:
                        legacy_meta = hv
                        break
            if legacy_meta is not None:
                items: list[tuple[bytes, cbor.Value]] = []
                for ref_name, row in sorted(legacy_meta.items()):
                    if (
                        type(row) is list
                        and len(row) == 6
                        and type(row[0]) is str
                        and type(row[4]) is dict
                    ):
                        new_row: list[cbor.Value] = [
                            bytes.fromhex(Digest.parse(row[0]).encoded),
                            row[1],
                            row[2],
                            row[3],
                        ]
                        if type(row[5]) is str:
                            new_row.append(dict(row[4]))
                            new_row.append(bytes.fromhex(Digest.parse(row[5]).encoded))
                        elif row[4]:
                            new_row.append(dict(row[4]))
                        items.append((ref_name.encode("utf-8"), new_row))
                meta_root = build_from_sorted(
                    ref_engine._blocks, items, schema_id=SCHEMA_GENERIC
                )
                new_ver = Version(
                    tree=old_ver.tree,
                    parents=old_ver.parents,
                    attachments={**old_ver.attachments, "ref_meta": meta_root},
                    receipt=old_ver.receipt,
                    headers=tuple(
                        (hk, hv) for hk, hv in old_ver.headers if hk != "ref_meta"
                    ),
                )
                ver_digest = engine.put(new_ver.encode())
                needs_seal = True
            tmp = refs_dir / f".{entry.name}.{uuid.uuid4().hex}.tmp"
            tmp.write_bytes(ver_digest)
            replace_atomic(tmp, entry)
        if needs_seal:
            engine.seal()

    views_dir: Path = engine.root / "index" / _VIEWS_INDEX_DIR
    if views_dir.is_dir():
        for view_path in sorted(views_dir.glob("*.cbor")):
            raw_view = cbor.decode(read_bytes_retry(view_path))
            if type(raw_view) is dict and type(raw_view.get("tree")) is str:
                parsed = Digest.parse(raw_view["tree"])
                updated = dict(raw_view)
                updated["tree"] = bytes.fromhex(parsed.encoded)
                tmp = views_dir / f".{view_path.name}.{uuid.uuid4().hex}.tmp"
                tmp.write_bytes(cbor.encode(updated))
                replace_atomic(tmp, view_path)


class Store:
    """Unified high-level strongroom store backed by CBOR packs and prolly refs."""

    def __init__(
        self,
        engine: Any,
        ref_engine: Any,
        namespaces: Mapping[str, Namespace],
        *,
        raw_sources: tuple[Source | TierBackend, ...] = (),
        offline: bool = False,
        progress: Progress = silent,
        clock: Clock = now,
        auto_seal: bool = True,
    ) -> None:
        from livery.strongroom._objects import ObjectEngine
        from livery.strongroom._refs import RefEngine

        self.engine: ObjectEngine = engine
        self.ref_engine: RefEngine = ref_engine
        self.root: Path = engine.root
        self.manifest: Manifest = engine.manifest
        self.algorithm: Algorithm = ALGORITHMS[engine.manifest.algorithm]
        self.namespaces: dict[str, Namespace] = dict(namespaces)
        self.raw_sources = raw_sources
        self.offline = offline
        self.progress = progress
        self.clock = clock
        self.auto_seal = auto_seal
        self._views_dir: Path = self.root / "index" / _VIEWS_INDEX_DIR

    @classmethod
    def create(
        cls,
        root: Path,
        *,
        algorithm: str = "sha256",
        namespaces: Iterable[Namespace] = (),
        sources: Iterable[Source | TierBackend] = (),
        offline: bool = False,
        progress: Progress = silent,
        clock: Clock = now,
        policy: StoragePolicy = _DEFAULT_POLICY,
        profile: ProfileName | None = None,
        auto_seal: bool = True,
    ) -> Store:
        from livery.strongroom._objects import ObjectEngine
        from livery.strongroom._refs import RefEngine

        if algorithm not in ALGORITHMS:
            known = ", ".join(sorted(ALGORITHMS))
            raise ManifestError(f"unknown algorithm {algorithm!r} (known: {known})")
        ns_list = tuple(namespaces)
        ns_map = {ns.name: ns for ns in ns_list}
        raw_sources, backends = _coerce_sources(sources, algorithm=algorithm)
        wrapped = tuple(
            _ProgressingSourceWrapper(r, b, progress)
            for r, b in zip(
                (s for s in raw_sources if not isinstance(s, OriginHint)),
                backends,
                strict=True,
            )
        )
        engine = ObjectEngine.create(
            root,
            algorithm=cast(AlgorithmName, algorithm),
            profile=profile,
            policy=policy,
            sources=wrapped,
        )
        ref_engine = RefEngine(engine, {ns.name: ns.to_config() for ns in ns_list})
        return cls(
            engine,
            ref_engine,
            ns_map,
            raw_sources=raw_sources,
            offline=offline,
            progress=progress,
            clock=clock,
            auto_seal=auto_seal,
        )

    @classmethod
    def open(
        cls,
        root: Path,
        *,
        namespaces: Iterable[Namespace] = (),
        sources: Iterable[Source | TierBackend] = (),
        offline: bool = False,
        progress: Progress = silent,
        clock: Clock = now,
        policy: StoragePolicy = _DEFAULT_POLICY,
        auto_seal: bool = True,
    ) -> Store:
        from livery.strongroom._objects import ObjectEngine
        from livery.strongroom._refs import RefEngine

        ns_list = tuple(namespaces)
        ns_map = {ns.name: ns for ns in ns_list}
        manifest_path = root / MANIFEST_NAME
        if not manifest_path.is_file():
            raise ManifestError(f"no {MANIFEST_NAME} in {root}")
        try:
            manifest = Manifest.decode(manifest_path.read_bytes())
        except FormatError as error:
            raise ManifestError(str(error)) from None
        raw_sources, backends = _coerce_sources(sources, algorithm=manifest.algorithm)
        wrapped = tuple(
            _ProgressingSourceWrapper(r, b, progress)
            for r, b in zip(
                (s for s in raw_sources if not isinstance(s, OriginHint)),
                backends,
                strict=True,
            )
        )
        engine = ObjectEngine.open(root, policy=policy, sources=wrapped)
        ref_engine = RefEngine(engine, {ns.name: ns.to_config() for ns in ns_list})
        _upgrade_pre_freeze_store(engine, ref_engine)
        return cls(
            engine,
            ref_engine,
            ns_map,
            raw_sources=raw_sources,
            offline=offline,
            progress=progress,
            clock=clock,
            auto_seal=auto_seal,
        )

    @classmethod
    def drop(cls, root: Path, *, views: bool = True) -> bool:
        """Unseal and remove a store or view tree at *root* and its tracked views.

        Returns `True` when *root* existed and was removed, or `False` when *root*
        was already absent. When *views* is `True`, external views recorded under
        `root / "index" / "views"` whose `.strongroom-view` marker matches the
        recorded view id are unsealed and removed first. Read-only `0o444` files and
        `0o555` directories are made writable on demand.
        """
        from livery.strongroom import _rungs, _views

        if not root.exists() and not root.is_symlink():
            return False
        if views and root.is_dir() and not root.is_symlink():
            views_dir = root / "index" / _VIEWS_INDEX_DIR
            if views_dir.is_dir():
                algorithm = "sha256"
                manifest_path = root / MANIFEST_NAME
                if manifest_path.is_file():
                    with contextlib.suppress(OSError, FormatError):
                        algorithm = Manifest.decode(
                            manifest_path.read_bytes()
                        ).algorithm
                for record_path in sorted(views_dir.glob("*.cbor")):
                    try:
                        rec = ViewRecord.decode(
                            read_bytes_retry(record_path), algorithm=algorithm
                        )
                    except (OSError, FormatError, cbor.CodecError):
                        continue
                    at_path = Path(rec.at)
                    if at_path.exists() or at_path.is_symlink():
                        with contextlib.suppress(OSError, FormatError):
                            _views.drop_view(at_path, rec.id)
        if root.is_symlink() or root.is_file():
            _rungs.remove(root)
        else:
            _rungs.remove_tree(root)
        return True

    # ---- Object operations ----

    def put(self, data: bytes, *, expected: Digest | None = None) -> Digest:
        exp_raw = _raw_digest(expected, self.algorithm.name) if expected else None
        raw = self.engine.put(data, expected=exp_raw)
        if self.auto_seal:
            self.engine.seal()
        return _to_digest(self.algorithm.name, raw)

    def put_many(self, items: Sequence[tuple[bytes, Digest | None]]) -> list[Digest]:
        pairs = [
            (data, _raw_digest(exp, self.algorithm.name) if exp else None)
            for data, exp in items
        ]
        raws = self.engine.put_many(pairs)
        if self.auto_seal:
            self.engine.seal()
        return [_to_digest(self.algorithm.name, raw) for raw in raws]

    def land_stream(
        self,
        stream: IO[bytes],
        *,
        expected: Digest | None = None,
    ) -> Landed:
        exp_raw = _raw_digest(expected, self.algorithm.name) if expected else None
        raw, size, fresh = self.engine.put_stream(stream, expected=exp_raw)
        if self.auto_seal:
            self.engine.seal()
        return Landed(
            digest=_to_digest(self.algorithm.name, raw),
            size=size,
            fresh=fresh,
        )

    def land(
        self,
        source: bytes | bytearray | memoryview | IO[bytes] | Path,
        *,
        expected: Digest | None = None,
    ) -> Landed:
        if isinstance(source, Path):
            with source.open("rb") as fh:
                return self.land_stream(fh, expected=expected)
        if isinstance(source, (bytes, bytearray, memoryview)):
            return self.land_stream(io.BytesIO(source), expected=expected)
        return self.land_stream(source, expected=expected)

    def get(self, digest: Digest) -> bytes:
        raw = _raw_digest(digest, self.algorithm.name)
        return self.engine.get(raw)

    def read(self, digest: Digest) -> bytes:
        return self.get(digest)

    def objects(self) -> list[Digest]:
        self.engine.seal()
        self.engine._load_midx_if_present()
        midx = self.engine._midx
        if midx is None:
            midx = self.engine.rebuild_index()
        return [_to_digest(self.algorithm.name, d) for d in midx.digests]

    def open_stream(self, digest: Digest) -> io.BytesIO | Any:
        raw = _raw_digest(digest, self.algorithm.name)
        return self.engine.open_stream(raw)

    def state(self, digest: Digest) -> ObjectState:
        raw = _raw_digest(digest, self.algorithm.name)
        loc = self.engine.stat(raw).location
        if loc == "erased":
            return "erased"
        if loc == "absent":
            return "absent"
        return "present"

    def path(self, digest: Digest, *, executable: bool = False) -> Path:
        from livery.strongroom import _views

        raw = _raw_digest(digest, self.algorithm.name)
        return _views.path(self.engine, raw, executable=executable)

    def object_path(self, digest: Digest) -> Path:
        raw = _raw_digest(digest, self.algorithm.name)
        return self.engine._loose_path(raw)

    def evict(self, digest: Digest) -> bool:
        removed = self.shed(digest).removed
        raw = _raw_digest(digest, self.algorithm.name)
        self.engine.seal()
        midx = self.engine._midx
        if midx is not None and midx.lookup(raw) is not None:
            live = {d for d in midx.digests if d != raw}
            self.compact(live_digests=live)
            removed = True
        return removed

    def reachable(self, root: Digest) -> set[Digest]:
        from livery.strongroom._sweep import walk_reachable

        raw_root = _raw_digest(root, self.algorithm.name)
        live, _bitset = walk_reachable(
            self.engine,
            [(raw_root, "any_node")],
            midx=None,
            allow_missing=True,
        )
        return {_to_digest(self.algorithm.name, d) for d in live}

    def fetch(self, digest: Digest, *, origin: OriginHint | None = None) -> Path:
        raw = _raw_digest(digest, self.algorithm.name)
        loc = self.engine.stat(raw).location
        if loc == "erased":
            raise ErasedObject(f"object {digest} is erased")
        if loc in ("unsealed", "packed", "loose"):
            return self.path(digest)
        # Try configured FolderSource/HttpSource/TierBackend sources.
        try:
            self.engine.get(raw)
            return self.path(digest)
        except PolicyDenied:
            raise
        except MissingObject:
            pass
        # Origin hints (never consulted when offline).
        if not self.offline:
            hints: list[OriginHint] = []
            if origin is not None and origin.digest == digest:
                hints.append(origin)
            hints.extend(
                src
                for src in self.raw_sources
                if isinstance(src, OriginHint) and src.digest == digest
            )
            for hint in hints:
                try:
                    with fetch_url(
                        hint.url,
                        connect_timeout=hint.connect_timeout,
                        transfer_timeout=hint.transfer_timeout,
                    ) as resp:
                        self.engine.put_stream(resp, expected=raw)
                except Unreachable as error:
                    self.progress(f"{hint.url}: {error}")
                    continue
                return self.path(digest)
        raise MissingObject(f"object {digest} is absent")

    def seal(self) -> None:
        self.engine.seal()

    def write_listing(
        self, key: str = "listing.cbor", *, include_pack_sizes: bool = False
    ) -> Path:
        return self.engine.write_listing(key, include_pack_sizes=include_pack_sizes)

    def erase(
        self,
        digest: Digest,
        *,
        by: Subject,
        reason: str,
        at: str = "",
    ) -> Tombstone:
        del at
        raw = _raw_digest(digest, self.algorithm.name)
        return self.engine.erase(raw, by_kind=by.kind, by_value=by.value, reason=reason)

    def writer_lease(
        self, *, proc_start: int | None = None
    ) -> AbstractContextManager[WriterLease]:
        """Register a re-entrant writer epoch lease protecting in-flight writes."""
        return self.engine.writer_lease(proc_start=proc_start)

    def compact(
        self,
        *,
        live_digests: set[bytes] | None = None,
        train_dict: bool = False,
        delta_pairs: Mapping[bytes, bytes] | None = None,
        auto_delta: bool = False,
        delta_window: int = 4,
        dict_size: int = 8192,
        grace_ns: int = 0,
        cutoff_ns: int | None = None,
    ) -> Any:
        from livery.strongroom._compact import compact

        return compact(
            self.engine,
            live_digests=live_digests,
            train_dict=train_dict,
            delta_pairs=delta_pairs,
            auto_delta=auto_delta,
            delta_window=delta_window,
            dict_size=dict_size,
            grace_ns=grace_ns,
            cutoff_ns=cutoff_ns,
        )

    def scrub(self) -> ScrubReport:
        checked = 0
        corrupt: list[Digest] = []
        self.engine.seal()
        midx = self.engine._midx
        if midx is not None:
            for rec in midx.iter_entries():
                checked += 1
                try:
                    self.engine.get(rec.digest)
                except IntegrityError:
                    corrupt.append(_to_digest(self.algorithm.name, rec.digest))
        return ScrubReport(checked=checked, corrupt=tuple(corrupt))

    def close(self) -> None:
        self.engine.close()

    # ---- Ref operations ----

    def ref(self, namespace: str, name: str) -> Digest | None:
        raw = self.ref_engine.get_ref(namespace, name)
        if raw is None:
            return None
        return _to_digest(self.algorithm.name, raw)

    def refs(self, namespace: str) -> list[str]:
        return sorted(self.ref_engine.list_refs(namespace))

    def record(self, namespace: str, name: str) -> RefRecord | None:
        target = self.ref(namespace, name)
        if target is None:
            return None
        target_raw = _raw_digest(target, self.algorithm.name)
        row = self.ref_engine.get_ref_meta(namespace, name)
        if (
            type(row) is list
            and len(row) in (4, 5, 6)
            and type(row[0]) is bytes
            and row[0] == target_raw
            and type(row[1]) is str
            and type(row[2]) is str
            and type(row[3]) is str
        ):
            meta_raw = row[4] if len(row) >= 5 else {}
            prev_raw = row[5] if len(row) == 6 else None
            if type(meta_raw) is dict and (
                prev_raw is None or (type(prev_raw) is bytes and len(prev_raw) == 32)
            ):
                prev_d = (
                    _to_digest(self.algorithm.name, prev_raw)
                    if type(prev_raw) is bytes
                    else None
                )
                return RefRecord(
                    digest=target,
                    by=Subject(cast(Any, row[1]), row[2]),
                    at=row[3],
                    meta=dict(meta_raw),
                    previous=prev_d,
                )
        return RefRecord(digest=target, by=Subject("person", "unknown"), at="")

    def set_ref(
        self,
        namespace: str,
        name: str,
        target: Digest,
        *,
        previous: Digest | _UnsetType | None = _UNSET,
        by: Subject,
        meta: Mapping[str, cbor.Value] | None = None,
        message: str = "",
        at: str = "",
    ) -> RefRecord:
        del message
        target_raw = _raw_digest(target, self.algorithm.name)
        expected: bytes | _UnsetType | None
        if isinstance(previous, _UnsetType):
            expected = _UNSET
            prior = self.ref(namespace, name)
        elif previous is None:
            expected = None
            prior = None
        else:
            expected = _raw_digest(previous, self.algorithm.name)
            prior = previous
        stamp = at or self.clock()
        if stamp != "":
            check_timestamp(stamp, where="ref_record.at")
        meta_copy: dict[str, cbor.Value] = dict(meta) if meta is not None else {}
        record = RefRecord(
            digest=target,
            by=by,
            at=stamp,
            meta=meta_copy,
            previous=prior,
        )
        encoded_row: list[cbor.Value] = [
            target_raw,
            record.by.kind,
            record.by.value,
            record.at,
        ]
        if record.previous is not None:
            encoded_row.append(dict(record.meta))
            encoded_row.append(_raw_digest(record.previous, self.algorithm.name))
        elif record.meta:
            encoded_row.append(dict(record.meta))
        self.ref_engine.set_ref(
            namespace,
            name,
            target_raw,
            expected=expected,
            meta_updates={name: encoded_row},
        )
        return record

    def drop_ref(
        self,
        namespace: str,
        name: str,
        *,
        previous: Digest | _UnsetType | None = _UNSET,
    ) -> None:
        expected: bytes | _UnsetType | None
        if isinstance(previous, _UnsetType):
            expected = _UNSET
        elif previous is None:
            expected = None
        else:
            expected = _raw_digest(previous, self.algorithm.name)
        self.ref_engine.set_ref(
            namespace,
            name,
            None,
            expected=expected,
            meta_updates={name: None},
        )

    def namespace_history(
        self, namespace: str, *, limit: int | None = None
    ) -> tuple[NamespaceOp, ...]:
        """Return *namespace* operation history in BFS order from the current head."""
        alg = self.algorithm.name
        entries = self.ref_engine.namespace_history(namespace, limit=limit)
        return tuple(
            NamespaceOp(
                version=_to_digest(alg, digest),
                parents=tuple(_to_digest(alg, p) for p in ver.parents),
                refs_root=_to_digest(alg, ver.tree),
                receipt=(
                    _to_digest(alg, ver.receipt) if ver.receipt is not None else None
                ),
                headers=ver.headers,
            )
            for digest, ver in entries
        )

    def restore_namespace(
        self,
        namespace: str,
        op_digest: Digest,
        *,
        headers: Sequence[tuple[str, cbor.Value]] = (),
        receipt: Digest | None = None,
    ) -> Digest:
        """Forward-commit *namespace* to the tree and attachments of *op_digest*."""
        alg = self.algorithm.name
        raw_op = _raw_digest(op_digest, alg)
        raw_receipt = _raw_digest(receipt, alg) if receipt is not None else None
        new_raw = self.ref_engine.restore_namespace(
            namespace,
            raw_op,
            headers=headers,
            receipt=raw_receipt,
        )
        return _to_digest(alg, new_raw)

    # ---- DAG & delta pack operations ----

    def merge_base(self, v1: Digest, v2: Digest) -> tuple[Digest, ...]:
        """Return sorted maximal common ancestors of `SRV1` versions *v1* and *v2*."""
        from livery.strongroom._dag import merge_base as _merge_base

        alg = self.algorithm.name
        raw1 = _raw_digest(v1, alg)
        raw2 = _raw_digest(v2, alg)
        return tuple(_to_digest(alg, d) for d in _merge_base(self.engine, raw1, raw2))

    def missing_objects(
        self,
        want_roots: Sequence[Digest],
        *,
        have_roots: Sequence[Digest] = (),
    ) -> tuple[Digest, ...]:
        """Return post-order digests reachable from *want_roots* minus *have_roots*."""
        from livery.strongroom._bundle import missing_objects as _missing_objects

        alg = self.algorithm.name
        raw_want = tuple(_raw_digest(d, alg) for d in want_roots)
        raw_have = tuple(_raw_digest(d, alg) for d in have_roots)
        return tuple(
            _to_digest(alg, d)
            for d in _missing_objects(self.engine, raw_want, have_roots=raw_have)
        )

    def export_pack(
        self,
        want_roots: Sequence[Digest],
        *,
        have_roots: Sequence[Digest] = (),
    ) -> bytes:
        """Export a self-contained `.pack` for *want_roots* minus *have_roots*."""
        from livery.strongroom._bundle import export_pack as _export_pack

        alg = self.algorithm.name
        raw_want = tuple(_raw_digest(d, alg) for d in want_roots)
        raw_have = tuple(_raw_digest(d, alg) for d in have_roots)
        return _export_pack(self.engine, raw_want, have_roots=raw_have)

    def import_pack(self, pack_bytes: bytes) -> ImportReport:
        """Verify and import a self-contained `.pack` into this store."""
        from livery.strongroom._bundle import import_pack as _import_pack

        return _import_pack(self.engine, pack_bytes)

    # ---- Sweep ----

    def sweep(
        self,
        *,
        grace_ns: int = 0,
        extra_roots: Iterable[Digest] = (),
        dry_run: bool = False,
        proc_start_probe: Callable[[int], int | None] | None = None,
    ) -> SweepReport:
        from livery.strongroom._sweep import sweep as _run_sweep

        raw_roots = tuple(_raw_digest(d, self.algorithm.name) for d in extra_roots)
        res = _run_sweep(
            self.engine,
            self.ref_engine,
            grace_ns=grace_ns,
            extra_roots=raw_roots,
            dry_run=dry_run,
            proc_start_probe=proc_start_probe,
        )
        kept = tuple(
            sorted(
                (_to_digest(self.algorithm.name, d) for d in res.kept_digests),
                key=str,
            )
        )
        removed = tuple(
            sorted(
                (_to_digest(self.algorithm.name, d) for d in res.reclaimed_digests),
                key=str,
            )
        )
        return SweepReport(
            kept=kept,
            removed=removed,
            reachable_objects=res.reachable_objects,
            deleted_loose=res.deleted_loose,
            deleted_packs=res.deleted_packs,
            bytes_reclaimed=res.bytes_reclaimed,
        )

    # ---- Materialiser ----

    def _view_record_path(self, view_id: str) -> Path:
        return self._views_dir / f"{view_id}.cbor"

    def _save_view_record(self, rec: ViewRecord) -> None:
        self._views_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._views_dir / f".{rec.id}.{uuid.uuid4().hex}.tmp"
        tmp.write_bytes(rec.encode())
        replace_atomic(tmp, self._view_record_path(rec.id))

    def view(
        self,
        tree_digest: Digest,
        at: Path,
        *,
        writable: bool = False,
        profile: ProfileName = "portable",
        max_workers: int = 4,
        paths: Sequence[str] | None = None,
        materialize_sides: bool = False,
    ) -> ViewRecord:
        from livery.strongroom import _views

        raw_root = _raw_digest(tree_digest, self.algorithm.name)
        report = _views.view(
            self.engine,
            raw_root,
            at,
            writable=writable,
            profile=profile,
            max_workers=max_workers,
            paths=paths,
            materialize_sides=materialize_sides,
        )
        entries = tuple(ViewEntry(path=p, rung=r) for p, r in report.rungs)
        rec = ViewRecord(
            id=report.view_id,
            at=str(at),
            tree=tree_digest,
            writable=writable,
            entries=entries,
            paths=report.paths,
            conflicts=dict(report.conflicts),
        )
        self._save_view_record(rec)
        at_str = str(at)
        for old in self.views():
            if old.at == at_str and old.id != rec.id:
                unlink_atomic(self._view_record_path(old.id), missing_ok=True)
        return rec

    def status(
        self,
        at: Path,
        *,
        ignore: IgnoreSpec = None,
        profile: ProfileName = "portable",
    ) -> ViewStatus:
        """Compare view *at* against its recorded tree without mutating the store."""
        from livery.strongroom import _views

        return _views.status(self.engine, at, ignore=ignore, profile=profile)

    def update_view(
        self,
        at: Path,
        target_tree: Digest,
        *,
        paths: Sequence[str] | None = None,
        force: bool = False,
        profile: ProfileName = "portable",
        materialize_sides: bool = False,
    ) -> ViewRecord:
        """Incrementally switch view *at* to *target_tree* on changed paths only."""
        from livery.strongroom import _views

        raw_target = _raw_digest(target_tree, self.algorithm.name)
        report = _views.update_view(
            self.engine,
            at,
            raw_target,
            paths=paths,
            force=force,
            profile=profile,
            materialize_sides=materialize_sides,
        )
        old_rec = self.view_record(report.view_id)
        writable = old_rec.writable if old_rec is not None else False
        entries = tuple(ViewEntry(path=p, rung=r) for p, r in report.rungs)
        rec = ViewRecord(
            id=report.view_id,
            at=str(at),
            tree=target_tree,
            writable=writable,
            entries=entries,
            paths=report.paths,
            conflicts=dict(report.conflicts),
        )
        self._save_view_record(rec)
        return rec

    def resolve_conflict(
        self,
        at: Path,
        rel_path: str,
        *,
        choice: Literal["base", "delete", "working"] | int = "working",
        materialize_sides: bool = False,
        profile: ProfileName = "portable",
    ) -> ViewRecord:
        """Resolve one conflicted path in view *at* and persist the updated record."""
        from livery.strongroom import _views

        updated_marker = _views.resolve_conflict(
            self.engine,
            at,
            rel_path,
            choice=choice,
            materialize_sides=materialize_sides,
            profile=profile,
        )
        rec = self.view_record(updated_marker.view_id)
        if rec is not None:
            return rec
        return ViewRecord(
            id=updated_marker.view_id,
            at=str(at),
            tree=_to_digest(self.algorithm.name, updated_marker.root),
            writable=updated_marker.writable,
            paths=updated_marker.paths,
            conflicts=dict(updated_marker.conflicts),
        )

    def views(self) -> tuple[ViewRecord, ...]:
        if not self._views_dir.is_dir():
            return ()
        out: list[ViewRecord] = []
        for p in sorted(self._views_dir.glob("*.cbor")):
            try:
                out.append(
                    ViewRecord.decode(
                        read_bytes_retry(p), algorithm=self.algorithm.name
                    )
                )
            except (OSError, FormatError):
                continue
        return tuple(out)

    def view_record(self, at_or_id: Path | str) -> ViewRecord | None:
        if isinstance(at_or_id, str) and "/" not in at_or_id and "\\" not in at_or_id:
            rec_path = self._view_record_path(at_or_id)
            if rec_path.is_file():
                try:
                    return ViewRecord.decode(
                        read_bytes_retry(rec_path), algorithm=self.algorithm.name
                    )
                except (OSError, FormatError):
                    pass
        marker_path = Path(at_or_id) / ".strongroom-view"
        if marker_path.is_file():
            try:
                marker = ViewMarker.decode(read_bytes_retry(marker_path))
                if marker.store_id == self.engine.manifest.store_id:
                    rec_path = self._view_record_path(marker.view_id)
                    if rec_path.is_file():
                        return ViewRecord.decode(
                            read_bytes_retry(rec_path), algorithm=self.algorithm.name
                        )
            except (OSError, FormatError):
                pass
        wanted = str(at_or_id)
        for rec in self.views():
            if rec.at == wanted or rec.id == wanted:
                return rec
        return None

    def drop_view(self, at_or_id: Path | str) -> DropReport:
        from livery.strongroom import _views

        rec = self.view_record(at_or_id)
        if rec is None:
            raise FormatError(
                f"no view recorded at {at_or_id}",
                code="view_missing",
            )
        at_path = Path(rec.at)
        if at_path.exists() or at_path.is_symlink():
            skip_disk = False
            if str(at_or_id) == rec.id:
                marker_path = at_path / ".strongroom-view"
                if marker_path.is_file():
                    with contextlib.suppress(OSError, FormatError):
                        marker = ViewMarker.decode(read_bytes_retry(marker_path))
                        skip_disk = marker.view_id != rec.id
            if not skip_disk:
                _views.drop_view(at_path, rec.id)
        unlink_atomic(self._view_record_path(rec.id), missing_ok=True)
        return DropReport(removed=len(rec.entries), view_id=rec.id)

    def collect(
        self,
        root: Path,
        names: Sequence[str] | None = None,
        *,
        executable: Iterable[str] = (),
        profile: ProfileName = "portable",
        ignore: IgnoreSpec = None,
        chunk_threshold: int | None = None,
        allow_conflicts: bool = False,
    ) -> Tree:
        from livery.strongroom import _views
        from livery.strongroom._prolly_map import EngineBlockStore, iter_directory

        with self.writer_lease():
            _kind, root_d = _views.collect(
                self.engine,
                root,
                names=names,
                executable=executable,
                profile=profile,
                unescape="auto",
                ignore=ignore,
                chunk_threshold=chunk_threshold,
                allow_conflicts=allow_conflicts,
            )
        adapter = EngineBlockStore(self.engine)
        hi: list[Entry | Link] = []
        for entry in iter_directory(adapter, root_d):
            if entry.kind == KIND_CONFLICT:
                continue
            if entry.kind == KIND_SYMLINK:
                hi.append(Link(name=entry.name, target=entry.target or ""))
            else:
                assert entry.digest is not None
                hi.append(
                    Entry(
                        name=entry.name,
                        kind=_RAW_TO_KIND[entry.kind],
                        digest=_to_digest(self.algorithm.name, entry.digest),
                        size=entry.size,
                        executable=(entry.kind == KIND_EXECUTABLE),
                    )
                )
        return Tree(
            entries=tuple(hi),
            _digest_override=_to_digest(self.algorithm.name, root_d),
        )

    def shed(self, digest: Digest) -> ShedReport:
        from livery.strongroom import _views

        raw = _raw_digest(digest, self.algorithm.name)
        return ShedReport(removed=_views.shed(self.engine, raw))

    def prefetch(
        self, tree_digest: Digest, *, paths: Sequence[str] | None = None
    ) -> int:
        from livery.strongroom import _views

        raw = _raw_digest(tree_digest, self.algorithm.name)
        return _views.prefetch(self.engine, raw, paths=paths)

    def diff_trees(
        self,
        old_tree: Digest,
        new_tree: Digest,
        *,
        paths: Sequence[str] | None = None,
    ) -> tuple[TreeDiffEntry, ...]:
        """Compute the recursive structural diff from *old_tree* to *new_tree*."""
        from livery.strongroom._diff import diff_trees as _diff_trees

        old_raw = _raw_digest(old_tree, self.algorithm.name)
        new_raw = _raw_digest(new_tree, self.algorithm.name)
        return _diff_trees(self.engine, old_raw, new_raw, paths=paths)

    def merge_trees(
        self,
        base_tree: Digest | None,
        ours_tree: Digest,
        theirs_tree: Digest,
        *,
        text_merge: bool = True,
    ) -> MergeResult:
        """Perform a conflict-preserving algebraic 3-way merge of directory trees."""
        from livery.strongroom._merge import merge_trees as _merge_trees

        base_raw = (
            _raw_digest(base_tree, self.algorithm.name)
            if base_tree is not None
            else None
        )
        ours_raw = _raw_digest(ours_tree, self.algorithm.name)
        theirs_raw = _raw_digest(theirs_tree, self.algorithm.name)
        return _merge_trees(
            self.engine,
            base_raw,
            ours_raw,
            theirs_raw,
            text_merge=text_merge,
        )

    def merge_versions(
        self,
        ours_version: Digest,
        theirs_version: Digest,
        *,
        text_merge: bool = True,
    ) -> MergeResult:
        """Merge two `SRV1` versions using `merge_base` and `merge_trees`."""
        from livery.strongroom._merge import merge_versions as _merge_versions

        ours_raw = _raw_digest(ours_version, self.algorithm.name)
        theirs_raw = _raw_digest(theirs_version, self.algorithm.name)
        return _merge_versions(
            self.engine,
            ours_raw,
            theirs_raw,
            text_merge=text_merge,
        )


__all__ = [
    "LAYOUT_VERSION",
    "MANIFEST_NAME",
    "MUTATION_CLASSES",
    "Clock",
    "DropReport",
    "Entry",
    "EntryKind",
    "Landed",
    "Link",
    "Manifest",
    "MutationClass",
    "Namespace",
    "NamespaceOp",
    "ObjectState",
    "RefRecord",
    "ScrubReport",
    "ShedReport",
    "Store",
    "SweepReport",
    "Tree",
    "ViewConflict",
    "ViewEntry",
    "ViewRecord",
    "now",
    "silent",
]
