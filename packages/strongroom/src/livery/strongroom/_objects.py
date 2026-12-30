"""Object engine: packs, `midx`, recipes, and erasure."""

from __future__ import annotations

import bisect
import concurrent.futures
import hashlib
import io
import os
import secrets
import threading
import time
import uuid
from collections.abc import Callable, Collection, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Final, Literal

from livery.strongroom._backends._local import (
    _WIN_RETRY_ATTEMPTS,
    LocalTierBackend,
    _retry_delay,
    _sleep_fn,
    durable_sync_fd,
    read_bytes_retry,
    unlink_atomic,
)
from livery.strongroom._digest import ALGORITHMS
from livery.strongroom._errors import (
    ErasedObject,
    FormatError,
    IntegrityError,
    ManifestError,
    MissingObject,
    Unreachable,
)
from livery.strongroom._formats._blake3 import (
    DIGEST_SIZE,
    Blake3OutboardState,
    build_bao_outboard,
    compute_digest_bytes,
)
from livery.strongroom._formats._chunkers import (
    DEFAULT_FASTCDC_AVG,
    DEFAULT_FASTCDC_MAX,
    DEFAULT_FASTCDC_MIN,
    iter_fastcdc_stream,
)
from livery.strongroom._formats._compression import (
    ENCODING_PLAIN,
    ENCODING_ZSTD,
    ENCODING_ZSTD_DELTA,
    ENCODING_ZSTD_DICT,
    compress_with_bypass,
    compress_zstd,
    decompress_zstd,
    decompress_zstd_delta,
    decompress_zstd_dict,
)
from livery.strongroom._formats._manifest import (
    LAYOUT_VERSION,
    MANIFEST_NAME,
    AlgorithmName,
    Manifest,
    ProfileName,
)
from livery.strongroom._formats._midx import (
    LOOSE_PACK_ID,
    MidxRecord,
    MultiPackIndex,
    build_midx,
    decode_midx,
    decode_verified_log,
    encode_verified_log_entry,
)
from livery.strongroom._formats._pack import (
    PackIndex,
    PackInputEntry,
    build_pack_and_idx,
    crc32c,
    decode_idx,
    decode_pack_entry_header,
    pack_read_entry,
    rebuild_idx_from_pack,
)
from livery.strongroom._formats._policy import DurabilityMode, StoragePolicy
from livery.strongroom._formats._recipe import (
    MAGIC_RECIPE,
    ChunkSeg,
    HoleSeg,
    LiteralSeg,
    Recipe,
    SliceSeg,
    SpanSeg,
)
from livery.strongroom._formats._records import TierListing, Tombstone, WriterLease
from livery.strongroom._locks import TokenLock
from livery.strongroom._tier import Grant, PolicyDenied, TierBackend

ObjectLocation = Literal["unsealed", "packed", "loose", "erased", "absent"]
KIND_HINT_BLOB: Final = 0
KIND_HINT_STRUCTURED: Final = 1
_SHARD_COUNT: Final = 64
_RECIPE_PREFIX_MAGIC: Final = b"\x84\x44" + MAGIC_RECIPE
_STRUCTURED_MAGICS: Final[frozenset[bytes]] = frozenset(
    {b"SRT1", b"SRP1", b"SRV1", b"SRR1", b"SRA1"}
)
_DEFAULT_POLICY: Final = StoragePolicy()
_O_BINARY: Final[int] = getattr(os, "O_BINARY", 0)
STREAM_CHUNK_SIZE: Final = 1 << 20


def _is_staged_or_hidden(name: str) -> bool:
    """Return `True` for hidden dotfiles or in-flight `.part` staging files."""
    return name.startswith(".") or name.endswith(".part")


def detect_kind_hint(data: bytes) -> int:
    """Return `KIND_HINT_STRUCTURED` when *data* starts with a tagged CBOR array."""
    if (
        len(data) >= 6
        and 0x81 <= data[0] <= 0x97
        and data[1] == 0x44
        and data[2:6] in _STRUCTURED_MAGICS
    ):
        return KIND_HINT_STRUCTURED
    return KIND_HINT_BLOB


@dataclass(frozen=True)
class ObjectStat:
    """Metadata returned by `stat` and `stat_many`."""

    digest: bytes
    size: int
    location: ObjectLocation
    pack_name: str | None = None


class _UnsealedTable:
    """64-way sharded in-process visibility map for unsealed arena entries."""

    def __init__(self) -> None:
        self._shards: tuple[tuple[threading.Lock, dict[bytes, bytes]], ...] = tuple(
            (threading.Lock(), {}) for _ in range(_SHARD_COUNT)
        )

    def put(self, digest: bytes, data: bytes) -> None:
        lock, bucket = self._shards[digest[0] & 63]
        with lock:
            bucket[digest] = data

    def get(self, digest: bytes) -> bytes | None:
        lock, bucket = self._shards[digest[0] & 63]
        with lock:
            return bucket.get(digest)

    def remove_many(self, digests: Sequence[bytes]) -> None:
        for digest in digests:
            lock, bucket = self._shards[digest[0] & 63]
            with lock:
                bucket.pop(digest, None)


class _ThreadArena:
    """Mutable per-thread buffer of small objects awaiting pack sealing."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.entries: dict[bytes, PackInputEntry] = {}
        self.payload_bytes = 0


class RecipeStream:
    """Seekable virtual binary stream over an `SRR1` `Recipe` tree."""

    def __init__(
        self,
        engine: ObjectEngine,
        recipe: Recipe,
        *,
        grant: Grant | None = None,
    ) -> None:
        self._engine = engine
        self._recipe = recipe
        self._grant = grant
        self._pos = 0
        self._ends: list[int] = []
        running = 0
        for seg in recipe.segments:
            running += seg.span_len
            self._ends.append(running)
        self._total = running

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR:
            target = self._pos + offset
        elif whence == io.SEEK_END:
            target = self._total + offset
        else:
            raise ValueError(f"invalid whence {whence!r}")
        if target < 0:
            raise ValueError(f"negative seek position {target}")
        self._pos = target
        return self._pos

    def _read_slice(self, start: int, count: int) -> bytes:
        if start >= self._total or count == 0:
            return b""
        remaining = min(count, self._total - start)
        out = bytearray()
        cursor = start
        idx = bisect.bisect_right(self._ends, cursor)
        while remaining > 0 and idx < len(self._recipe.segments):
            seg = self._recipe.segments[idx]
            seg_start = 0 if idx == 0 else self._ends[idx - 1]
            rel = cursor - seg_start
            take = min(remaining, seg.span_len - rel)
            if isinstance(seg, HoleSeg):
                out.extend(b"\x00" * take)
            elif isinstance(seg, LiteralSeg):
                out.extend(seg.data[rel : rel + take])
            elif isinstance(seg, ChunkSeg):
                blob = self._engine.get(seg.digest, grant=self._grant)
                out.extend(blob[rel : rel + take])
            elif isinstance(seg, SliceSeg):
                blob = self._engine.get(seg.digest, grant=self._grant)
                s_off = seg.offset + rel
                out.extend(blob[s_off : s_off + take])
            else:
                assert isinstance(seg, SpanSeg)
                child = Recipe.decode(self._engine.get(seg.digest, grant=self._grant))
                sub = RecipeStream(self._engine, child, grant=self._grant)
                out.extend(sub._read_slice(rel, take))
            cursor += take
            remaining -= take
            idx += 1
        return bytes(out)

    def read(self, size: int = -1) -> bytes:
        count = max(0, self._total - self._pos) if size is None or size < 0 else size
        chunk = self._read_slice(self._pos, count)
        self._pos += len(chunk)
        return chunk

    def readinto(self, buffer: bytearray | memoryview[int], /) -> int:
        view = memoryview(buffer).cast("B")
        data = self.read(len(view))
        view[: len(data)] = data
        return len(data)

    def close(self) -> None:
        pass

    def __enter__(self) -> RecipeStream:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


class ObjectEngine:
    """Multithreaded content-addressed object engine."""

    def __init__(
        self,
        root: Path,
        manifest: Manifest,
        *,
        policy: StoragePolicy = _DEFAULT_POLICY,
        sources: Sequence[TierBackend] = (),
        durability: DurabilityMode | None = None,
    ) -> None:
        self.root = root
        self.manifest = manifest
        self.policy = policy
        self.durability: DurabilityMode = (
            durability
            if durability is not None
            else policy.default_namespace.durability
        )
        self.sources: tuple[TierBackend, ...] = tuple(sources)
        self._local = LocalTierBackend(root, durability=self.durability)
        self._pack_dir = root / "objects" / "pack"
        self._index_dir = root / "index"
        self._writers_dir = self._index_dir / "writers"
        self._outboards_dir = self._index_dir / "outboards"
        self._extracted_dir = self._index_dir / "extracted"
        self._midx_path = self._index_dir / "midx"
        self._vlog_path = self._index_dir / "verified.log"
        self._unsealed = _UnsealedTable()
        self._arenas_lock = threading.Lock()
        self._arenas: list[_ThreadArena] = []
        self._tls = threading.local()
        self._vlog_lock = threading.Lock()
        self._seal_lock = TokenLock(
            self._index_dir / "seal.lock",
            timeout=10.0,
            stale_ns=300_000_000_000,
            thread_lock=threading.Lock(),
            label="seal lock",
        )
        self._midx_lock = threading.Lock()
        self._midx: MultiPackIndex | None = None
        self._midx_stamp: tuple[int, int, int] | None = None
        self._lease_lock = threading.Lock()
        self._lease_depth = 0
        self._active_lease: WriterLease | None = None
        self._active_lease_rel: str | None = None
        self._pack_fd_lock = threading.Lock()
        self._pack_idx_cache: dict[str, PackIndex] = {}
        self._pack_data_cache: dict[str, bytes] = {}
        self._source_idx_lock = threading.Lock()
        self._source_idx_cache: dict[
            int, list[tuple[str, PackIndex, tuple[int, ...]]]
        ] = {}
        self._source_pack_map: dict[
            tuple[int, str], tuple[str, PackIndex, tuple[int, ...]]
        ] = {}
        self._source_pack_sizes: dict[tuple[int, str], int] = {}
        self._check_self_sources()
        self._load_midx_if_present()

    @classmethod
    def create(
        cls,
        root: Path,
        *,
        algorithm: AlgorithmName = "sha256",
        profile: ProfileName | None = None,
        policy: StoragePolicy = _DEFAULT_POLICY,
        sources: Sequence[TierBackend] = (),
        durability: DurabilityMode | None = None,
    ) -> ObjectEngine:
        """Create a new strongroom object store at *root*."""
        root.mkdir(parents=True, exist_ok=True)
        manifest_path = root / MANIFEST_NAME
        if manifest_path.exists():
            raise ManifestError(f"store already exists at {root}")
        manifest = Manifest(
            algorithm=algorithm,
            layout=LAYOUT_VERSION,
            store_id=secrets.token_bytes(16),
            profile=profile,
        )
        (root / "objects" / "pack").mkdir(parents=True, exist_ok=True)
        (root / "refs").mkdir(parents=True, exist_ok=True)
        (root / "index" / "writers").mkdir(parents=True, exist_ok=True)
        backend = LocalTierBackend(
            root,
            durability=durability
            if durability is not None
            else policy.default_namespace.durability,
        )
        backend.put(MANIFEST_NAME, manifest.encode())
        return cls(
            root,
            manifest,
            policy=policy,
            sources=sources,
            durability=durability,
        )

    @classmethod
    def open(
        cls,
        root: Path,
        *,
        policy: StoragePolicy = _DEFAULT_POLICY,
        sources: Sequence[TierBackend] = (),
        durability: DurabilityMode | None = None,
    ) -> ObjectEngine:
        """Open an existing strongroom object store at *root*."""
        manifest_path = root / MANIFEST_NAME
        if not manifest_path.is_file():
            raise ManifestError(f"no {MANIFEST_NAME} in {root}")
        try:
            manifest = Manifest.decode(manifest_path.read_bytes())
        except FormatError as error:
            raise ManifestError(str(error)) from None
        engine = cls(
            root,
            manifest,
            policy=policy,
            sources=sources,
            durability=durability,
        )
        if engine._midx is None:
            needs_rebuild = engine._midx_path.is_file()
            if not needs_rebuild and engine._vlog_path.is_file():
                try:
                    vlog_raw = read_bytes_retry(engine._vlog_path)
                except FileNotFoundError:
                    vlog_raw = b""
                if vlog_raw and not decode_verified_log(vlog_raw):
                    needs_rebuild = True
            if needs_rebuild:
                engine.rebuild_index()
        return engine

    def _check_self_sources(self) -> None:
        for source in self.sources:
            try:
                raw = source.get(MANIFEST_NAME)
            except (MissingObject, Unreachable, PolicyDenied):
                continue
            remote = Manifest.decode(raw)
            if remote.store_id == self.manifest.store_id:
                raise ManifestError("refusing to configure store as its own source")

    def _load_midx_if_present(self) -> None:
        try:
            info = self._midx_path.stat()
        except FileNotFoundError:
            return
        stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
        with self._midx_lock:
            if stamp == self._midx_stamp and self._midx is not None:
                return
            try:
                raw = read_bytes_retry(self._midx_path)
                info = self._midx_path.stat()
            except FileNotFoundError:
                return
            try:
                decoded = decode_midx(raw, algorithm=self.manifest.algorithm)
            except FormatError:
                return
            active_packs = set(decoded.pack_names)
            with self._pack_fd_lock:
                for cached_name in list(self._pack_data_cache):
                    if cached_name not in active_packs:
                        self._pack_data_cache.pop(cached_name, None)
                        self._pack_idx_cache.pop(cached_name, None)
            self._midx = decoded
            self._midx_stamp = (info.st_ino, info.st_mtime_ns, info.st_size)

    def _loose_key(self, digest: bytes) -> str:
        hex_d = digest.hex()
        return f"objects/{self.manifest.algorithm}/{hex_d[:2]}/{hex_d[2:]}"

    def _tombstone_key(self, digest: bytes) -> str:
        return f"{self._loose_key(digest)}.tombstone"

    def _tombstone_path(self, digest: bytes) -> Path:
        return self.root / Path(*self._tombstone_key(digest).split("/"))

    def _loose_path(self, digest: bytes) -> Path:
        return self.root / Path(*self._loose_key(digest).split("/"))

    def _is_erased(self, digest: bytes) -> bool:
        return self._tombstone_path(digest).is_file()

    def _digest_of(self, data: bytes) -> bytes:
        return compute_digest_bytes(data, self.manifest.algorithm)

    def _thread_arena(self) -> _ThreadArena:
        arena: _ThreadArena | None = getattr(self._tls, "arena", None)
        if arena is None:
            arena = _ThreadArena()
            self._tls.arena = arena
            with self._arenas_lock:
                self._arenas.append(arena)
        return arena

    @contextmanager
    def writer_lease(
        self, *, proc_start: int | None = None
    ) -> Generator[WriterLease, None, None]:
        """Register a re-entrant active writer epoch lease under `index/writers/`."""
        with self._lease_lock:
            if self._lease_depth == 0:
                self._writers_dir.mkdir(parents=True, exist_ok=True)
                writer_id = uuid.uuid4().hex
                lease = WriterLease(
                    writer_id=writer_id,
                    pid=os.getpid(),
                    epoch_ns=time.time_ns(),
                    token=secrets.token_hex(8),
                    proc_start=proc_start,
                )
                rel = f"index/writers/{writer_id}.cbor"
                self._local.put(rel, lease.encode())
                self._active_lease = lease
                self._active_lease_rel = rel
            else:
                assert self._active_lease is not None
                lease = self._active_lease
            self._lease_depth += 1
        try:
            yield lease
        finally:
            rel_to_delete: str | None = None
            with self._lease_lock:
                self._lease_depth -= 1
                if self._lease_depth == 0:
                    rel_to_delete = self._active_lease_rel
                    self._active_lease = None
                    self._active_lease_rel = None
            if rel_to_delete is not None:
                self._local.delete(rel_to_delete)

    def _append_verified_log_locked(
        self, digest: bytes, size: int, kind_hint: int = 0
    ) -> None:
        self._index_dir.mkdir(parents=True, exist_ok=True)
        record = encode_verified_log_entry(digest, size, kind_hint)
        with self._vlog_lock:
            fd = -1
            for attempt in range(_WIN_RETRY_ATTEMPTS):
                try:
                    fd = os.open(
                        self._vlog_path,
                        os.O_WRONLY | os.O_CREAT | os.O_APPEND | _O_BINARY,
                        0o644,
                    )
                    break
                except PermissionError:
                    if attempt + 1 >= _WIN_RETRY_ATTEMPTS:
                        raise
                    _sleep_fn(_retry_delay(attempt))
            try:
                os.write(fd, record)
                durable_sync_fd(fd, self.durability)
            finally:
                os.close(fd)

    def _append_verified_log(
        self, digest: bytes, size: int, kind_hint: int = 0
    ) -> None:
        with self._seal_lock:
            self._append_verified_log_locked(digest, size, kind_hint)

    def _file_matches_digest(self, path: Path, digest: bytes, chunk_size: int) -> bool:
        hasher = ALGORITHMS[self.manifest.algorithm].constructor(b"")
        with path.open("rb") as fh:
            while chunk := fh.read(chunk_size):
                hasher.update(chunk)
        return hasher.hexdigest() == digest.hex()

    def _write_loose(self, digest: bytes, data: bytes, kind_hint: int = 0) -> None:
        loose_key = self._loose_key(digest)
        if not self._local.put(loose_key, data, if_none_match=True):
            loose_path = self._loose_path(digest)
            if (
                not loose_path.is_file()
                or self._digest_of(read_bytes_retry(loose_path)) != digest
            ):
                self._local.put(loose_key, data, if_none_match=False)
        if self.manifest.algorithm == "blake3":
            _root, outboard = build_bao_outboard(data)
            self._local.put(
                f"index/outboards/{digest.hex()}.bao",
                outboard,
                if_none_match=True,
            )
        self._append_verified_log(digest, len(data), kind_hint)

    def put(
        self,
        data: bytes,
        *,
        expected: bytes | None = None,
        kind_hint: int = 0,
    ) -> bytes:
        """Store *data*, packing small objects into thread-local arenas."""
        digest = self._digest_of(data)
        if expected is not None and digest != expected:
            raise IntegrityError("put bytes do not match expected digest")
        if self._is_erased(digest):
            raise ErasedObject(f"object {digest.hex()} is erased")
        resolved_hint = detect_kind_hint(data) if kind_hint == 0 else kind_hint
        if len(data) > self.policy.pack_threshold:
            with self.writer_lease():
                self._write_loose(digest, data, resolved_hint)
            return digest
        encoding, payload = compress_with_bypass(
            data,
            level=self.policy.zstd_level,
            min_savings_pct=self.policy.min_savings_pct,
        )
        entry = PackInputEntry(
            digest=digest,
            payload=payload,
            plain_size=len(data),
            kind_hint=resolved_hint,
            encoding=encoding,
        )
        arena = self._thread_arena()
        should_seal = False
        with arena.lock:
            if digest not in arena.entries:
                arena.entries[digest] = entry
                arena.payload_bytes += len(payload)
                should_seal = arena.payload_bytes >= self.policy.pack_target
        self._unsealed.put(digest, data)
        if should_seal:
            self.seal()
        return digest

    def put_stream(
        self,
        stream: IO[bytes],
        *,
        expected: bytes | None = None,
        kind_hint: int = 0,
        chunk_size: int = STREAM_CHUNK_SIZE,
    ) -> tuple[bytes, int, bool]:
        """Stream *stream* into the store in bounded chunks.

        Returns `(digest, total_size, fresh)`. Payloads at or below
        `policy.pack_threshold` are delegated to `put()` (zero extra temp file
        I/O); larger payloads stream straight to a staged loose file while
        incrementally hashing and building any BLAKE3 Bao outboard.
        """
        if type(chunk_size) is not int or chunk_size < 1:
            raise FormatError(
                f"stream chunk_size must be a positive integer, got {chunk_size!r}",
                code="invalid_chunk_size",
            )
        limit = self.policy.pack_threshold + 1
        head = bytearray()
        while len(head) < limit:
            piece = stream.read(min(chunk_size, limit - len(head)))
            if not piece:
                break
            head.extend(piece)
        if len(head) <= self.policy.pack_threshold:
            data = bytes(head)
            digest = self._digest_of(data)
            already = self.stat(digest).location in ("unsealed", "packed", "loose")
            self.put(data, expected=expected, kind_hint=kind_hint)
            return (digest, len(data), not already)

        resolved_hint = (
            detect_kind_hint(bytes(head[:6])) if kind_hint == 0 else kind_hint
        )
        sha_hasher = hashlib.sha256() if self.manifest.algorithm == "sha256" else None
        b3_state = (
            Blake3OutboardState() if self.manifest.algorithm == "blake3" else None
        )
        stage_dir = self.root / "objects" / self.manifest.algorithm
        stage_dir.mkdir(parents=True, exist_ok=True)
        stage_path = stage_dir / f".stage-{uuid.uuid4().hex}.part"

        def _write_all(fd: int, buf: bytes | bytearray | memoryview) -> None:
            view = memoryview(buf)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])

        with self.writer_lease():
            total_size = 0
            fd = os.open(
                stage_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY, 0o644
            )
            try:
                try:
                    if sha_hasher is not None:
                        sha_hasher.update(head)
                    else:
                        assert b3_state is not None
                        b3_state.update(head)
                    _write_all(fd, head)
                    total_size += len(head)
                    head.clear()
                    while True:
                        buf = stream.read(chunk_size)
                        if not buf:
                            break
                        if sha_hasher is not None:
                            sha_hasher.update(buf)
                        else:
                            assert b3_state is not None
                            b3_state.update(buf)
                        _write_all(fd, buf)
                        total_size += len(buf)
                    durable_sync_fd(fd, self.durability)
                finally:
                    os.close(fd)

                if sha_hasher is not None:
                    digest = sha_hasher.digest()
                    outboard: bytes | None = None
                else:
                    assert b3_state is not None
                    digest, outboard = b3_state.finalize()

                if expected is not None and digest != expected:
                    raise IntegrityError(
                        f"put_stream bytes digest {digest.hex()} does not match"
                        f" expected {expected.hex()}"
                    )
                if self._is_erased(digest):
                    raise ErasedObject(f"object {digest.hex()} is erased")
                loose_key = self._loose_key(digest)
                loose_path = self._loose_path(digest)
                already = self.stat(digest).location in ("unsealed", "packed", "loose")
                replace_corrupt = loose_path.is_file() and (
                    loose_path.stat().st_size != total_size
                    or not self._file_matches_digest(loose_path, digest, chunk_size)
                )
                self._local.place_file(
                    stage_path, loose_key, if_none_match=not replace_corrupt
                )
            except BaseException:
                unlink_atomic(stage_path, missing_ok=True)
                raise
            if outboard is not None:
                self._local.put(
                    f"index/outboards/{digest.hex()}.bao",
                    outboard,
                    if_none_match=True,
                )
            self._append_verified_log(digest, total_size, resolved_hint)
            return (digest, total_size, not already)

    def put_many(
        self,
        items: Sequence[tuple[bytes, bytes | None]],
        *,
        kind_hint: int = 0,
    ) -> list[bytes]:
        """Store a batch of `(data, expected_digest_or_none)` items."""
        results: list[bytes] = []
        with self.writer_lease():
            for data, expected in items:
                digest = self._digest_of(data)
                if expected is not None and digest != expected:
                    raise IntegrityError("put_many bytes do not match expected digest")
                if self._is_erased(digest):
                    raise ErasedObject(f"object {digest.hex()} is erased")
                resolved_hint = detect_kind_hint(data) if kind_hint == 0 else kind_hint
                if len(data) > self.policy.pack_threshold:
                    self._write_loose(digest, data, resolved_hint)
                else:
                    encoding, payload = compress_with_bypass(
                        data,
                        level=self.policy.zstd_level,
                        min_savings_pct=self.policy.min_savings_pct,
                    )
                    entry = PackInputEntry(
                        digest=digest,
                        payload=payload,
                        plain_size=len(data),
                        kind_hint=resolved_hint,
                        encoding=encoding,
                    )
                    arena = self._thread_arena()
                    with arena.lock:
                        if digest not in arena.entries:
                            arena.entries[digest] = entry
                            arena.payload_bytes += len(payload)
                    self._unsealed.put(digest, data)
                results.append(digest)
        return results

    def _collect_dirty_entries(self) -> list[PackInputEntry]:
        merged: dict[bytes, PackInputEntry] = {}
        with self._arenas_lock:
            arenas = list(self._arenas)
        for arena in arenas:
            with arena.lock:
                for digest, entry in arena.entries.items():
                    merged.setdefault(digest, entry)
                arena.entries.clear()
                arena.payload_bytes = 0
        return list(merged.values())

    def _has_dirty_entries(self) -> bool:
        with self._arenas_lock:
            arenas = list(self._arenas)
        for arena in arenas:
            with arena.lock:
                if arena.entries:
                    return True
        return False

    def seal(self) -> list[str]:
        """Seal all dirty thread-local arenas into immutable pack/idx pairs."""
        if (
            not self._has_dirty_entries()
            and not self._vlog_path.is_file()
            and self._midx_path.is_file()
        ):
            self._load_midx_if_present()
            return []
        with self._seal_lock:
            entries = self._collect_dirty_entries()
            written_packs: list[str] = []
            if entries:
                with self.writer_lease():
                    pack_bytes, idx_bytes, pack_digest = build_pack_and_idx(
                        entries, algorithm=self.manifest.algorithm
                    )
                    pack_name = f"{pack_digest.hex()}.pack"
                    idx_name = f"{pack_digest.hex()}.idx"
                    self._pack_dir.mkdir(parents=True, exist_ok=True)
                    self._local.put(
                        f"objects/pack/{pack_name}", pack_bytes, if_none_match=True
                    )
                    self._local.put(
                        f"objects/pack/{idx_name}", idx_bytes, if_none_match=True
                    )
                    written_packs.append(pack_name)
                    self._rebuild_midx_locked()
                    self._unsealed.remove_many([e.digest for e in entries])
            elif self._vlog_path.is_file() or not self._midx_path.is_file():
                self._rebuild_midx_locked()
            else:
                self._load_midx_if_present()
            return written_packs

    def _rebuild_midx_locked(
        self, *, exclude_packs: Collection[str] = ()
    ) -> MultiPackIndex:
        self._load_midx_if_present()
        excluded = set(exclude_packs)
        pack_names: list[str] = []
        records_by_digest: dict[bytes, MidxRecord] = {}
        if self._pack_dir.exists():
            pack_files = [
                p
                for p in sorted(self._pack_dir.glob("*.pack"))
                if p.name not in excluded
            ]
            for pack_id, pack_path in enumerate(pack_files, start=1):
                idx_path = pack_path.with_suffix(".idx")
                pack_raw = pack_path.read_bytes()
                if idx_path.is_file():
                    idx = decode_idx(
                        idx_path.read_bytes(), algorithm=self.manifest.algorithm
                    )
                else:
                    idx_bytes = rebuild_idx_from_pack(
                        pack_raw, algorithm=self.manifest.algorithm
                    )
                    self._local.put(
                        f"objects/pack/{idx_path.name}",
                        idx_bytes,
                        if_none_match=True,
                    )
                    idx = decode_idx(idx_bytes, algorithm=self.manifest.algorithm)
                pack_names.append(pack_path.name)
                for digest, row in zip(idx.digests, idx.rows, strict=True):
                    offset, plain_size, _crc, _enc, _flags = row
                    records_by_digest[digest] = MidxRecord(
                        digest=digest,
                        pack_id=pack_id,
                        offset_or_size=offset,
                        plain_size=plain_size,
                        kind_hint=pack_raw[offset],
                    )
        # Fold verified loose records from existing midx + verified.log.
        if self._midx is not None:
            for rec in self._midx.iter_entries():
                if (
                    rec.pack_id == LOOSE_PACK_ID
                    and rec.digest not in records_by_digest
                    and self._loose_path(rec.digest).is_file()
                ):
                    records_by_digest[rec.digest] = rec
        if self._vlog_path.is_file():
            try:
                vlog_raw = read_bytes_retry(self._vlog_path)
            except FileNotFoundError:
                vlog_raw = b""
            for digest, size, kind_hint in decode_verified_log(vlog_raw):
                if (
                    digest not in records_by_digest
                    and self._loose_path(digest).is_file()
                ):
                    records_by_digest[digest] = MidxRecord(
                        digest=digest,
                        pack_id=LOOSE_PACK_ID,
                        offset_or_size=size,
                        plain_size=size,
                        kind_hint=kind_hint,
                    )
        midx_bytes = build_midx(
            pack_names,
            list(records_by_digest.values()),
            algorithm=self.manifest.algorithm,
        )
        self._index_dir.mkdir(parents=True, exist_ok=True)
        decoded = decode_midx(midx_bytes, algorithm=self.manifest.algorithm)
        with self._midx_lock:
            self._local.put("index/midx", midx_bytes)
            self._midx = decoded
            try:
                info = self._midx_path.stat()
                self._midx_stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
            except FileNotFoundError:
                self._midx_stamp = None
        unlink_atomic(self._vlog_path, missing_ok=True)
        return decoded

    def rebuild_index(self) -> MultiPackIndex:
        """Rebuild `index/midx` from scratch by scanning `objects/`."""
        with self._seal_lock:
            with self._midx_lock:
                self._midx = None
            alg_dir = self.root / "objects" / self.manifest.algorithm
            if alg_dir.exists():
                for path in sorted(alg_dir.rglob("*"), key=lambda p: p.as_posix()):
                    if (
                        not path.is_file()
                        or _is_staged_or_hidden(path.name)
                        or path.name.endswith(".tombstone")
                    ):
                        continue
                    try:
                        data = read_bytes_retry(path)
                    except FileNotFoundError:
                        continue
                    digest = self._digest_of(data)
                    if digest.hex() != path.parent.name + path.name:
                        raise IntegrityError(f"loose object {path} digest mismatch")
                    self._append_verified_log_locked(
                        digest, len(data), detect_kind_hint(data)
                    )
            return self._rebuild_midx_locked()

    def _read_from_pack(self, pack_name: str, offset: int, digest: bytes) -> bytes:
        with self._pack_fd_lock:
            cached_data = self._pack_data_cache.get(pack_name)
            cached_idx = self._pack_idx_cache.get(pack_name)
            if cached_data is None or cached_idx is None:
                pack_path = self._pack_dir / pack_name
                idx_path = pack_path.with_suffix(".idx")
                cached_data = pack_path.read_bytes()
                cached_idx = decode_idx(
                    idx_path.read_bytes(), algorithm=self.manifest.algorithm
                )
                self._pack_data_cache[pack_name] = cached_data
                self._pack_idx_cache[pack_name] = cached_idx
        return pack_read_entry(
            cached_data,
            offset,
            expected_digest=digest,
            idx=cached_idx,
            algorithm=self.manifest.algorithm,
        )

    def _close_pack_cache(self, pack_name: str) -> None:
        with self._pack_fd_lock:
            self._pack_data_cache.pop(pack_name, None)
            self._pack_idx_cache.pop(pack_name, None)

    def stat(self, digest: bytes) -> ObjectStat:
        """Inspect object presence and location without reading payload bytes."""
        if self._is_erased(digest):
            return ObjectStat(digest=digest, size=0, location="erased")
        unsealed = self._unsealed.get(digest)
        if unsealed is not None:
            return ObjectStat(digest=digest, size=len(unsealed), location="unsealed")
        self._load_midx_if_present()
        with self._midx_lock:
            midx = self._midx
        if midx is not None:
            rec = midx.lookup(digest)
            if rec is not None:
                if rec.pack_id == LOOSE_PACK_ID:
                    if self._loose_path(digest).is_file():
                        return ObjectStat(
                            digest=digest, size=rec.plain_size, location="loose"
                        )
                    return ObjectStat(digest=digest, size=0, location="absent")
                return ObjectStat(
                    digest=digest,
                    size=rec.plain_size,
                    location="packed",
                    pack_name=midx.pack_names[rec.pack_id - 1],
                )
        loose = self._loose_path(digest)
        if loose.is_file():
            return ObjectStat(
                digest=digest, size=loose.stat().st_size, location="loose"
            )
        return ObjectStat(digest=digest, size=0, location="absent")

    def stat_many(self, digests: Sequence[bytes]) -> list[ObjectStat]:
        return [self.stat(d) for d in digests]

    def build_listing(self, *, include_pack_sizes: bool = False) -> TierListing:
        """Build a deterministic `TierListing` of sealed packs and loose objects."""
        self.seal()
        packs: list[str] = []
        pack_sizes: dict[str, int] = {}
        if self._pack_dir.exists():
            pack_files = sorted(self._pack_dir.glob("*.pack"))
            packs = [p.name for p in pack_files]
            if include_pack_sizes:
                pack_sizes = {p.name: p.stat().st_size for p in pack_files}
        loose: list[bytes] = []
        alg_dir = self.root / "objects" / self.manifest.algorithm
        if alg_dir.exists():
            for path in alg_dir.rglob("*"):
                if (
                    not path.is_file()
                    or _is_staged_or_hidden(path.name)
                    or path.name.endswith(".tombstone")
                ):
                    continue
                hex_name = path.parent.name + path.name
                if len(hex_name) == DIGEST_SIZE * 2:
                    loose.append(bytes.fromhex(hex_name))
        return TierListing(
            store_id=self.manifest.store_id,
            packs=tuple(packs),
            loose=tuple(sorted(set(loose))),
            pack_sizes=pack_sizes,
        )

    def write_listing(
        self, key: str = "listing.cbor", *, include_pack_sizes: bool = False
    ) -> Path:
        """Write `listing.cbor` atomically at the store root."""
        data = self.build_listing(include_pack_sizes=include_pack_sizes).encode()
        self._local.put(key, data)
        return self.root / key

    def _remote_pack_size(
        self, source: TierBackend, pack_key: str, *, grant: Grant | None = None
    ) -> int:
        cache_key = (id(source), pack_key)
        with self._source_idx_lock:
            cached = self._source_pack_sizes.get(cache_key)
        if cached is not None:
            return cached
        size = source.head(pack_key, grant=grant).size
        with self._source_idx_lock:
            self._source_pack_sizes[cache_key] = size
        return size

    def _source_packs(
        self,
        source: TierBackend,
        *,
        grant: Grant | None = None,
        refresh: bool = False,
    ) -> list[tuple[str, PackIndex, tuple[int, ...]]]:
        sid = id(source)
        if not refresh:
            with self._source_idx_lock:
                cached = self._source_idx_cache.get(sid)
            if cached is not None:
                return cached
        pack_names: list[str] = []
        if source.capabilities.list_prefix:
            try:
                listed = source.list("objects/pack/", grant=grant)
            except PolicyDenied:
                raise
            except (MissingObject, Unreachable):
                listed = []
            pack_names = sorted(
                meta.key.rsplit("/", 1)[-1]
                for meta in listed
                if meta.key.endswith(".pack")
            )
        else:
            try:
                raw_listing = source.get("listing.cbor", grant=grant)
            except PolicyDenied:
                raise
            except (MissingObject, Unreachable):
                raw_listing = b""
            if raw_listing:
                listing = TierListing.decode(raw_listing)
                pack_names = list(listing.packs)
                if listing.pack_sizes:
                    with self._source_idx_lock:
                        for name, size in listing.pack_sizes.items():
                            self._source_pack_sizes[(sid, f"objects/pack/{name}")] = (
                                size
                            )
        with self._source_idx_lock:
            missing_names = [
                name for name in pack_names if (sid, name) not in self._source_pack_map
            ]

        def _load_idx(
            name: str,
        ) -> tuple[str, tuple[str, PackIndex, tuple[int, ...]]] | None:
            pack_key = f"objects/pack/{name}"
            idx_key = f"objects/pack/{name.removesuffix('.pack')}.idx"
            try:
                idx_raw = source.get(idx_key, grant=grant)
            except PolicyDenied:
                raise
            except (MissingObject, Unreachable):
                return None
            idx = decode_idx(idx_raw, algorithm=self.manifest.algorithm)
            offsets = tuple(sorted(row[0] for row in idx.rows))
            return (name, (pack_key, idx, offsets))

        if not source.capabilities.list_prefix and len(missing_names) > 1:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(8, len(missing_names))
            ) as pool:
                loaded = list(pool.map(_load_idx, missing_names))
        else:
            loaded = [_load_idx(name) for name in missing_names]

        with self._source_idx_lock:
            for item in loaded:
                if item is not None:
                    name, entry = item
                    self._source_pack_map[(sid, name)] = entry
            entries = [
                self._source_pack_map[(sid, name)]
                for name in pack_names
                if (sid, name) in self._source_pack_map
            ]
            self._source_idx_cache[sid] = entries
        return entries

    def _read_remote_pack_entry(
        self,
        source: TierBackend,
        pack_key: str,
        idx: PackIndex,
        sorted_offsets: tuple[int, ...],
        digest: bytes,
        *,
        grant: Grant | None = None,
    ) -> bytes | None:
        row = idx.lookup(digest)
        if row is None:
            return None
        pos = bisect.bisect_left(sorted_offsets, row.offset)
        end = (
            sorted_offsets[pos + 1]
            if pos + 1 < len(sorted_offsets)
            else self._remote_pack_size(source, pack_key, grant=grant) - DIGEST_SIZE
        )
        length = end - row.offset
        if length < 20:
            raise FormatError(
                f"truncated remote pack entry in {pack_key}"
                f" (length {length} < 20 bytes)",
                code="truncated",
            )
        raw = source.get_range(pack_key, row.offset, length, grant=grant)
        _kind_hint, encoding, plain_size, ref_digest, cursor, payload_len = (
            decode_pack_entry_header(raw, 0)
        )
        if encoding != row.encoding or plain_size != row.plain_size:
            raise FormatError(
                f"remote pack entry header mismatch in {pack_key}",
                code="invalid_format",
            )
        payload = raw[cursor : cursor + payload_len]
        if len(payload) != payload_len or crc32c(payload) != row.crc32c:
            raise IntegrityError(f"remote pack entry CRC mismatch in {pack_key}")
        if encoding == ENCODING_PLAIN:
            plain = payload
        elif encoding == ENCODING_ZSTD:
            plain = decompress_zstd(payload)
        else:
            if ref_digest is None:
                raise FormatError(
                    f"missing ref_digest for encoded entry in {pack_key}",
                    code="missing_ref_target",
                )
            ref_bytes = self._read_remote_pack_entry(
                source,
                pack_key,
                idx,
                sorted_offsets,
                ref_digest,
                grant=grant,
            )
            if ref_bytes is None:
                raise FormatError(
                    f"missing ref_digest target in {pack_key}",
                    code="missing_ref_target",
                )
            if encoding == ENCODING_ZSTD_DICT:
                plain = decompress_zstd_dict(payload, ref_bytes)
            else:
                plain = decompress_zstd_delta(payload, ref_bytes)
        if len(plain) != row.plain_size or self._digest_of(plain) != digest:
            raise IntegrityError(
                f"remote packed object {digest.hex()} failed digest check"
            )
        return plain

    def _fetch_from_sources(
        self, digest: bytes, *, grant: Grant | None = None
    ) -> bytes:
        key = self._loose_key(digest)
        last_corruption: IntegrityError | None = None

        def _search_packs(source: TierBackend, *, refresh: bool) -> bytes | None:
            nonlocal last_corruption
            try:
                for pack_key, idx, offsets in self._source_packs(
                    source, grant=grant, refresh=refresh
                ):
                    packed = self._read_remote_pack_entry(
                        source,
                        pack_key,
                        idx,
                        offsets,
                        digest,
                        grant=grant,
                    )
                    if packed is not None:
                        return packed
            except PolicyDenied:
                raise
            except IntegrityError as exc:
                last_corruption = exc
            except (MissingObject, Unreachable):
                return None
            return None

        for source in self.sources:
            if source.capabilities.random_read:
                packed = _search_packs(source, refresh=False)
                if packed is not None:
                    self.put(packed, expected=digest)
                    return packed
            try:
                data = source.get(key, grant=grant)
            except PolicyDenied:
                raise
            except (MissingObject, Unreachable):
                data = None
            if data is not None:
                if self._digest_of(data) != digest:
                    last_corruption = IntegrityError(
                        f"source object {digest.hex()} failed digest verification"
                    )
                    continue
                self.put(data, expected=digest)
                return data
            if source.capabilities.random_read and source.capabilities.list_prefix:
                packed = _search_packs(source, refresh=True)
                if packed is not None:
                    self.put(packed, expected=digest)
                    return packed
        if last_corruption is not None:
            raise last_corruption
        raise MissingObject(f"object {digest.hex()} is absent")

    def get(self, digest: bytes, *, grant: Grant | None = None) -> bytes:
        """Read and verify object bytes for *digest*."""
        if self._is_erased(digest):
            raise ErasedObject(f"object {digest.hex()} is erased")
        unsealed = self._unsealed.get(digest)
        if unsealed is not None:
            return unsealed
        with self._midx_lock:
            midx = self._midx
        if midx is not None:
            rec = midx.lookup(digest)
            if rec is not None and rec.pack_id != LOOSE_PACK_ID:
                pack_name = midx.pack_names[rec.pack_id - 1]
                try:
                    return self._read_from_pack(pack_name, rec.offset_or_size, digest)
                except FileNotFoundError:
                    self._close_pack_cache(pack_name)
        loose = self._loose_path(digest)
        if loose.is_file():
            data = loose.read_bytes()
            if self._digest_of(data) != digest:
                raise IntegrityError(f"loose object {digest.hex()} failed digest check")
            return data
        # Reload index/midx once on miss so cross-process pack seals stay visible.
        self._load_midx_if_present()
        with self._midx_lock:
            refreshed = self._midx
        if refreshed is not None:
            rec = refreshed.lookup(digest)
            if rec is not None and rec.pack_id != LOOSE_PACK_ID:
                pack_name = refreshed.pack_names[rec.pack_id - 1]
                return self._read_from_pack(pack_name, rec.offset_or_size, digest)
        return self._fetch_from_sources(digest, grant=grant)

    def get_many(
        self, digests: Sequence[bytes], *, grant: Grant | None = None
    ) -> list[bytes]:
        return [self.get(d, grant=grant) for d in digests]

    def fetch_many(
        self, digests: Sequence[bytes], *, grant: Grant | None = None
    ) -> dict[bytes, bytes]:
        return {d: self.get(d, grant=grant) for d in digests}

    def open_stream(
        self,
        digest: bytes,
        *,
        follow_recipe: bool = True,
        max_unverified_remote_bytes: int = 64 * 1024 * 1024,
        on_fallback: Callable[[str], None] | None = None,
        grant: Grant | None = None,
    ) -> RecipeStream | io.BytesIO:
        """Open a seekable verified stream over a blob or `SRR1` `Recipe`."""
        info = self.stat(digest)
        if info.location == "erased":
            raise ErasedObject(f"object {digest.hex()} is erased")
        if info.location == "absent" and self.sources:
            key = self._loose_key(digest)
            for source in self.sources:
                try:
                    meta = source.head(key, grant=grant)
                except PolicyDenied:
                    raise
                except (MissingObject, Unreachable):
                    continue
                if meta.size > max_unverified_remote_bytes:
                    raise FormatError(
                        f"remote object {digest.hex()} ({meta.size} bytes) exceeds"
                        " unsliceable stream limit",
                        code="out_of_range",
                    )
                if on_fallback is not None:
                    on_fallback(
                        f"downloading remote object {digest.hex()} ({meta.size} bytes)"
                    )
                break
        data = self.get(digest, grant=grant)
        if follow_recipe and data.startswith(_RECIPE_PREFIX_MAGIC):
            recipe = Recipe.decode(data)
            return RecipeStream(self, recipe, grant=grant)
        return io.BytesIO(data)

    def erase(
        self,
        digest: bytes,
        *,
        by_kind: str,
        by_value: str,
        reason: str,
        at_ns: int | None = None,
    ) -> Tombstone:
        """Physically erase *digest* from loose storage, caches, and all local packs."""
        self.seal()
        if len(digest) != DIGEST_SIZE:
            raise FormatError(
                f"erase digest must be {DIGEST_SIZE} bytes, got {len(digest)}",
                code="invalid_digest",
            )
        stone = Tombstone(
            digest=digest,
            at_ns=time.time_ns() if at_ns is None else at_ns,
            by_kind=by_kind,
            by_value=by_value,
            reason=reason,
        )
        self._local.put(self._tombstone_key(digest), stone.encode())
        self._local.delete(self._loose_key(digest))
        unlink_atomic(self._outboards_dir / f"{digest.hex()}.bao", missing_ok=True)
        unlink_atomic(self._extracted_dir / digest.hex(), missing_ok=True)

        with self._seal_lock:
            superseded: set[str] = set()
            written: set[str] = set()
            if self._pack_dir.exists():
                for pack_path in sorted(self._pack_dir.glob("*.pack")):
                    idx_path = pack_path.with_suffix(".idx")
                    pack_data = pack_path.read_bytes()
                    idx = decode_idx(
                        idx_path.read_bytes(), algorithm=self.manifest.algorithm
                    )
                    if idx.lookup(digest) is None:
                        continue
                    survivors: list[PackInputEntry] = []
                    for row_digest, row in zip(idx.digests, idx.rows, strict=True):
                        if row_digest == digest:
                            continue
                        offset, plain_size, _crc, enc, _flags = row
                        plain = pack_read_entry(
                            pack_data,
                            offset,
                            expected_digest=row_digest,
                            idx=idx,
                            algorithm=self.manifest.algorithm,
                        )
                        if enc in (ENCODING_ZSTD_DICT, ENCODING_ZSTD_DELTA):
                            new_enc, new_payload = compress_with_bypass(
                                plain,
                                level=self.policy.zstd_level,
                                min_savings_pct=self.policy.min_savings_pct,
                            )
                        elif enc == ENCODING_ZSTD:
                            new_enc = ENCODING_ZSTD
                            new_payload = compress_zstd(
                                plain, level=self.policy.zstd_level
                            )
                        else:
                            new_enc = ENCODING_PLAIN
                            new_payload = plain
                        survivors.append(
                            PackInputEntry(
                                digest=row_digest,
                                payload=new_payload,
                                plain_size=plain_size,
                                kind_hint=pack_data[offset],
                                encoding=new_enc,
                            )
                        )
                    superseded.add(pack_path.name)
                    if survivors:
                        new_pack, new_idx, new_digest = build_pack_and_idx(
                            survivors, algorithm=self.manifest.algorithm
                        )
                        new_pack_name = f"{new_digest.hex()}.pack"
                        self._local.put(
                            f"objects/pack/{new_pack_name}",
                            new_pack,
                            if_none_match=True,
                        )
                        self._local.put(
                            f"objects/pack/{new_digest.hex()}.idx",
                            new_idx,
                            if_none_match=True,
                        )
                        written.add(new_pack_name)
            to_delete = superseded - written
            self._rebuild_midx_locked(exclude_packs=to_delete)
            for old_name in sorted(to_delete):
                self._close_pack_cache(old_name)
                old_pack = self._pack_dir / old_name
                unlink_atomic(old_pack, missing_ok=True)
                unlink_atomic(old_pack.with_suffix(".idx"), missing_ok=True)
        return stone

    def close(self) -> None:
        """Clear cached pack buffers and indexes."""
        with self._pack_fd_lock:
            self._pack_data_cache.clear()
            self._pack_idx_cache.clear()


def ingest_chunked_stream(
    engine: ObjectEngine,
    stream: IO[bytes],
    *,
    min_size: int = DEFAULT_FASTCDC_MIN,
    avg_size: int = DEFAULT_FASTCDC_AVG,
    max_size: int = DEFAULT_FASTCDC_MAX,
) -> tuple[bytes, Recipe]:
    """Stream *stream* through normalized FastCDC and persist an `SRR1` `Recipe`."""
    segments: list[ChunkSeg] = []
    total = 0
    with engine.writer_lease():
        for chunk in iter_fastcdc_stream(
            stream,
            min_size=min_size,
            avg_size=avg_size,
            max_size=max_size,
        ):
            chunk_digest = engine.put(chunk)
            segments.append(ChunkSeg(digest=chunk_digest, size=len(chunk)))
            total += len(chunk)
        if not segments:
            raise FormatError(
                "cannot build chunked SRR1 recipe from an empty stream",
                code="empty_recipe",
            )
        recipe = Recipe(total_size=total, segments=tuple(segments), chunker="fastcdc")
        recipe_digest = engine.put(recipe.encode())
    return (recipe_digest, recipe)
