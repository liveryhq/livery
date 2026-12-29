"""Wait-free MVCC namespaces, policies, token-verified locks, and group commit."""

from __future__ import annotations

import os
import secrets
import threading
import time
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Final

from livery.strongroom import cbor
from livery.strongroom._backends._local import (
    durable_sync_fd,
    read_bytes_retry,
    replace_atomic,
    unlink_atomic,
)
from livery.strongroom._errors import (
    FormatError,
    LockTimeout,
    NotFastForward,
    RefConflict,
    RefProtected,
    UnknownNamespace,
    WriteOnceRefused,
)
from livery.strongroom._formats._blake3 import DIGEST_SIZE
from livery.strongroom._formats._escape import validate_name
from livery.strongroom._formats._policy import DurabilityMode, NamespaceConfig
from livery.strongroom._formats._prolly import (
    SCHEMA_GENERIC,
    SCHEMA_REFS,
    validate_ref_key,
)
from livery.strongroom._formats._records import PrunedCut
from livery.strongroom._formats._version import Version
from livery.strongroom._objects import ObjectEngine
from livery.strongroom._prolly_map import (
    _MISSING,
    _MissingType,
    apply_mutations,
    build_from_sorted,
)
from livery.strongroom._prolly_map import (
    get as prolly_get,
)
from livery.strongroom._prolly_map import (
    merge as prolly_merge,
)
from livery.strongroom._prolly_map import (
    range_iter as prolly_range_iter,
)
from livery.strongroom._prolly_map import (
    stats as prolly_stats,
)
from livery.strongroom._store import _PID_ALIVE


class _UnsetType:
    """Sentinel distinguishing omitted `expected` from explicit `None`."""


_UNSET: Final = _UnsetType()


class _EngineBlockStore:
    """Adapter exposing `ObjectEngine` as a `ProllyMap` `BlockStore`."""

    def __init__(self, engine: ObjectEngine) -> None:
        self._engine = engine

    def put_node(self, data: bytes) -> bytes:
        return self._engine.put(data)

    def get_node(self, digest: bytes) -> bytes:
        return self._engine.get(digest)


_REF_META_ATTACHMENT: Final[str] = "ref_meta"
_O_BINARY: Final[int] = getattr(os, "O_BINARY", 0)


class _PendingCommit:
    """One caller request queued inside an in-process namespace `GroupCommit`."""

    def __init__(
        self,
        updates: Mapping[str, bytes | None],
        headers: Sequence[tuple[str, cbor.Value]],
        meta_updates: Mapping[str, cbor.Value | None] | None = None,
    ) -> None:
        self.updates = dict(updates)
        self.headers = tuple(headers)
        self.meta_updates = dict(meta_updates) if meta_updates is not None else {}
        self.done = threading.Event()
        self.error: BaseException | None = None
        self.result: bytes | None = None


class _GroupBatcher:
    """Coalesces concurrent in-process commits on one namespace into one flush."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.active = False
        self.queue: list[_PendingCommit] = []


class RefEngine:
    """Single-head MVCC ref manager with orthogonal namespace policies."""

    def __init__(
        self,
        engine: ObjectEngine,
        namespaces: Mapping[str, NamespaceConfig],
        *,
        lock_timeout: float = 5.0,
        stale_lock_ns: int = 30_000_000_000,
    ) -> None:
        self.engine = engine
        self._refs_dir = engine.root / "refs"
        self._pruned_dir = engine.root / "index" / "pruned"
        self._lock_timeout = lock_timeout
        self._stale_lock_ns = stale_lock_ns
        self._blocks = _EngineBlockStore(engine)
        self.namespaces: dict[str, NamespaceConfig] = {}
        self._batchers: dict[str, _GroupBatcher] = {}
        self._head_io_locks: dict[str, threading.Lock] = {}
        for name, cfg in namespaces.items():
            validate_name(name, profile="portable")
            self.namespaces[name] = cfg
            self._batchers[name] = _GroupBatcher()
            self._head_io_locks[name] = threading.Lock()

    def _config(self, namespace: str) -> NamespaceConfig:
        cfg = self.namespaces.get(namespace)
        if cfg is None:
            raise UnknownNamespace(f"unknown namespace {namespace!r}")
        return cfg

    def _head_path(self, namespace: str) -> Path:
        return self._refs_dir / namespace

    def _lock_path(self, namespace: str) -> Path:
        return self._refs_dir / f"{namespace}.lock"

    def head_version_digest(self, namespace: str) -> bytes | None:
        """Read the current head `SRV1` version digest wait-free."""
        self._config(namespace)
        path = self._head_path(namespace)
        try:
            with self._head_io_locks[namespace]:
                raw = read_bytes_retry(path)
        except FileNotFoundError:
            return None
        if len(raw) != DIGEST_SIZE:
            raise FormatError(
                f"refs/{namespace} holds {len(raw)} bytes,"
                f" expected {DIGEST_SIZE}-byte raw version digest"
            )
        return raw

    def head_version(self, namespace: str) -> Version | None:
        """Load the current head `SRV1` `Version` object wait-free."""
        digest = self.head_version_digest(namespace)
        if digest is None:
            return None
        return Version.decode(self.engine.get(digest))

    def _empty_tree(self) -> bytes:
        return build_from_sorted(self._blocks, [], schema_id=SCHEMA_REFS)

    def _read_value_from_tree(
        self, tree_digest: bytes, key: str
    ) -> bytes | list[bytes] | None:
        found, raw = prolly_get(self._blocks, tree_digest, key.encode("utf-8"))
        if not found:
            return None
        if type(raw) is bytes:
            return raw
        if type(raw) is list:
            return [item for item in raw if type(item) is bytes]
        raise FormatError(f"unexpected ref value for {key!r}")

    def get_ref_meta(self, namespace: str, key: str) -> cbor.Value | None:
        """Read the `ref_meta` entry for *key* in O(log N) from the head attachment."""
        validate_ref_key(key.encode("utf-8"))
        version = self.head_version(namespace)
        if version is None:
            return None
        meta_root = version.attachments.get(_REF_META_ATTACHMENT)
        if meta_root is None:
            return None
        found, raw = prolly_get(self._blocks, meta_root, key.encode("utf-8"))
        return raw if found else None

    def get_ref_raw(self, namespace: str, key: str) -> bytes | list[bytes] | None:
        """Read a ref target digest, conflict candidate list, or `None` wait-free."""
        validate_ref_key(key.encode("utf-8"))
        version = self.head_version(namespace)
        if version is None:
            return None
        return self._read_value_from_tree(version.tree, key)

    def get_ref(self, namespace: str, key: str) -> bytes | None:
        """Read a ref target digest wait-free; raise `RefConflict` if conflicted."""
        raw = self.get_ref_raw(namespace, key)
        if isinstance(raw, list):
            raise RefConflict(
                f"ref {namespace}/{key} has {len(raw)} conflict candidates"
            )
        return raw

    def list_refs(
        self, namespace: str, *, prefix: str = ""
    ) -> dict[str, bytes | list[bytes]]:
        """List all refs (optionally matching *prefix*) wait-free."""
        version = self.head_version(namespace)
        if version is None:
            return {}
        start = prefix.encode("utf-8") if prefix else None
        out: dict[str, bytes | list[bytes]] = {}
        for k_bytes, v_raw in prolly_range_iter(
            self._blocks, version.tree, start=start
        ):
            key = k_bytes.decode("utf-8")
            if prefix and not key.startswith(prefix):
                break
            if type(v_raw) is bytes:
                out[key] = v_raw
            elif type(v_raw) is list:
                out[key] = [item for item in v_raw if type(item) is bytes]
        return out

    @contextmanager
    def _head_lock(self, namespace: str) -> Generator[None, None, None]:
        """Acquire a token-verified temp+link cross-process lock on *namespace*."""
        self._refs_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self._lock_path(namespace)
        token = secrets.token_hex(16)
        payload = cbor.encode(
            {"pid": os.getpid(), "token": token, "at_ns": time.time_ns()}
        )
        deadline = time.monotonic() + self._lock_timeout
        acquired = False
        while True:
            tmp = self._refs_dir / f".{namespace}.{token}.lock.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY, 0o644)
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            try:
                os.link(tmp, lock_path)
                unlink_atomic(tmp, missing_ok=True)
                acquired = True
                break
            except FileExistsError:
                unlink_atomic(tmp, missing_ok=True)
            # Check holder liveness and staleness before breaking.
            try:
                raw = read_bytes_retry(lock_path)
                info = cbor.decode(raw)
                holder_pid = info.get("pid") if type(info) is dict else None
                at_ns = info.get("at_ns") if type(info) is dict else None
                dead = type(holder_pid) is int and not _PID_ALIVE(holder_pid)
                stale = (
                    type(at_ns) is int
                    and (time.time_ns() - at_ns) > self._stale_lock_ns
                )
                if (dead or stale) and read_bytes_retry(lock_path) == raw:
                    unlink_atomic(lock_path, missing_ok=True)
                    continue
            except (FileNotFoundError, cbor.CodecError):
                continue
            if time.monotonic() >= deadline:
                raise LockTimeout(f"timed out acquiring lock on refs/{namespace}")
            time.sleep(0.01)
        try:
            yield
        finally:
            if acquired:
                try:
                    raw = read_bytes_retry(lock_path)
                    info = cbor.decode(raw)
                    if type(info) is dict and info.get("token") == token:
                        unlink_atomic(lock_path, missing_ok=True)
                except (FileNotFoundError, cbor.CodecError):
                    pass

    def _write_head(
        self, namespace: str, version_digest: bytes, durability: DurabilityMode
    ) -> None:
        self._refs_dir.mkdir(parents=True, exist_ok=True)
        head = self._head_path(namespace)
        tmp = self._refs_dir / f".{namespace}.{secrets.token_hex(8)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY, 0o644)
        try:
            os.write(fd, version_digest)
            durable_sync_fd(fd, durability)
        finally:
            os.close(fd)
        with self._head_io_locks[namespace]:
            replace_atomic(tmp, head)

    def _is_ancestor(self, ancestor: bytes, candidate: bytes) -> bool:
        if ancestor == candidate:
            return True
        seen: set[bytes] = set()
        stack = [candidate]
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            try:
                ver = Version.decode(self.engine.get(cur))
            except FormatError:
                continue
            for parent in ver.parents:
                if parent == ancestor:
                    return True
                stack.append(parent)
        return False

    def _check_mutation_policy(
        self,
        namespace: str,
        cfg: NamespaceConfig,
        key: str,
        current: bytes | list[bytes] | None,
        target: bytes | None,
    ) -> None:
        if target is None:
            if current is None:
                return
            if cfg.mutation == "write-once":
                raise WriteOnceRefused(
                    f"write-once ref {namespace}/{key} cannot be deleted"
                )
            if cfg.mutation == "monotone":
                raise RefProtected(f"monotone ref {namespace}/{key} cannot be deleted")
            return
        if current is None:
            return
        if current == target:
            return
        if cfg.mutation == "write-once":
            raise WriteOnceRefused(
                f"write-once ref {namespace}/{key} already names a different digest"
            )
        if cfg.mutation == "monotone":
            if isinstance(current, list):
                raise RefConflict(f"ref {namespace}/{key} is conflicted")
            if not self._is_ancestor(current, target):
                raise NotFastForward(
                    f"monotone ref {namespace}/{key} does not descend"
                    " from current target"
                )

    def _record_window_cut(
        self, namespace: str, cfg: NamespaceConfig, head_digest: bytes
    ) -> None:
        assert cfg.history == "window" and cfg.history_window is not None
        steps = cfg.history_window
        cur = head_digest
        for _ in range(steps):
            ver = Version.decode(self.engine.get(cur))
            if not ver.parents:
                return
            cur = ver.parents[0]
        self._pruned_dir.mkdir(parents=True, exist_ok=True)
        cut = PrunedCut(
            version_digest=cur,
            namespace=namespace,
            pruned_at_ns=time.time_ns(),
        )
        cut_path = self._pruned_dir / f"{cur.hex()}.cbor"
        tmp = self._pruned_dir / f".{cur.hex()}.{secrets.token_hex(4)}.tmp"
        tmp.write_bytes(cut.encode())
        replace_atomic(tmp, cut_path)

    def _apply_under_lock(
        self,
        namespace: str,
        updates: Mapping[str, bytes | None],
        *,
        expected_map: Mapping[str, bytes | _UnsetType | None] | None = None,
        base_version: bytes | None = None,
        headers: Sequence[tuple[str, cbor.Value]] = (),
        meta_updates: Mapping[str, cbor.Value | None] | None = None,
        resolve_mode: bool = False,
    ) -> bytes:
        cfg = self._config(namespace)
        for key in updates:
            validate_ref_key(key.encode("utf-8"))
        with self._head_lock(namespace):
            cur_head_d = self.head_version_digest(namespace)
            cur_ver = (
                Version.decode(self.engine.get(cur_head_d))
                if cur_head_d is not None
                else None
            )
            cur_tree = cur_ver.tree if cur_ver is not None else self._empty_tree()

            # Strict expected CAS check when caller supplied explicit expectations.
            if expected_map is not None:
                for key, exp in expected_map.items():
                    if isinstance(exp, _UnsetType):
                        continue
                    cur_val = self._read_value_from_tree(cur_tree, key)
                    if cur_val != exp:
                        if cfg.mutation == "write-once" and cur_val is not None:
                            raise WriteOnceRefused(
                                f"write-once ref {namespace}/{key} already set"
                            )
                        raise RefConflict(
                            f"ref {namespace}/{key} changed before commit"
                        )

            # Policy validation per updated key.
            if not resolve_mode:
                for key, target in updates.items():
                    cur_val = self._read_value_from_tree(cur_tree, key)
                    self._check_mutation_policy(namespace, cfg, key, cur_val, target)

            # Build proposed tree (merging against base_version when head moved).
            base_tree: bytes | None = None
            if base_version is not None and base_version != cur_head_d:
                base_tree = Version.decode(self.engine.get(base_version)).tree
            base_for_edit = base_tree if base_tree is not None else cur_tree
            raw_muts: dict[bytes, cbor.Value | _MissingType] = {
                key.encode("utf-8"): _MISSING if target is None else target
                for key, target in updates.items()
            }
            proposed_tree = apply_mutations(
                self._blocks,
                base_for_edit,
                raw_muts,
            )
            if base_tree is not None:
                new_tree = prolly_merge(
                    self._blocks,
                    base_tree,
                    cur_tree,
                    proposed_tree,
                    policy=cfg.merge,
                )
            else:
                new_tree = proposed_tree

            parents: tuple[bytes, ...] = ()
            if cfg.history != "none" and cur_head_d is not None:
                parents = (cur_head_d,)
            attachments: dict[str, bytes] = (
                dict(cur_ver.attachments) if cur_ver is not None else {}
            )
            cur_meta_root = attachments.get(_REF_META_ATTACHMENT)
            meta_muts: dict[bytes, cbor.Value | _MissingType] = {}
            if cur_meta_root is not None:
                for key, target in updates.items():
                    if target is None and (
                        meta_updates is None or key not in meta_updates
                    ):
                        meta_muts[key.encode("utf-8")] = _MISSING
            if meta_updates:
                for mk, mv in meta_updates.items():
                    validate_ref_key(mk.encode("utf-8"))
                    if mv is None:
                        if cur_meta_root is not None:
                            meta_muts[mk.encode("utf-8")] = _MISSING
                    else:
                        meta_muts[mk.encode("utf-8")] = mv
            if meta_muts:
                base_meta = (
                    cur_meta_root
                    if cur_meta_root is not None
                    else build_from_sorted(self._blocks, [], schema_id=SCHEMA_GENERIC)
                )
                new_meta_root = apply_mutations(self._blocks, base_meta, meta_muts)
                if prolly_stats(self._blocks, new_meta_root)[0] == 0:
                    attachments.pop(_REF_META_ATTACHMENT, None)
                else:
                    attachments[_REF_META_ATTACHMENT] = new_meta_root
            new_ver = Version(
                tree=new_tree,
                parents=parents,
                attachments=attachments,
                headers=tuple(headers),
            )
            ver_digest = self.engine.put(new_ver.encode())
            # Seal-before-ref invariant.
            self.engine.seal()
            self._write_head(namespace, ver_digest, cfg.durability)
            if cfg.history == "window":
                self._record_window_cut(namespace, cfg, ver_digest)
            return ver_digest

    def _submit_grouped(
        self,
        namespace: str,
        updates: Mapping[str, bytes | None],
        headers: Sequence[tuple[str, cbor.Value]],
        meta_updates: Mapping[str, cbor.Value | None] | None = None,
    ) -> bytes:
        batcher = self._batchers[namespace]
        req = _PendingCommit(updates, headers, meta_updates)
        with batcher.lock:
            batcher.queue.append(req)
            if batcher.active:
                is_leader = False
            else:
                batcher.active = True
                is_leader = True
        if not is_leader:
            req.done.wait()
            if req.error is not None:
                raise req.error
            assert req.result is not None
            return req.result
        while True:
            with batcher.lock:
                batch = list(batcher.queue)
                batcher.queue.clear()
                if not batch:
                    batcher.active = False
                    break
            merged_updates: dict[str, bytes | None] = {}
            merged_headers: list[tuple[str, cbor.Value]] = []
            merged_meta: dict[str, cbor.Value | None] = {}
            for item in batch:
                merged_updates.update(item.updates)
                merged_headers.extend(item.headers)
                merged_meta.update(item.meta_updates)
            try:
                ver_digest = self._apply_under_lock(
                    namespace,
                    merged_updates,
                    headers=merged_headers,
                    meta_updates=merged_meta or None,
                )
            except BaseException as error:
                for item in batch:
                    item.error = error
                    item.done.set()
            else:
                for item in batch:
                    item.result = ver_digest
                    item.done.set()
        if req.error is not None:
            raise req.error
        assert req.result is not None
        return req.result

    def set_ref(
        self,
        namespace: str,
        key: str,
        target: bytes | None,
        *,
        expected: bytes | _UnsetType | None = _UNSET,
        base_version: bytes | None = None,
        headers: Sequence[tuple[str, cbor.Value]] = (),
        meta_updates: Mapping[str, cbor.Value | None] | None = None,
    ) -> bytes:
        """Set or delete a single ref, coalescing concurrent in-process writers."""
        self._config(namespace)
        if expected is _UNSET and base_version is None:
            return self._submit_grouped(namespace, {key: target}, headers, meta_updates)
        return self._apply_under_lock(
            namespace,
            {key: target},
            expected_map={key: expected},
            base_version=base_version,
            headers=headers,
            meta_updates=meta_updates,
        )

    def set_refs(
        self,
        namespace: str,
        updates: Mapping[str, bytes | None],
        *,
        base_version: bytes | None = None,
        headers: Sequence[tuple[str, cbor.Value]] = (),
        meta_updates: Mapping[str, cbor.Value | None] | None = None,
    ) -> bytes:
        """Atomically apply a batch of ref updates to *namespace*."""
        self._config(namespace)
        if base_version is None:
            return self._submit_grouped(namespace, updates, headers, meta_updates)
        return self._apply_under_lock(
            namespace,
            updates,
            base_version=base_version,
            headers=headers,
            meta_updates=meta_updates,
        )

    def resolve_ref(
        self,
        namespace: str,
        key: str,
        chosen: bytes,
        *,
        headers: Sequence[tuple[str, cbor.Value]] = (),
    ) -> bytes:
        """Resolve a conflicted ref entry to *chosen*."""
        self._config(namespace)
        raw = self.get_ref_raw(namespace, key)
        if not isinstance(raw, list):
            raise RefConflict(f"ref {namespace}/{key} is not in conflict")
        if chosen not in raw:
            raise FormatError(f"chosen digest is not a candidate for {namespace}/{key}")
        return self._apply_under_lock(
            namespace,
            {key: chosen},
            headers=headers,
            resolve_mode=True,
        )
