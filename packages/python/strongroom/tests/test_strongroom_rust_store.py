"""Objects, batches, refs, maps, merges, packs and upkeep."""

from __future__ import annotations

import gc
import io
from pathlib import Path

import pytest

import livery.strongroom_rust as sr
from python_strongroom_helpers import DictTier, new_store, put_tree, set_ref


@pytest.fixture
def store(tmp_path: Path) -> sr.Store:
    return new_store(tmp_path / "store")


def put(store: sr.Store, data: bytes) -> sr.Digest:
    with store.batch() as batch:
        return batch.put(data)


def test_a_store_says_what_it_is(tmp_path: Path) -> None:
    policy = sr.StoragePolicy(zstd_level=1)
    store = sr.Store.create(
        tmp_path / "s", "blake3", policy=policy, profile="permissive", offline=True
    )
    assert store.root == tmp_path / "s"
    assert store.algorithm == "blake3"
    assert store.policy == policy
    assert store.manifest.profile == "permissive"
    assert store.manifest.layout == 1
    assert store.offline
    assert store.sources == []
    assert store.namespaces == {}
    assert store.tier.capabilities().local_path
    assert (tmp_path / "s" / sr.MANIFEST_NAME).is_file()
    again = sr.Store.open(tmp_path / "s")
    assert again.manifest == store.manifest


def test_objects_are_read_whole_and_in_parts(store: sr.Store, tmp_path: Path) -> None:
    data = bytes(range(256)) * 1000
    source = tmp_path / "file"
    source.write_bytes(data)
    with store.batch() as batch:
        digests = {
            batch.put(data),
            batch.put(bytearray(data)),
            batch.put_reader(io.BytesIO(data)),
            batch.put_file(source),
        }
    (digest,) = digests
    assert store.get(digest) == store.get(bytes(digest)) == data
    assert store.path(digest).read_bytes() == data
    assert store.fetch(digest) == store.path(digest)
    assert digest in store.objects()
    assert store.state(digest) == "present"
    stat = store.stat(digest)
    assert (stat.size, stat.is_present) == (len(data), True)
    reader = store.open_object(digest)
    assert len(reader) == reader.size == len(data)
    assert reader.read_at(300, 20) == data[300:320]
    assert reader.read_at(len(data) - 5, 2**40) == data[-5:]
    assert reader.read_at(len(data) + 5, 10) == b""
    buffer = bytearray(20)
    assert reader.read_into_at(300, buffer) == 20
    assert buffer == data[300:320]
    backing = reader.backing_file()
    assert backing is not None
    with backing.path.open("rb") as file:
        file.seek(backing.offset)
        assert file.read(backing.length) == data


def test_a_missing_object_is_told_apart(store: sr.Store) -> None:
    absent = sr.digest_of(b"absent")
    assert store.state(absent) == "absent"
    assert not store.stat(absent).is_present
    with pytest.raises(sr.MissingObject):
        store.get(absent)
    with pytest.raises(sr.StoreError):
        store.get(sr.digest_of(b"x", "blake3"))


def test_a_batch_commits_at_the_end_and_drops_on_an_exception(store: sr.Store) -> None:
    with store.batch() as batch:
        kept = batch.put(b"kept")
        assert not batch.finished
    assert batch.finished
    dropped = sr.digest_of(b"dropped")
    with pytest.raises(ZeroDivisionError), store.batch() as batch:
        assert batch.put(b"dropped") == dropped
        raise ZeroDivisionError
    assert batch.finished
    with store.batch() as batch:
        aborted = batch.put(b"aborted")
        batch.abort()
    assert store.objects() == [kept]
    assert store.state(dropped) == store.state(aborted) == "absent"
    for call in (batch.commit, batch.abort, lambda: batch.put(b"late")):
        with pytest.raises(ValueError, match="finished"):
            call()


def test_handles_outlive_a_closed_store(store: sr.Store) -> None:
    digest = put(store, b"data" * 100)
    reader = store.open_object(digest)
    batch = store.batch()
    store.close()
    store.close()
    assert store.closed
    assert repr(store) == "<Store closed>"
    with pytest.raises(ValueError, match="closed"):
        store.get(digest)
    assert reader.read_at(0, 4) == b"data"
    batch.put(b"more")
    batch.commit()


def test_a_store_is_removed_only_when_nothing_uses_it(store: sr.Store) -> None:
    root = store.root
    assert root is not None
    batch = store.batch()
    with pytest.raises(RuntimeError, match="in use"):
        store.remove()
    assert not store.closed
    batch.abort()
    store.remove()
    assert store.closed
    assert not root.exists()


def test_a_forgotten_batch_gives_up_its_lease(store: sr.Store) -> None:
    batch = store.batch()
    batch.put(b"data")
    del batch
    gc.collect()
    assert store.objects() == []
    store.remove()


def test_refs_change_only_from_what_is_expected(store: sr.Store) -> None:
    one, two = put(store, b"one"), put(store, b"two")
    first = set_ref(store, "a/x", one, expect="absent", meta={"n": 1})
    entry = store.ref_entry("main", "a/x")
    assert entry is not None
    assert (entry.key, entry.target, entry.meta) == ("a/x", one, {"n": 1})
    assert not entry.is_conflict
    assert entry.candidates == [sr.RefCandidate(one, {"n": 1})]
    for wrong in ("absent", two, bytes(two), sr.RefCandidate(one, {"n": 2})):
        with pytest.raises(sr.RefConflict):
            set_ref(store, "a/x", two, expect=wrong)
    set_ref(store, "a/x", two, expect=sr.RefCandidate(one, {"n": 1}))
    set_ref(store, "b", one, expect="any")
    assert set(store.refs("main")) == {"a/x", "b"}
    assert set(store.refs("main", "a/")) == {"a/x"}
    with store.batch() as batch:
        batch.remove_ref("b", expect=one)
        head = batch.commit_refs("main", headers=[("why", "done")])
    assert store.ref_entry("main", "b") is None
    assert store.head_version("main") == head
    history = store.namespace_history("main")
    assert history[0].version == head
    assert history[-1].version == first
    assert history[0].headers == [("why", "done")]
    assert history[0].parents == [history[1].version]
    assert len(store.namespace_history("main", 2)) == 2
    with pytest.raises(TypeError, match="expect must be"):
        set_ref(store, "b", one, expect=5)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="invalid expect"):
        set_ref(store, "b", one, expect="none")  # type: ignore[arg-type]


def test_the_namespace_decides_how_refs_change(tmp_path: Path) -> None:
    rules = sr.NamespaceConfig(mutation="write-once")
    store = sr.Store.create(tmp_path / "s", namespaces=[sr.Namespace("main", rules)])
    one, two = put(store, b"one"), put(store, b"two")
    set_ref(store, "x", one)
    with pytest.raises(sr.WriteOnceRefused):
        set_ref(store, "x", two)
    with pytest.raises(sr.UnknownNamespace):
        store.refs("other")


def test_maps_are_sorted_and_change_by_making_a_new_one(store: sr.Store) -> None:
    pairs = [(f"k{n:04}".encode(), {"n": n}) for n in range(2000)]
    with store.batch() as batch:
        root = batch.build_map("generic", pairs)
    table = store.map(root)
    assert (table.root, table.map_kind, len(table)) == (root, "generic", 2000)
    assert table.get(b"k0007") == {"n": 7}
    assert table.get(b"none") is None
    assert table.get(b"none", "default") == "default"
    assert b"k0007" in table
    assert b"none" not in table
    assert table.range(b"k0003", b"k0005") == pairs[3:5]
    assert table.range() == pairs
    assert table.rank(4) == pairs[4]
    assert table.rank(2000) is None
    changes = [sr.MapMutation.set(b"new", None), sr.MapMutation.remove(b"k0001")]
    assert [change.is_remove for change in changes] == [False, True]
    with store.batch() as batch:
        edited = table.edit(batch, changes)
        assert batch.edit_map(root, "generic", changes) == edited
    difference = table.diff(store.map(edited))
    assert [(entry.key, entry.kind) for entry in difference] == [
        (b"k0001", "removed"),
        (b"new", "added"),
    ]
    assert difference[0].old_value == {"n": 1}
    assert difference[0].new_value is None


def test_trees_are_compared_and_merged(store: sr.Store) -> None:
    with store.batch() as batch:
        base = put_tree(batch, {"a": b"1", "b": b"1", "c": b"1\n2\n3\n"})
        ours = put_tree(batch, {"a": b"2", "b": b"1", "c": b"X\n2\n3\n"})
        theirs = put_tree(batch, {"a": b"3", "c": b"1\n2\nY\n"})
    difference = store.diff_trees(base, ours)
    assert [(entry.path, entry.kind) for entry in difference] == [
        ("a", "modified"),
        ("c", "modified"),
    ]
    assert len(store.diff_trees(base, ours, paths=["a"])) == 1
    assert [entry.kind for entry in store.diff_trees(None, base)] == ["added"] * 3
    assert store.merge_trees(base, ours, theirs).conflicts == ["a", "c"]
    merged = store.merge_trees(base, ours, theirs, text_merge=True)
    assert merged.conflicts == ["a"]
    assert (merged.kind, merged.entry_kind) == ("flat", "tree")
    tree = sr.Tree.decode(store.get(merged.tree))
    assert [entry.name for entry in tree] == ["a", "c"]
    text = tree.get("c")
    assert text is not None
    assert text.digest is not None
    assert store.get(text.digest) == b"X\n2\nY\n"
    with store.batch() as batch:
        assert batch.merge_trees(base, ours, theirs, text_merge=True) == merged


def test_versions_know_their_common_ancestor(store: sr.Store) -> None:
    with store.batch() as batch:
        base = batch.put_version(sr.Version(put_tree(batch, {"a": b"1", "b": b"1"})))
        ours = batch.put_version(
            sr.Version(put_tree(batch, {"a": b"2", "b": b"1"}), parents=[base])
        )
        theirs = batch.put_version(
            sr.Version(put_tree(batch, {"a": b"1", "b": b"2"}), parents=[base])
        )
        merged = batch.merge_versions(ours, theirs)
    assert store.merge_base(ours, theirs) == [base]
    assert store.merge_versions(ours, theirs) == merged
    assert merged.conflicts == []
    assert store.first_parent_may_touch(ours, "a")
    assert {base, ours} <= store.reachable(ours)


def test_objects_travel_in_packs(store: sr.Store, tmp_path: Path) -> None:
    with store.batch() as batch:
        old = put_tree(batch, {"a": b"1" * 500})
        new = put_tree(batch, {"a": b"1" * 500, "b": b"2" * 500})
    missing = store.missing_objects([new], [old])
    assert len(missing) == 2
    other = new_store(tmp_path / "other")
    first = other.import_pack(store.export_pack([old]))
    assert first.imported == 2
    assert first.pack_name is not None
    second = other.import_pack(store.export_pack([new], [old], thin=True))
    assert second.imported == 2
    assert other.reachable(new) == store.reachable(new)
    with pytest.raises(sr.StoreError):
        other.import_pack(b"not a pack")


def test_upkeep_removes_what_nothing_needs(store: sr.Store) -> None:
    with store.batch() as batch:
        kept = put_tree(batch, {"a": b"kept"})
        # Large enough for a file of its own. Small objects share a pack.
        unused = batch.put(b"unused" * 50_000)
    set_ref(store, "x", kept)
    plan = store.sweep(dry_run=True)
    assert unused in plan.reclaimed_digests
    assert store.state(unused) == "present"
    assert unused in store.sweep(extra_roots=[unused]).live_digests
    report = store.sweep()
    assert store.state(unused) == "absent"
    assert kept in report.live_digests
    assert report.missing_views == []
    compacted = store.compact(live_digests=report.live_digests)
    assert compacted.bytes_after <= compacted.bytes_before
    scrub = store.scrub()
    assert scrub.corrupt == []
    assert scrub.checked >= 2


def test_a_map_takes_only_values_with_a_cbor_form(store: sr.Store) -> None:
    with store.batch() as batch:
        with pytest.raises(TypeError):
            batch.build_map("generic", [(b"k", object())])
        batch.abort()


def test_an_erased_object_stays_erased(store: sr.Store) -> None:
    digest = put(store, b"secret")
    who = sr.Subject("person", "someone")
    tombstone = store.erase(digest, who, "asked")
    assert tombstone.digest == bytes(digest)
    assert (tombstone.by_kind, tombstone.by_value) == ("person", "someone")
    assert store.state(digest) == "erased"
    with pytest.raises(sr.ErasedObject):
        store.get(digest)


def test_damage_is_found(store: sr.Store) -> None:
    digest = put(store, b"x" * 200_000)
    path = store.path(digest)
    path.chmod(0o644)
    path.write_bytes(b"y" * 200_000)
    assert store.scrub().corrupt == [digest]


def test_required_claims_are_checked(store: sr.Store) -> None:
    with store.batch() as batch:
        tree = put_tree(batch, {"a": b"1"})
    claims = sr.Annotation(tree, [sr.AnnotationRule("", {"licence": "MIT"})])
    store.check_required_annotations(tree, claims, ["licence"])
    with pytest.raises(sr.FormatError) as caught:
        store.check_required_annotations(tree, claims, ["origin"])
    assert caught.value.code == "missing_annotation"


def test_the_clock_decides_the_time(tmp_path: Path) -> None:
    store = sr.Store.create(tmp_path / "s", clock_ns=lambda: 1_700_000_000_000_000_000)
    digest = put(store, b"x")
    tombstone = store.erase(digest, sr.Subject("person", "someone"), "test")
    assert tombstone.at_ns == 1_700_000_000_000_000_000
    with pytest.raises(ZeroDivisionError):
        sr.Store.create(tmp_path / "t", clock_ns=lambda: 1 // 0)


def test_a_conflict_of_a_ref_is_resolved(store: sr.Store) -> None:
    zero, one, two = (put(store, data) for data in (b"0", b"1", b"2"))
    base = set_ref(store, "x", zero)
    set_ref(store, "x", one)
    with store.batch() as batch:
        batch.set_ref("x", two)
        batch.commit_refs("main", base_version=base)
    entry = store.refs("main")["x"]
    assert entry.is_conflict
    assert {candidate.target for candidate in entry.candidates} == {one, two}
    with pytest.raises(sr.StoreError):
        _ = entry.target
    with store.batch() as batch:
        batch.resolve_ref("x", two, meta={"why": "newer"})
        batch.commit_refs("main")
    assert store.refs("main")["x"].candidates == [
        sr.RefCandidate(two, {"why": "newer"})
    ]
    with store.batch() as batch:
        batch.commit_refs("main", restore_version=base)
    assert store.refs("main")["x"].target == zero


def test_structured_objects_are_checked(store: sr.Store) -> None:
    with store.batch() as batch:
        tree = put_tree(batch, {"a": b"1"})
        annotation = sr.Annotation(tree, [sr.AnnotationRule("", {"by": "me"})])
        claims = batch.put_annotation(annotation)
        assert batch.put_structured(annotation.encode()) == claims
        with pytest.raises(sr.StoreError):
            batch.put_structured(b"no record")
        assert repr(batch) == "<WriteBatch open>"
    assert repr(batch) == "<WriteBatch finished>"
    assert sr.Annotation.decode(store.get(claims)) == annotation


def test_a_digest_of_another_size_is_refused_everywhere(store: sr.Store) -> None:
    with store.batch() as batch:
        tree = put_tree(batch, {"a": b"1"})
        root = batch.build_map("generic", [])
        for call in (
            lambda: store.diff_trees(b"bad", tree),
            lambda: store.diff_trees(tree, b"bad"),
            lambda: store.merge_trees(b"bad", tree, tree),
            lambda: store.compact(live_digests=[b"bad"]),
            lambda: store.compact(delta_pairs=[(tree, b"bad")]),
            lambda: batch.edit_map(b"bad", "generic", []),
            lambda: batch.merge_trees(b"bad", tree, tree),
            lambda: batch.set_ref("x", b"bad"),
            lambda: batch.commit_refs("main", base_version=b"bad"),
            lambda: batch.commit_refs("main", attachments={"log": b"bad"}),
        ):
            with pytest.raises(ValueError, match="32 bytes"):
                call()
        assert not batch.finished
    assert len(store.map(root)) == 0


def test_an_object_can_be_kept_as_the_difference_to_another(store: sr.Store) -> None:
    old = b"".join(n.to_bytes(4, "big") for n in range(2000))
    with store.batch() as batch:
        base, target = batch.put(old), batch.put(old + b"more")
    report = store.compact(delta_pairs=[(target, base)])
    assert report.packs_after == 1
    assert store.get(target) == old + b"more"


def test_everything_that_a_tree_needs_is_missing_at_first(store: sr.Store) -> None:
    with store.batch() as batch:
        tree = put_tree(batch, {"a": b"1"})
    assert store.missing_objects([tree]) == [sr.digest_of(b"1"), tree]


def test_a_file_that_lost_its_end_gives_what_is_left(store: sr.Store) -> None:
    digest = put(store, b"x" * 200_000)
    reader = store.open_object(digest)
    path = store.path(digest)
    path.chmod(0o644)
    with path.open("r+b") as file:
        file.truncate(100)
    assert reader.read_at(50, 1000) == b"x" * 50


def test_only_a_writable_buffer_is_filled(store: sr.Store) -> None:
    reader = store.open_object(put(store, b"data"))
    with pytest.raises(TypeError, match="read-only"):
        reader.read_into_at(0, bytes(4))  # type: ignore[arg-type]
    with pytest.raises(BufferError, match="contiguous"):
        reader.read_into_at(0, memoryview(bytearray(8))[::2])


def test_a_closed_store_is_not_removed(store: sr.Store) -> None:
    root = store.root
    assert root is not None
    store.close()
    for call in (store.remove, lambda: store.sources, store.batch):
        with pytest.raises(ValueError, match="closed"):
            call()
    assert root.exists()


def test_a_clock_that_stops_working_keeps_its_last_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reported: list[object] = []
    monkeypatch.setattr(
        "sys.unraisablehook", lambda info: reported.append(info.exc_value)
    )
    times = iter([1_700_000_000_000_000_000])
    store = sr.Store.create(tmp_path / "s", clock_ns=lambda: next(times))
    tombstone = store.erase(put(store, b"x"), sr.Subject("person", "me"), "test")
    assert tombstone.at_ns == 1_700_000_000_000_000_000
    assert isinstance(reported[0], StopIteration)


def test_a_panic_ends_a_batch_and_not_its_store() -> None:
    tier = DictTier()
    store = sr.Store.create_in(tier)
    # An exception of this class continues as a panic in Rust. The class exists after
    # the first exception that came from Python.
    tier.fail_on = "get"
    with pytest.raises(ZeroDivisionError):
        store.get(sr.digest_of(b"absent"))
    (panic,) = (
        kind
        for kind in BaseException.__subclasses__()
        if kind.__name__ == "PanicException"
    )
    batch = store.batch()
    tier.fail_on, tier.failure = "put", panic("from the tier")
    batch.put(b"lost")
    with pytest.raises(panic, match="from the tier"):
        batch.commit()
    tier.fail_on = None
    assert batch.finished
    with pytest.raises(ValueError, match="finished"):
        batch.put(b"late")
    with store.batch() as batch:
        kept = batch.put(b"data")
    assert store.get(kept) == b"data"
