"""Every record gives back its fields, one by one and in its `repr`."""

from __future__ import annotations

from pathlib import Path

import pytest

import livery.strongroom_rust as sr
from python_strongroom_helpers import new_store, put_tree, set_ref

RAW = bytes(range(32))
DIGEST = sr.Digest(RAW)
ID = bytes(range(16))


def assert_fields(record: object, **fields: object) -> None:
    """Check that *record* has *fields*, in their order, and shows them all."""
    for name, value in fields.items():
        assert getattr(record, name) == value
    shown = ", ".join(f"{name}={value!r}" for name, value in fields.items())
    assert repr(record) == f"{type(record).__name__}({shown})"


@pytest.fixture
def store(tmp_path: Path) -> sr.Store:
    return new_store(tmp_path / "store")


def test_the_parts_of_a_tree() -> None:
    nothing = {"size": 0, "digest": None, "target": None, "major": 0, "minor": 0}
    blob: dict[str, object] = {
        "kind": "blob",
        **nothing,
        "size": 5,
        "digest": RAW,
        "aliases": {},
    }
    term = sr.ConflictTerm("blob", size=5, digest=RAW)
    assert term == sr.ConflictTerm.sized("blob", 5, DIGEST)
    assert hash(term) == hash(sr.ConflictTerm.sized("blob", 5, DIGEST))
    assert_fields(term, **blob)
    link = sr.ConflictTerm.symlink("t")
    assert_fields(link, kind="symlink", **{**nothing, "target": "t"}, aliases={})
    sides = sorted([term, link], key=sr.ConflictTerm.canonical_key)
    base = [sr.ConflictTerm.symlink("base")]
    conflict = sr.TreeEntry.conflict("n", base, sides)
    assert_fields(conflict, kind="conflict", name="n", removes=base, adds=sides)
    made = {
        "executable": sr.TreeEntry.executable("n", 5, RAW),
        "chunked_blob": sr.TreeEntry.chunked_blob("n", 5, RAW),
        "chunked_executable": sr.TreeEntry.chunked_executable("n", 5, RAW),
    }
    for kind, entry in made.items():
        assert_fields(
            entry, kind=kind, name="n", **{k: blob[k] for k in blob if k != "kind"}
        )
    parked = [
        sr.TreeEntry.marker("fifo", "n"),
        sr.TreeEntry.device("char_dev", "n", 8, 1),
    ]
    assert [entry.is_parked for entry in [*parked, *made.values()]] == [
        True,
        True,
        False,
        False,
        False,
    ]
    with pytest.raises(sr.StoreError):
        sr.ConflictTerm("blob")
    with pytest.raises(ValueError, match="32 bytes"):
        sr.ConflictTerm.sized("blob", 5, b"short")


def test_the_records_of_a_store(tmp_path: Path) -> None:
    assert_fields(sr.Subject("person", "me"), kind="person", value="me")
    listing = sr.TierListing(ID, ["p"], [DIGEST], {"p": 7})
    assert (listing.store_id, listing.packs) == (ID, ["p"])
    assert (listing.loose, listing.pack_sizes) == ([RAW], {"p": 7})
    assert repr(listing) == "<TierListing of 1 packs and 1 loose objects>"
    with pytest.raises(ValueError, match="16 bytes"):
        sr.TierListing(b"short", [], [])
    rules = sr.NamespaceConfig(mutation="volatile")
    namespace = sr.Namespace("main", rules)
    assert_fields(namespace, name="main", config=rules)
    store = sr.Store.create(tmp_path / "s", namespaces=[namespace])
    assert store.namespaces == {"main": namespace}
    assert store.manifest.profile is None
    assert store.manifest.effective_profile == "portable"


def test_a_tombstone_can_name_what_replaces_the_object(store: sr.Store) -> None:
    with store.batch() as batch:
        digest = batch.put(b"secret")
    tombstone = store.erase(digest, sr.Subject("person", "me"), "asked")
    assert tombstone.superseded_by is None
    encoded = tombstone.encode()
    # A map of five pairs becomes one of six.
    assert encoded[0] == 0xA5
    replaced = b"\xa6" + encoded[1:] + b"\x6dsuperseded_by\x58\x20" + RAW
    assert sr.Tombstone.decode(replaced).superseded_by == RAW


def test_refs_and_their_history(store: sr.Store) -> None:
    with store.batch() as batch:
        one = batch.put(b"one")
        log = batch.put(b"log")
        batch.set_ref("x", one, meta={"n": 1})
        head = batch.commit_refs(
            "main", attachments={"log": log}, receipt=log, headers=[("why", "test")]
        )
    candidate = sr.RefCandidate(one, {"n": 1})
    assert_fields(candidate, target=one, meta={"n": 1})
    assert_fields(store.refs("main")["x"], key="x", candidates=[candidate])
    (step,) = store.namespace_history("main")
    assert sr.Version.decode(store.get(head)).tree == bytes(step.refs_root)
    assert_fields(
        step,
        version=head,
        parents=[],
        refs_root=step.refs_root,
        attachments={"log": log},
        receipt=log,
        headers=[("why", "test")],
    )


def test_changes_of_a_map(store: sr.Store) -> None:
    change = sr.MapMutation.set(b"k", [1, "a"])
    assert (change.key, change.value, change.is_remove) == (b"k", [1, "a"], False)
    assert repr(change) == "MapMutation.set(b'k', [1, 'a'])"
    removal = sr.MapMutation.remove(b"k")
    assert (removal.key, removal.value, removal.is_remove) == (b"k", None, True)
    assert repr(removal) == "MapMutation.remove(b'k')"
    with store.batch() as batch:
        root = batch.edit_map(None, "generic", [change])
        empty = batch.build_map("generic", [])
    table = store.map(root)
    assert_fields(table, root=root, map_kind="generic")
    (added,) = store.map(empty).diff(table)
    assert_fields(added, key=b"k", kind="added", old_value=None, new_value=[1, "a"])


def test_what_the_work_on_a_store_returns(store: sr.Store, tmp_path: Path) -> None:
    large = b"x" * 200_000
    with store.batch() as batch:
        digest = batch.put(large)
        tree = put_tree(batch, {"a": b"a"})
    reader = store.open_object(digest)
    assert_fields(reader, size=len(large))
    assert_fields(
        reader.backing_file(), path=store.path(digest), offset=0, length=len(large)
    )
    stat = store.stat(digest)
    assert_fields(
        stat,
        digest=digest,
        size=len(large),
        location="loose",
        pack_name=None,
        is_present=True,
    )
    set_ref(store, "x", tree)
    report = store.sweep()
    assert report.deleted_loose == 1
    assert report.bytes_reclaimed == len(large)
    assert report.reclaimed_digests == {digest}
    assert tree in report.kept_digests
    assert_fields(
        report,
        reachable_objects=len(report.live_digests),
        deleted_loose=1,
        deleted_packs=0,
        bytes_reclaimed=len(large),
        missing_views=[],
    )
    view, stats = store.view(tree, tmp_path / "view")
    assert_fields(view, id=view.id, path=view.path, tree=tree)
    assert f"entries={stats.entries}" in repr(stats)
    for record in (store.compact(), store.scrub(), view.status(), view.record):
        assert repr(record).startswith(f"{type(record).__name__}(")


def test_the_parts_of_a_tier(tmp_path: Path) -> None:
    assert_fields(
        sr.TierCapabilities(network_fs=True, cas=False),
        random_read=True,
        conditional_put=True,
        cas=False,
        list_prefix=True,
        local_path=False,
        network_fs=True,
    )
    grant = sr.Grant([("x-key", "secret")])
    assert (len(grant), grant.headers) == (1, [("x-key", "secret")])
    assert repr(grant) == '<Grant of ["x-key"]>'
    assert_fields(sr.ObjectMeta("a", 5), key="a", size=5)
    assert_fields(
        sr.SourceLimits(object_bytes=1, index_bytes=2, origin_bytes=3),
        object_bytes=1,
        index_bytes=2,
        origin_bytes=3,
    )
    assert_fields(
        sr.LocalTier(tmp_path, durability="none"), root=tmp_path, durability="none"
    )
    only_read = sr.TierCapabilities(cas=False)
    assert sr.MemoryTier(only_read).capabilities() == only_read
    memory = sr.MemoryTier()
    with pytest.raises(sr.StoreError):
        memory.get_range("a", 1, 2)
    (read,) = memory.take_missing_reads()
    assert_fields(read, key="a", range=(1, 2))
    memory.put("a", b"1", if_none_match=True)
    (write,) = memory.take_writes()
    assert write.if_none_match
    assert repr(write) == '<TierWrite put "a">'


def test_the_mirrors_of_a_store(tmp_path: Path) -> None:
    folder = sr.FolderSource(tmp_path, "reference")
    assert_fields(folder, path=tmp_path, fill="reference")
    assert str(tmp_path) in folder.describe()
    times = {"connect_timeout": 1.5, "transfer_timeout": 20.0}
    url = "http://example.test/store"
    server = sr.HttpSource(url, connect_timeout=1.5, transfer_timeout=20)
    assert_fields(server, base_url=url, **times)
    assert server.url("a/b") == f"{url}/a/b"
    assert url in server.describe()
    hint = sr.OriginHint(DIGEST, url, connect_timeout=1.5, transfer_timeout=20)
    assert_fields(hint, digest=DIGEST, url=url, **times)
    assert url in hint.describe()
    assert_fields(sr.HttpTier(url), base_url=url)
    store = sr.Store.create(
        tmp_path / "s", sources=[folder, server, hint], offline=True
    )
    assert store.sources == [folder, server, hint]
    assert repr(store.sources[0]) == repr(folder)


def test_a_quarantine_shows_its_reason() -> None:
    assert_fields(sr.Quarantine("too large"), reason="too large")
