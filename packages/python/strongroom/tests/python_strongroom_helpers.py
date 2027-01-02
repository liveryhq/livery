"""Stores and tiers that several test modules use."""

from __future__ import annotations

import builtins
import threading
from pathlib import Path

import livery.strongroom_rust as sr


class DictTier(sr.Tier):
    """A tier in a `dict`, which is written in Python and counts its calls."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.calls: builtins.list[str] = []
        self.fail_on: str | None = None
        self.failure: BaseException = ZeroDivisionError("from the tier")
        self._lock = threading.RLock()

    def _called(self, name: str) -> None:
        self.calls.append(name)
        if name == self.fail_on:
            raise self.failure

    def capabilities(self) -> sr.TierCapabilities:
        self._called("capabilities")
        return sr.TierCapabilities()

    def get(self, key: str, *, grant: sr.Grant | None = None) -> bytes:
        self._called("get")
        try:
            return self.objects[key]
        except KeyError:
            raise sr.MissingObject(f"no {key}") from None

    def get_range(
        self, key: str, offset: int, length: int, *, grant: sr.Grant | None = None
    ) -> bytes:
        self._called("get_range")
        return self.get(key)[offset : offset + length]

    def head(self, key: str, *, grant: sr.Grant | None = None) -> sr.ObjectMeta:
        self._called("head")
        return sr.ObjectMeta(key, len(self.get(key)))

    def list(
        self, prefix: str, *, grant: sr.Grant | None = None
    ) -> builtins.list[sr.ObjectMeta]:
        self._called("list")
        with self._lock:
            keys = sorted(key for key in self.objects if key.startswith(prefix))
            return [sr.ObjectMeta(key, len(self.objects[key])) for key in keys]

    def put(
        self,
        key: str,
        data: sr.ReadableBuffer,
        *,
        if_none_match: bool = False,
        grant: sr.Grant | None = None,
    ) -> bool:
        self._called("put")
        with self._lock:
            if if_none_match and key in self.objects:
                return False
            self.objects[key] = bytes(data)
            return True

    def cas(
        self,
        key: str,
        expected: bytes | None,
        new_data: sr.ReadableBuffer,
        *,
        grant: sr.Grant | None = None,
    ) -> bool:
        self._called("cas")
        with self._lock:
            if self.objects.get(key) != expected:
                return False
            self.objects[key] = bytes(new_data)
            return True

    def remove(self, key: str, *, grant: sr.Grant | None = None) -> None:
        self._called("remove")
        self.objects.pop(key, None)


def new_store(root: Path) -> sr.Store:
    """Create a store with a namespace that allows every change."""
    rules = sr.NamespaceConfig(mutation="volatile")
    return sr.Store.create(root, namespaces=[sr.Namespace("main", rules)])


def put_tree(batch: sr.WriteBatch, files: dict[str, bytes]) -> sr.Digest:
    """Add one flat directory with *files*."""
    entries = [
        sr.TreeEntry.blob(name, len(data), batch.put(data))
        for name, data in files.items()
    ]
    return batch.put_tree(sr.Tree.from_unsorted(entries))


def set_ref(
    store: sr.Store,
    key: str,
    target: sr.Digest,
    *,
    expect: sr.RefExpect | None = None,
    meta: dict[str, sr.CborValue] | None = None,
) -> sr.Digest:
    """Point a ref of the namespace `main` to *target*."""
    with store.batch() as batch:
        batch.set_ref(key, target, expect=expect, meta=meta)
        return batch.commit_refs("main")
