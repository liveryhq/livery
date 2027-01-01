"""Calls from several threads, and calls back into a handle that is in use."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import livery.strongroom_rust as sr
from python_strongroom_helpers import DictTier, new_store, put_tree, set_ref


def test_threads_write_and_read_one_store(tmp_path: Path) -> None:
    store = new_store(tmp_path / "store")

    def work(number: int) -> bytes:
        data = str(number % 10).encode() * 5000
        with store.batch() as batch:
            digest = batch.put(data)
        assert store.get(digest) == data
        return bytes(digest)

    with ThreadPoolExecutor(8) as pool:
        digests = set(pool.map(work, range(80)))
    assert {bytes(digest) for digest in store.objects()} == digests
    assert len(digests) == 10


def test_threads_race_for_a_ref_and_one_wins(tmp_path: Path) -> None:
    store = new_store(tmp_path / "store")
    with store.batch() as batch:
        targets = [batch.put(bytes([n])) for n in range(8)]
    start = threading.Barrier(len(targets))

    def race(target: sr.Digest) -> bool:
        start.wait()
        try:
            set_ref(store, "x", target, expect="absent")
        except sr.RefConflict:
            return False
        return True

    with ThreadPoolExecutor(len(targets)) as pool:
        won = list(pool.map(race, targets))
    assert won.count(True) == 1
    assert store.refs("main")["x"].target == targets[won.index(True)]


def test_other_threads_run_while_a_reader_waits(tmp_path: Path) -> None:
    store = new_store(tmp_path / "store")
    reading = threading.Event()
    release = threading.Event()

    class Blocked:
        def __init__(self) -> None:
            self.data = [b"late"]

        def read(self, size: int, /) -> bytes:
            reading.set()
            assert release.wait(60)
            return self.data.pop() if self.data else b""

    batch = store.batch()
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(batch.put_reader, Blocked())
        assert reading.wait(60)
        with pytest.raises(RuntimeError, match="in use by another call"):
            batch.put(b"x")
        with pytest.raises(RuntimeError, match="in use by another call"):
            batch.commit()
        assert not batch.finished
        with store.batch() as other:
            other.put(b"other")
        release.set()
        digest = waiting.result(60)
    batch.commit()
    assert store.get(digest) == b"late"


def test_a_reader_that_calls_its_own_batch_is_refused(tmp_path: Path) -> None:
    store = new_store(tmp_path / "store")
    batch = store.batch()

    class Nested:
        def read(self, size: int, /) -> bytes:
            batch.put(b"nested")
            return b""

    with pytest.raises(RuntimeError, match="in use by another call"):
        batch.put_reader(Nested())
    batch.abort()


def test_a_filter_may_read_its_view_but_not_change_it(tmp_path: Path) -> None:
    store = new_store(tmp_path / "store")
    with store.batch() as batch:
        tree = put_tree(batch, {"a": b"1"})
    view, _ = store.view(tree, tmp_path / "view")
    (view.path / "new").write_bytes(b"new")
    asked: list[sr.Digest] = []

    class Nested(sr.WalkFilter):
        def classify(
            self, rel_path: str, name: str, kind: sr.DiskEntryKind, size: int
        ) -> sr.FilterDecision:
            asked.append(view.tree)
            view.update(tree)
            return "include"

    with pytest.raises(RuntimeError, match="in use by another call"):
        view.status(filter=Nested())
    assert asked == [tree]


def test_a_batch_dropped_by_a_thread_calls_its_tier() -> None:
    tier = DictTier()
    store = sr.Store.create_in(tier)

    def leave_open() -> None:
        store.batch().put(b"data")

    with ThreadPoolExecutor(4) as pool:
        for done in [pool.submit(leave_open) for _ in range(8)]:
            done.result(60)
    assert store.objects() == []
    store.remove()
    assert tier.objects == {}
