"""Directories in and out of a store, and the filters that decide on paths."""

from __future__ import annotations

import builtins
from pathlib import Path

import pytest

import livery.strongroom_rust as sr
from python_strongroom_helpers import new_store, put_tree


@pytest.fixture
def store(tmp_path: Path) -> sr.Store:
    return new_store(tmp_path / "store")


@pytest.fixture
def source(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    (root / "sub").mkdir(parents=True)
    (root / "a.txt").write_bytes(b"a")
    (root / "b.log").write_bytes(b"log")
    (root / "sub" / "c.txt").write_bytes(b"c" * 100)
    return root


def collect(store: sr.Store, path: Path, **options: object) -> sr.CollectedTree:
    with store.batch() as batch:
        return batch.collect(path, **options)  # type: ignore[arg-type]


def names(store: sr.Store, tree: sr.Digest) -> list[str]:
    return [entry.path for entry in store.diff_trees(None, tree)]


class Recorder(sr.WalkFilter):
    """Takes everything, and remembers what it was asked."""

    def __init__(self) -> None:
        self.entered: builtins.list[tuple[str, Path]] = []
        self.left = 0
        self.seen: dict[str, tuple[str, str, int]] = {}
        self.fail_in: str | None = None

    def _maybe_fail(self, method: str) -> None:
        if self.fail_in == method:
            raise ZeroDivisionError(method)

    def enter_dir(self, rel_dir: str, dir_path: Path) -> None:
        self._maybe_fail("enter_dir")
        self.entered.append((rel_dir, dir_path))

    def leave_dir(self) -> None:
        self._maybe_fail("leave_dir")
        self.left += 1

    def classify(
        self, rel_path: str, name: str, kind: sr.DiskEntryKind, size: int
    ) -> sr.FilterDecision:
        self._maybe_fail("classify")
        self.seen[rel_path] = (name, kind, size)
        return "include"


def test_a_directory_becomes_a_tree_and_a_view(
    store: sr.Store, source: Path, tmp_path: Path
) -> None:
    collected = collect(store, source)
    assert (collected.kind, collected.entry_kind) == ("flat", "tree")
    assert collected.quarantined == []
    assert names(store, collected.digest) == ["a.txt", "b.log", "sub/c.txt"]
    assert store.prefetch(collected.digest) == 2
    view, stats = store.view(collected.digest, tmp_path / "view", id="v1")
    assert stats.cloned + stats.hardlinked + stats.copied == 3
    assert (view.id, view.tree, view.writable) == ("v1", collected.digest, True)
    assert view.path.samefile(tmp_path / "view")
    assert (view.path / "sub" / "c.txt").read_bytes() == b"c" * 100
    assert (view.path / sr.VIEW_MARKER_NAME).is_file()
    assert view.status().is_clean
    (view.path / "a.txt").write_bytes(b"changed")
    (view.path / "new.txt").write_bytes(b"new")
    (view.path / "b.log").unlink()
    status = view.status()
    assert (status.added, status.modified, status.removed) == (
        ["new.txt"],
        ["a.txt"],
        ["b.log"],
    )
    assert not status.is_clean
    assert [record.id for record in store.views()] == ["v1"]
    assert store.open_view("v1").record == view.record
    assert store.open_view(view.path).id == "v1"
    (source / "a.txt").write_bytes(b"next")
    following = collect(store, source).digest
    with pytest.raises(sr.FormatError) as caught:
        view.update(following)
    assert caught.value.code == "dirty_view"
    assert (view.path / "a.txt").read_bytes() == b"changed"
    view.update(following, force=True)
    assert (view.path / "a.txt").read_bytes() == b"next"
    assert view.tree == following


def test_a_removed_view_is_finished(
    store: sr.Store, source: Path, tmp_path: Path
) -> None:
    view, _ = store.view(collect(store, source).digest, tmp_path / "view")
    view.remove()
    assert not (tmp_path / "view").exists()
    assert store.views() == []
    assert repr(view) == "<View in use or removed>"
    with pytest.raises(ValueError, match="finished"):
        view.status()
    with pytest.raises(ValueError, match="finished"):
        view.remove()


def test_a_view_can_have_a_part_of_a_tree(
    store: sr.Store, source: Path, tmp_path: Path
) -> None:
    tree = collect(store, source).digest
    view, _ = store.view(tree, tmp_path / "view", paths=["sub"], writable=False)
    assert view.paths == ["sub"]
    assert not view.writable
    assert not (view.path / "a.txt").exists()
    assert store.forget_view(view.id)
    assert not store.forget_view(view.id)


def test_patterns_leave_paths_out(store: sr.Store, source: Path) -> None:
    chosen = sr.GlobWalkFilter(
        ["*.log"], quarantine=[("a.*", "not wanted")], max_blob_bytes=(50, "too large")
    )
    collected = collect(store, source, filter=chosen)
    assert names(store, collected.digest) == []
    assert {item.path: item.reason for item in collected.quarantined} == {
        "a.txt": "not wanted",
        "sub/c.txt": "too large",
    }
    assert chosen.classify("x.log", "x.log", "file", 1) == "ignore"
    assert chosen.classify("x", "x", "file", 1) == "include"
    assert chosen.classify("a.b", "a.b", "file", 1) == sr.Quarantine("not wanted")
    chosen.enter_dir("", source)
    chosen.leave_dir()


def test_a_filter_in_python_sees_every_path(store: sr.Store, source: Path) -> None:
    recorder = Recorder()
    collected = collect(store, source, filter=recorder)
    assert names(store, collected.digest) == ["a.txt", "b.log", "sub/c.txt"]
    assert recorder.seen["sub/c.txt"] == ("c.txt", "file", 100)
    assert recorder.seen["sub"][:2] == ("sub", "directory")
    assert [rel for rel, _ in recorder.entered] == ["", "sub"]
    assert recorder.entered[1][1] == source / "sub"
    assert recorder.left == 2


def test_a_filter_needs_only_classify(store: sr.Store, source: Path) -> None:
    class Small(sr.WalkFilter):
        def classify(
            self, rel_path: str, name: str, kind: sr.DiskEntryKind, size: int
        ) -> sr.FilterDecision:
            return sr.Quarantine("log") if name.endswith(".log") else "include"

    class Bare:
        classify = Small.classify

    for chosen in (Small(), Bare()):
        collected = collect(store, source, filter=chosen)
        assert [item.path for item in collected.quarantined] == ["b.log"]
    with pytest.raises(TypeError, match="classify"):
        collect(store, source, filter=object())


@pytest.mark.parametrize("method", ["enter_dir", "leave_dir", "classify"])
def test_an_exception_from_a_filter_stops_the_walk(
    store: sr.Store, source: Path, tmp_path: Path, method: str
) -> None:
    recorder = Recorder()
    recorder.fail_in = method
    with pytest.raises(ZeroDivisionError, match=method):
        collect(store, source, filter=recorder)
    assert store.objects() == []
    view, _ = store.view(collect(store, source).digest, tmp_path / "view")
    with pytest.raises(ZeroDivisionError, match=method):
        view.status(filter=recorder)


def test_a_wrong_decision_is_refused(store: sr.Store, source: Path) -> None:
    class Wrong(sr.WalkFilter):
        def classify(
            self, rel_path: str, name: str, kind: sr.DiskEntryKind, size: int
        ) -> sr.FilterDecision:
            return "maybe"  # type: ignore[return-value]

    with pytest.raises(TypeError, match="'maybe'"):
        collect(store, source, filter=Wrong())


def test_a_conflict_is_resolved_in_a_view(store: sr.Store, tmp_path: Path) -> None:
    with store.batch() as batch:
        base = put_tree(batch, {"a": b"base\n", "b": b"base\n"})
        ours = put_tree(batch, {"a": b"ours\n", "b": b"ours\n"})
        theirs = put_tree(batch, {"a": b"theirs\n", "b": b"theirs\n"})
    merged = store.merge_trees(base, ours, theirs)
    view, stats = store.view(merged.tree, tmp_path / "view")
    assert stats.conflicts == 2
    assert set(view.conflicts) == {"a", "b"}
    assert len(view.conflicts["a"].adds) == 2
    view.materialize_conflict_sides("a")
    view.resolve_conflict("a", "base")
    assert (view.path / "a").read_bytes() == b"base\n"
    view.resolve_conflict("b", 1)
    assert (view.path / "b").read_bytes() in {b"ours\n", b"theirs\n"}
    assert view.conflicts == {}
    with pytest.raises(ValueError, match="'working', 'base', 'delete'"):
        view.resolve_conflict("a", "mine")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        view.resolve_conflict("a", 1.5)  # type: ignore[arg-type]


def test_the_records_of_a_store_survive_encoding(tmp_path: Path) -> None:
    store = new_store(tmp_path / "store")
    with store.batch() as batch:
        base = put_tree(batch, {"a": b"base\n"})
        ours = put_tree(batch, {"a": b"ours\n"})
        theirs = put_tree(batch, {"a": b"theirs\n"})
        secret = batch.put(b"secret")
    merged = store.merge_trees(base, ours, theirs)
    view, _ = store.view(merged.tree, tmp_path / "view")
    marker = sr.ViewMarker.decode((view.path / sr.VIEW_MARKER_NAME).read_bytes())
    assert marker.view_id == view.id == view.record.id
    assert marker.root == bytes(merged.tree)
    assert marker.store_id == store.manifest.store_id
    assert marker.conflicts == view.conflicts
    assert marker.settings == view.record.settings
    manifest = (tmp_path / "store" / sr.MANIFEST_NAME).read_bytes()
    assert sr.Manifest.decode(manifest) == store.manifest
    tombstone = store.erase(secret, sr.Subject("person", "someone"), "asked")
    for record in (marker, view.record, store.manifest, tombstone):
        copy = type(record).decode(record.encode())
        assert copy == record
        assert repr(copy) == repr(record)
        with pytest.raises(sr.StoreError):
            type(record).decode(record.encode() + b"\x00")
        with pytest.raises(TypeError):
            type(record)()


def test_a_large_file_is_stored_in_chunks(store: sr.Store, tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    data = b"".join(n.to_bytes(4, "big") for n in range(100_000))
    (root / "large").write_bytes(data)
    tree = collect(store, root, chunk_threshold=100_000).digest
    (entry,) = store.diff_trees(None, tree)
    assert entry.new is not None
    assert entry.new.is_chunked
    assert entry.new.digest is not None
    reader = store.open_recipe(entry.new.digest)
    assert reader.size == len(data)
    assert reader.read_at(99_990, 20) == data[99_990:100_010]


def test_a_filter_can_leave_a_path_out(store: sr.Store, source: Path) -> None:
    class NoLogs(sr.WalkFilter):
        def classify(
            self, rel_path: str, name: str, kind: sr.DiskEntryKind, size: int
        ) -> sr.FilterDecision:
            return "ignore" if name.endswith(".log") else "include"

    collected = collect(store, source, filter=NoLogs())
    assert names(store, collected.digest) == ["a.txt", "sub/c.txt"]
    assert collected.quarantined == []
    everything = collect(store, source, filter=sr.GlobWalkFilter())
    assert names(store, everything.digest) == ["a.txt", "b.log", "sub/c.txt"]


def test_a_filter_that_uses_its_own_batch_is_refused(
    store: sr.Store, source: Path
) -> None:
    class Nested(sr.WalkFilter):
        def classify(
            self, rel_path: str, name: str, kind: sr.DiskEntryKind, size: int
        ) -> sr.FilterDecision:
            assert not batch.finished
            batch.put(b"more")
            return "include"

    with store.batch() as batch:
        with pytest.raises(RuntimeError, match="in use"):
            batch.collect(source, filter=Nested())
        batch.abort()
