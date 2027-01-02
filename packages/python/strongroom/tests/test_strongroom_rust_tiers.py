"""Stores in memory, in Python, and behind an HTTP server."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import livery.strongroom_rust as sr
from python_strongroom_helpers import DictTier, new_store, put_tree, set_ref

NAMESPACES = [sr.Namespace("main", sr.NamespaceConfig(mutation="volatile"))]


class QuietHandler(SimpleHTTPRequestHandler):
    """Serves files without printing each request."""

    def log_message(self, format: str, *args: object) -> None:
        del format, args


@pytest.fixture
def served(tmp_path: Path) -> Iterator[tuple[sr.Store, str]]:
    store = new_store(tmp_path / "served")
    with store.batch() as batch:
        set_to = put_tree(batch, {"a": b"served" * 100})
    set_ref(store, "x", set_to)
    store.write_listing()
    handler = partial(QuietHandler, directory=str(tmp_path / "served"))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield store, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.mark.parametrize("make", [sr.MemoryTier, DictTier])
def test_a_store_works_in_any_tier(make: type[sr.MemoryTier | DictTier]) -> None:
    tier = make()
    store = sr.Store.create_in(tier, namespaces=NAMESPACES)
    assert store.tier is tier
    assert store.root is None
    assert repr(store) == "<Store in a tier>"
    with store.batch() as batch:
        tree = put_tree(batch, {"a": b"1" * 100, "b": b"2" * 100_000})
    set_ref(store, "x", tree)
    again = sr.Store.open_in(tier, namespaces=NAMESPACES)
    assert again.refs("main")["x"].target == tree
    assert again.reachable(tree) == store.reachable(tree)
    assert store.sweep().deleted_loose == 0
    for needs_a_file in (
        lambda: store.path(tree),
        lambda: store.fetch(tree),
        lambda: store.fetch_many([tree]),
        lambda: store.write_listing(),
        lambda: store.view(tree, "x"),
        lambda: store.open_view("x"),
    ):
        with pytest.raises(ValueError, match="in a directory"):
            needs_a_file()
    store.close()
    again.remove()
    assert not tier.list("")


def test_the_tiers_of_the_package_have_the_methods_of_a_tier(tmp_path: Path) -> None:
    tier = sr.LocalTier(tmp_path, durability="none")
    assert (tier.root, tier.durability) == (tmp_path, "none")
    assert tier.put("a/b", b"12345")
    assert not tier.put("a/b", b"other", if_none_match=True)
    assert tier.get("a/b") == b"12345"
    assert tier.get_range("a/b", 1, 2) == b"23"
    assert tier.get_ranges("a/b", [(0, 1), (3, 2)]) == [b"1", b"45"]
    assert tier.get_at_most("a/b", 5) == b"12345"
    with pytest.raises(sr.FormatError) as caught:
        tier.get_at_most("a/b", 4)
    assert caught.value.code == "out_of_range"
    assert tier.head("a/b") == sr.ObjectMeta("a/b", 5)
    assert tier.list("a/") == [sr.ObjectMeta("a/b", 5)]
    assert tier.cas("a/b", b"12345", b"new")
    assert not tier.cas("a/b", b"12345", b"newer")
    assert tier.local_path("a/b") == tmp_path / "a" / "b"
    tier.remove("a/b")
    tier.remove("a/b")
    with pytest.raises(sr.MissingObject):
        tier.get("a/b")


def test_the_default_methods_of_a_tier() -> None:
    tier = DictTier()
    tier.put("a", b"12345")
    assert tier.get_ranges("a", [(0, 1), (3, 2)]) == [b"1", b"45"]
    assert tier.get_at_most("a", 5) == b"12345"
    with pytest.raises(sr.FormatError) as caught:
        tier.get_at_most("a", 4)
    assert caught.value.code == "out_of_range"
    assert tier.local_path("a") is None


def test_an_incomplete_tier_is_refused() -> None:
    class Incomplete:
        def capabilities(self) -> sr.TierCapabilities:
            return sr.TierCapabilities()

    with pytest.raises(TypeError, match="no get method"):
        sr.Store.create_in(Incomplete())  # type: ignore[arg-type]


def test_a_memory_tier_tells_what_is_missing_and_what_changed() -> None:
    tier = sr.MemoryTier()
    with pytest.raises(sr.StoreError):
        tier.get("absent")
    (read,) = tier.take_missing_reads()
    assert (read.key, read.range) == ("absent", None)
    assert tier.take_missing_reads() == []
    tier.seed("a", b"12345")
    tier.seed_range("b", 2, 10, b"xy")
    assert tier.get_range("b", 2, 2) == b"xy"
    assert tier.take_writes() == []
    tier.put("a", b"new", if_none_match=False)
    tier.cas("a", b"new", b"newer")
    tier.remove("a")
    put, cas, remove = tier.take_writes()
    assert (put.op, put.key, put.data, put.if_none_match) == ("put", "a", b"new", False)
    assert (cas.op, cas.data, cas.expected) == ("cas", b"newer", b"new")
    assert (remove.op, remove.data, remove.expected) == ("remove", None, None)


def test_a_mirror_gives_what_a_store_misses(
    served: tuple[sr.Store, str], tmp_path: Path
) -> None:
    origin, url = served
    target = origin.refs("main")["x"].target
    messages: list[str] = []
    sources: list[sr.Source] = [
        sr.HttpSource("http://127.0.0.1:1", connect_timeout=0.2),
        sr.HttpSource(url),
    ]
    store = sr.Store.create(tmp_path / "s", sources=sources, progress=messages.append)
    assert store.sources == sources
    assert store.fetch(target).read_bytes() == origin.get(target)
    assert any("127.0.0.1:1" in message for message in messages)
    folder = sr.FolderSource(tmp_path / "served", "reference")
    local = sr.Store.create(tmp_path / "t", sources=[folder])
    assert local.fetch(target).read_bytes() == origin.get(target)
    with pytest.raises(TypeError, match="FolderSource"):
        sr.Store.create(tmp_path / "u", sources=[url])  # type: ignore[list-item]


def test_many_objects_come_together(
    served: tuple[sr.Store, str], tmp_path: Path
) -> None:
    origin, url = served
    wanted = origin.objects()
    store = sr.Store.create(tmp_path / "s", sources=[sr.HttpSource(url)])
    store.fetch_many(wanted)
    assert set(store.objects()) == set(wanted)
    store.fetch_many([])
    absent = sr.Digest.parse("sha256:" + "0" * 64)
    with pytest.raises(sr.MissingObject, match=str(absent)):
        store.fetch_many([absent, *wanted])


def test_a_progress_callback_cannot_stop_the_store(
    served: tuple[sr.Store, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin, url = served
    target = origin.refs("main")["x"].target
    reported: list[object] = []
    monkeypatch.setattr(
        "sys.unraisablehook", lambda info: reported.append(info.exc_value)
    )

    def broken(message: str) -> None:
        raise ZeroDivisionError(message)

    store = sr.Store.create(
        tmp_path / "s",
        sources=[
            sr.HttpSource("http://127.0.0.1:1", connect_timeout=0.2),
            sr.HttpSource(url),
        ],
        progress=broken,
    )
    store.fetch(target)
    assert isinstance(reported[0], ZeroDivisionError)


def test_an_object_comes_from_its_own_url(
    served: tuple[sr.Store, str], tmp_path: Path
) -> None:
    _, url = served
    (tmp_path / "served" / "plain").write_bytes(b"plain")
    digest = sr.digest_of(b"plain")
    store = sr.Store.create(tmp_path / "s")
    with pytest.raises(sr.StoreError):
        store.fetch(digest, sr.OriginHint(digest, f"{url}/absent"))
    hint = sr.OriginHint(digest, f"{url}/plain")
    assert store.fetch(digest, hint).read_bytes() == b"plain"
    wrong = sr.digest_of(b"other")
    with pytest.raises(sr.StoreError):
        store.fetch(wrong, sr.OriginHint(wrong, f"{url}/plain"))


def test_an_http_tier_reads_a_store(served: tuple[sr.Store, str]) -> None:
    origin, url = served
    tier = sr.HttpTier(url, grant=sr.Grant([("x-key", "secret")]))
    assert tier.base_url == url
    assert tier.read_manifest() == origin.manifest
    assert tier.read_listing() == origin.build_listing()
    assert tier.get(sr.MANIFEST_NAME) == origin.manifest.encode()
    with pytest.raises(sr.MissingObject):
        tier.get("absent")
    assert "secret" not in repr(sr.Grant([("x-key", "secret")]))
    with pytest.raises(ValueError, match="connect_timeout"):
        sr.HttpTier(url, connect_timeout=-1)


def test_a_copy_that_a_mirror_has_can_go(
    served: tuple[sr.Store, str], tmp_path: Path
) -> None:
    origin, url = served
    target = origin.refs("main")["x"].target
    store = sr.Store.create(
        tmp_path / "s",
        sources=[sr.HttpSource(url)],
        source_limits=sr.SourceLimits(object_bytes=10_000),
        max_pack_entry_bytes=100_000,
    )
    store.fetch(target)
    assert store.state(target) == "present"
    assert store.evict(target, "all")
    assert not store.evict(target)
    assert store.fetch(target).read_bytes() == origin.get(target)
    with pytest.raises(ValueError, match="'loose_only', 'all'"):
        store.evict(target, "some")  # type: ignore[arg-type]


def test_a_source_cannot_send_more_than_its_limit(
    served: tuple[sr.Store, str], tmp_path: Path
) -> None:
    origin, url = served
    target = origin.refs("main")["x"].target
    limits = sr.SourceLimits(object_bytes=1, index_bytes=1)
    store = sr.Store.create(
        tmp_path / "s", sources=[sr.HttpSource(url)], source_limits=limits
    )
    with pytest.raises(sr.StoreError):
        store.fetch(target)


def test_a_tier_in_python_can_be_a_mirror(tmp_path: Path) -> None:
    class Small:
        """Has only what a tier must have."""

        def __init__(self, tier: DictTier) -> None:
            for name in ("capabilities", "get", "get_range", "head", "list"):
                setattr(self, name, getattr(tier, name))
            for name in ("put", "cas", "remove"):
                setattr(self, name, getattr(tier, name))

    full = DictTier()
    origin = sr.Store.create_in(full, namespaces=NAMESPACES)
    with origin.batch() as batch:
        digest = batch.put(b"data" * 50_000)
    small: sr.Tier = Small(full)  # type: ignore[assignment]
    for number, tier in enumerate([full, small]):
        store = sr.Store.create(tmp_path / f"s{number}", extra_tiers=[tier])
        assert store.get(digest) == b"data" * 50_000
        store = sr.Store.create(
            tmp_path / f"t{number}",
            extra_tiers=[tier],
            source_limits=sr.SourceLimits(object_bytes=10),
        )
        with pytest.raises(sr.StoreError):
            store.get(digest)
