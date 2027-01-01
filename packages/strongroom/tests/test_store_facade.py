"""Tests for the `Store` facade and remote packed-source `Range` fetches."""

from __future__ import annotations

import functools
import http.server
import io
import threading
from pathlib import Path

import pytest

from livery.strongroom import (
    Digest,
    Entry,
    ErasedObject,
    FolderSource,
    FormatError,
    HttpSource,
    IntegrityError,
    Link,
    ManifestError,
    MissingObject,
    Namespace,
    OriginHint,
    StoragePolicy,
    Store,
    Subject,
    Tree,
    check_timestamp,
    digest_of,
    testing,
)
from livery.strongroom._backends._local import LocalTierBackend
from livery.strongroom._compact import compact
from livery.strongroom._objects import ObjectEngine


def test_store_facade_lifecycle_refs_views_and_errors(tmp_path: Path) -> None:
    ns = Namespace("tools", "volatile", merge="lww", history="none", durability="os")
    with pytest.raises(FormatError):
        Namespace("bad/name")
    with pytest.raises(FormatError):
        Namespace("ok", mutation="bogus")  # type: ignore[arg-type]
    with pytest.raises(FormatError):
        Namespace("ok", merge="bogus")  # type: ignore[arg-type]
    with pytest.raises(FormatError):
        Namespace("ok", history="bogus")  # type: ignore[arg-type]
    with pytest.raises(FormatError):
        Namespace("ok", durability="bogus")  # type: ignore[arg-type]
    with pytest.raises(ManifestError):
        Store.create(tmp_path / "bad", algorithm="md5")
    with pytest.raises(ManifestError):
        Store.open(tmp_path / "missing")

    # Subject and timestamp validation.
    with pytest.raises(FormatError):
        Subject("bogus", "x")  # type: ignore[arg-type]
    with pytest.raises(FormatError):
        Subject("person", "")
    assert check_timestamp("2026-12-24T10:00:00Z") == "2026-12-24T10:00:00Z"
    with pytest.raises(FormatError):
        check_timestamp("not-a-timestamp")
    with pytest.raises(FormatError):
        check_timestamp("2026-13-45T99:99:99Z")
    with pytest.raises(FormatError):
        check_timestamp("2026-12-24T10:00:00.123Z")
    with pytest.raises(FormatError):
        check_timestamp("2026-12-24T10:00:00+00:00")
    with pytest.raises(FormatError):
        check_timestamp("2026-12-24t10:00:00z")

    store = Store.create(tmp_path / "store", namespaces=[ns])
    d1 = store.put(b"alpha")
    landed = store.land(io.BytesIO(b"beta"))
    assert landed.fresh is True
    assert store.land(b"beta").fresh is False
    with pytest.raises(IntegrityError):
        store.land(b"gamma", expected=d1)
    assert store.state(d1) == "present"
    assert store.state(digest_of(b"absent")) == "absent"
    assert store.get(d1) == b"alpha"
    with store.open_stream(d1) as stream:
        assert stream.read() == b"alpha"
    assert store.path(d1).read_bytes() == b"alpha"

    # Refs and RefRecord metadata round-trip.
    by = Subject("person", "willem")
    rec = store.set_ref("tools", "a", d1, by=by, meta={"note": "first"})
    assert rec.digest == d1
    assert store.ref("tools", "a") == d1
    assert store.refs("tools") == ["a"]
    loaded = store.record("tools", "a")
    assert loaded is not None and loaded.meta == {"note": "first"}
    d2 = store.put(b"second-val")
    store.set_ref("tools", "a", d2, by=by)
    loaded2 = store.record("tools", "a")
    assert loaded2 is not None and loaded2.previous == d1 and loaded2.meta == {}
    head_file = store.root / "refs" / "tools"
    assert len(head_file.read_bytes()) == 32
    head_ver = store.ref_engine.head_version("tools")
    assert head_ver is not None and "ref_meta" in head_ver.attachments
    assert all(k != "ref_meta" for k, _ in head_ver.headers)
    store.drop_ref("tools", "a")
    assert store.ref("tools", "a") is None
    assert store.record("tools", "a") is None

    # Tree / Entry / Link CBOR round-trip and views.
    tree = Tree.of(
        [
            Entry("hello.txt", "blob", d1, 5),
            Entry("run.sh", "blob", landed.digest, 4, executable=True),
            Link("latest.txt", "hello.txt"),
        ]
    )
    tree_bytes = tree.encode()
    tree_d = store.put(tree_bytes)
    assert Tree.decode(tree_bytes) == tree
    assert tree.digest() == tree_d
    store.set_ref("tools", "tree", tree_d, by=by)

    v_at = tmp_path / "view"
    v_rec = store.view(tree_d, v_at, writable=True)
    assert v_rec.tree == tree_d
    assert store.view_record(v_at) == v_rec
    assert len(store.views()) == 1
    assert (v_at / "hello.txt").read_bytes() == b"alpha"
    collected = store.collect(v_at, executable=("run.sh",))
    assert store.prefetch(collected.digest()) == 1
    drop_rep = store.drop_view(v_at)
    assert drop_rep.view_id == v_rec.id
    assert not v_at.exists()

    # Sweep, compact, scrub, erase.
    store.put(b"orphan-blob")
    sw = store.sweep()
    assert sw.reachable_objects >= 1
    store.compact(train_dict=False)
    scrub = store.scrub()
    assert scrub.corrupt == ()
    store.erase(landed.digest, by=by, reason="test")
    assert store.state(landed.digest) == "erased"
    with pytest.raises(ErasedObject):
        store.fetch(landed.digest)

    # Re-open existing store and run conformance kit.
    store.close()
    reopened = Store.open(tmp_path / "store", namespaces=[ns])
    assert reopened.ref("tools", "tree") == tree_d
    reopened.close()

    scenarios = testing.load_scenarios()
    assert scenarios
    testing.run_scenario(scenarios[0], tmp_path / "conf")


def test_remote_packed_source_fetch_local_and_http(tmp_path: Path) -> None:
    origin_dir = tmp_path / "origin"
    origin = ObjectEngine.create(origin_dir, policy=StoragePolicy(min_savings_pct=100))
    p_plain = origin.put(b"plain packed payload " * 10)
    p_v1 = origin.put(b"line one\nline two\nline three\n" * 40)
    p_v2 = origin.put(b"line one\nline two\nline FOUR\n" * 40)
    origin.seal()
    # Build a pack with dict/delta entries too.
    origin_dict_dir = tmp_path / "origin_dict"
    origin_dict = ObjectEngine.create(origin_dict_dir)
    d_base = origin_dict.put(b"common prefix data " * 60)
    d_target = origin_dict.put(b"common prefix data " * 60 + b"tail!")
    d_smalls = [
        origin_dict.put(f"item-{i}-shared-template-body".encode()) for i in range(12)
    ]
    origin_dict.seal()
    compact(
        origin_dict, train_dict=True, delta_pairs={d_target: d_base}, dict_size=4096
    )
    origin_dict.write_listing()
    origin.write_listing()

    # 1. LocalTierBackend / FolderSource (list_prefix=True) fetches packed entry.
    client_local = Store.create(
        tmp_path / "client_local",
        sources=[FolderSource(origin_dir)],
    )
    assert client_local.fetch(Digest("sha256", p_plain.hex())).read_bytes() == (
        b"plain packed payload " * 10
    )
    assert client_local.fetch(Digest("sha256", p_v1.hex())).read_bytes() == (
        b"line one\nline two\nline three\n" * 40
    )
    client_local.close()

    # 2. HttpSource (list_prefix=False, uses listing.cbor + Range) over dict+delta pack.
    handler = functools.partial(
        http.server.SimpleHTTPRequestHandler, directory=str(origin_dict_dir)
    )

    class _RangeHandler(http.server.SimpleHTTPRequestHandler):
        def do_GET(self) -> None:
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                path = Path(self.translate_path(self.path))
                if not path.is_file():
                    self.send_response(404)
                    self.end_headers()
                    return
                spec = rng.removeprefix("bytes=").split("-", 1)
                start = int(spec[0])
                end = int(spec[1])
                data = path.read_bytes()[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            super().do_GET()

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    del handler
    httpd = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0),
        functools.partial(_RangeHandler, directory=str(origin_dict_dir)),
    )
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        skips: list[str] = []
        client_http = Store.create(
            tmp_path / "client_http",
            sources=[HttpSource(f"http://127.0.0.1:{port}")],
            progress=skips.append,
        )
        assert client_http.fetch(Digest("sha256", d_target.hex())).read_bytes() == (
            b"common prefix data " * 60 + b"tail!"
        )
        assert client_http.fetch(Digest("sha256", d_smalls[0].hex())).read_bytes() == (
            b"item-0-shared-template-body"
        )
        # Missing object records HTTP 404 skip and raises MissingObject.
        missing = digest_of(b"nope")
        with pytest.raises(MissingObject):
            client_http.fetch(missing)
        assert any("HTTP 404" in msg for msg in skips)
        client_http.close()

        # OriginHint works when online and is skipped when offline.
        hint_target = origin_dict_dir / "hint.bin"
        hint_target.write_bytes(b"origin-bytes")
        hint = OriginHint(
            digest_of(b"origin-bytes"), f"http://127.0.0.1:{port}/hint.bin"
        )
        off = Store.create(tmp_path / "off", offline=True, sources=[hint])
        with pytest.raises(MissingObject):
            off.fetch(hint.digest)
        on = Store.create(tmp_path / "on", offline=False, sources=[hint])
        assert on.fetch(hint.digest).read_bytes() == b"origin-bytes"
        off.close()
        on.close()
    finally:
        httpd.shutdown()
        httpd.server_close()

    # Suppress unused warning on p_v2 / LocalTierBackend import.
    assert p_v2 != p_v1
    assert LocalTierBackend(origin_dir).capabilities.list_prefix is True
    origin.close()
    origin_dict.close()


def test_store_drop_unseals_views_and_store_and_handles_edges(tmp_path: Path) -> None:
    from livery.strongroom import ViewRecord, _rungs

    assert Store.drop(tmp_path / "absent") is False

    # Prepare a small directory with a subdir blob and an executable.
    src_dir = tmp_path / "src"
    (src_dir / "bin").mkdir(parents=True)
    exe = src_dir / "bin" / "tool"
    exe.write_bytes(b"#!/bin/sh\necho hi\n")
    exe.chmod(0o755)
    (src_dir / "README").write_bytes(b"hello")

    st1 = Store.create(tmp_path / "st1")
    tree = st1.collect(src_dir)
    tree_d = tree.digest()
    v1 = tmp_path / "v1"
    v_gone = tmp_path / "v_gone"
    st1.view(tree_d, v1, writable=False)
    st1.view(tree_d, v_gone, writable=False)
    _rungs.remove_tree(v_gone)
    assert not v_gone.exists()

    # Corrupt view record is skipped; unowned directory is left untouched.
    unowned = tmp_path / "unowned"
    unowned.mkdir()
    (st1._views_dir / "corrupt.cbor").write_bytes(b"\xff")
    fake_rec = ViewRecord(
        id="fake-id",
        at=str(unowned),
        tree=tree_d,
        writable=False,
        entries=(),
    )
    (st1._views_dir / "fake-id.cbor").write_bytes(fake_rec.encode())
    st1.close()

    assert Store.drop(tmp_path / "st1") is True
    assert not (tmp_path / "st1").exists()
    assert not v1.exists()
    assert unowned.is_dir()

    # views=False leaves tracked view intact; dropping the view directly unseals it.
    st2 = Store.create(tmp_path / "st2")
    tree2 = st2.collect(src_dir)
    view_two = tmp_path / "view-two"
    st2.view(tree2.digest(), view_two, writable=False)
    st2.close()
    assert Store.drop(tmp_path / "st2", views=False) is True
    assert not (tmp_path / "st2").exists()
    assert view_two.is_dir()
    assert Store.drop(view_two) is True
    assert not view_two.exists()

    # Dropping a plain file removes it cleanly.
    plain = tmp_path / "plain.bin"
    plain.write_bytes(b"x")
    assert Store.drop(plain) is True
    assert not plain.exists()


def test_store_open_upgrades_pre_freeze_midx_refs_and_views(tmp_path: Path) -> None:
    from livery.strongroom import ViewRecord, cbor
    from livery.strongroom._formats._prolly import SCHEMA_REFS
    from livery.strongroom._formats._version import Version
    from livery.strongroom._prolly_map import build_from_sorted

    root = tmp_path / "legacy"
    namespaces = [
        Namespace("tools"),
        Namespace("plain"),
        Namespace("attached"),
        Namespace("already32"),
        Namespace("corrupt"),
    ]
    st = Store.create(root, namespaces=namespaces)
    d1 = st.put(b"packed-one")
    d2 = st.put(b"packed-two")
    empty_tree = build_from_sorted(st.ref_engine._blocks, [], schema_id=SCHEMA_REFS)
    dep = "sha256:" + "a" * 64
    legacy_ver_d = st.engine.put(
        Version(
            tree=empty_tree,
            parents=(),
            headers=(
                ("other", "kept"),
                (
                    "ref_meta",
                    {
                        "k1": [
                            str(d1),
                            "code",
                            "sha256:" + "b" * 64,
                            "2026-12-29T00:00:00Z",
                            {"deployment": dep},
                            None,
                        ],
                        "k2": [
                            str(d2),
                            "person",
                            "dev",
                            "2026-12-29T00:00:00Z",
                            {},
                            str(d1),
                        ],
                        "k3": [
                            str(d1),
                            "person",
                            "dev",
                            "2026-12-29T00:00:00Z",
                            {},
                            None,
                        ],
                        "skip": "bad",
                    },
                ),
            ),
        ).encode()
    )
    plain_ver_d = st.engine.put(Version(tree=empty_tree, parents=()).encode())
    attached_ver_d = st.engine.put(
        Version(
            tree=empty_tree,
            parents=(),
            attachments={"ref_meta": empty_tree},
        ).encode()
    )
    st.engine.seal()
    st.close()

    # Overwrite index/midx with invalid bytes to simulate pre-freeze 65536-entry fanout.
    (root / "index" / "midx").write_bytes(b"legacy-midx")

    # Populate refs/: 65-byte hex+newline, 64-byte hex, 32-byte raw, dot, lock, corrupt.
    refs_dir = root / "refs"
    refs_dir.mkdir(parents=True, exist_ok=True)
    (refs_dir / "tools").write_bytes((legacy_ver_d.hex() + "\n").encode("ascii"))
    (refs_dir / "plain").write_bytes(plain_ver_d.hex().encode("ascii"))
    (refs_dir / "attached").write_bytes((attached_ver_d.hex() + "\n").encode("ascii"))
    (refs_dir / "already32").write_bytes(plain_ver_d)
    (refs_dir / ".ignore").write_bytes(b"ignored")
    (refs_dir / "tools.lock").write_bytes(b"locked")
    (refs_dir / "corrupt").write_bytes(b"not-a-ref!")

    # Populate index/views/: one legacy string tree and one bstr(32) tree.
    views_dir = root / "index" / "views"
    views_dir.mkdir(parents=True, exist_ok=True)
    (views_dir / "v-legacy.cbor").write_bytes(
        cbor.encode(
            {
                "id": "v-legacy",
                "at": str(tmp_path / "v1"),
                "tree": str(d1),
                "writable": False,
                "entries": [],
            }
        )
    )
    (views_dir / "v-new.cbor").write_bytes(
        ViewRecord(
            id="v-new",
            at=str(tmp_path / "view-two"),
            tree=d2,
            writable=False,
            entries=(),
        ).encode()
    )

    reopened = Store.open(root, namespaces=namespaces)
    assert reopened.get(d1) == b"packed-one"
    assert len((refs_dir / "tools").read_bytes()) == 32
    assert len((refs_dir / "plain").read_bytes()) == 32
    assert reopened.ref("tools", "k1") is None
    head_ver = reopened.ref_engine.head_version("tools")
    assert head_ver is not None
    assert "ref_meta" in head_ver.attachments
    assert head_ver.headers == (("other", "kept"),)
    # Write matching ref tree entries so Store.record() returns upgraded metadata.
    ref_tree = build_from_sorted(
        reopened.ref_engine._blocks,
        [
            (b"k1", bytes.fromhex(d1.encoded)),
            (b"k2", bytes.fromhex(d2.encoded)),
            (b"k3", bytes.fromhex(d1.encoded)),
        ],
        schema_id=SCHEMA_REFS,
    )
    new_ver_d = reopened.engine.put(
        Version(
            tree=ref_tree,
            parents=(),
            attachments=head_ver.attachments,
        ).encode()
    )
    reopened.engine.seal()
    (refs_dir / "tools").write_bytes(new_ver_d)
    assert reopened.ref("tools", "k1") == d1
    r1 = reopened.record("tools", "k1")
    assert r1 is not None and r1.meta == {"deployment": dep} and r1.previous is None
    r2 = reopened.record("tools", "k2")
    assert r2 is not None and r2.meta == {} and r2.previous == d1
    r3 = reopened.record("tools", "k3")
    assert r3 is not None and r3.meta == {} and r3.previous is None
    with pytest.raises(FormatError):
        reopened.ref("corrupt", "x")
    views = reopened.views()
    assert len(views) == 2
    assert {v.id: v.tree for v in views} == {"v-legacy": d1, "v-new": d2}
    reopened.close()

    # Opening a store whose refs/ directory is absent skips ref migration cleanly.
    import shutil

    shutil.rmtree(refs_dir)
    no_refs = Store.open(root, namespaces=namespaces)
    assert no_refs.ref("tools", "k1") is None
    no_refs.close()
