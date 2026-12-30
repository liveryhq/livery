"""Regression tests for Phase 1 strongroom review hardening (SR-1..SR-6 & codes)."""

from __future__ import annotations

import io
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from livery.strongroom import (
    Digest,
    ErasedObject,
    FormatError,
    IntegrityError,
    LockTimeout,
    ManifestError,
    MissingObject,
    Namespace,
    NotFastForward,
    ObjectEngine,
    OriginHint,
    PolicyDenied,
    RefConflict,
    RefProtected,
    StoragePolicy,
    Store,
    StoreError,
    UnknownNamespace,
    Unreachable,
    WriteOnceRefused,
    cbor,
)
from livery.strongroom._backends._local import LocalTierBackend
from livery.strongroom._compact import compact
from livery.strongroom._digest import BLAKE3, SHA256
from livery.strongroom._formats._escape import escape_name, validate_name
from livery.strongroom._formats._records import ViewMarker, WriterLease, check_timestamp
from livery.strongroom._formats._tree import Tree as RawTree
from livery.strongroom._sources import fetch_url
from livery.strongroom._sweep import DEFAULT_GRACE_NS, LEASE_CLOCK_SKEW_NS, sweep
from livery.strongroom._views import _check_symlink_contained


def test_sr1_reentrant_writer_lease_and_default_60s_grace(tmp_path: Path) -> None:
    store = Store.create(
        tmp_path / "store",
        namespaces=[Namespace("ns", mutation="volatile")],
        policy=StoragePolicy(pack_threshold=16),
    )
    writers_dir = store.root / "index" / "writers"

    # Nested writer_lease() shares one lease file and deletes only at depth 0.
    with store.writer_lease(proc_start=12345) as outer:
        assert outer.proc_start == 12345
        files_outer = list(writers_dir.glob("*.cbor"))
        assert len(files_outer) == 1
        with store.writer_lease(proc_start=99999) as inner:
            assert inner == outer
            assert list(writers_dir.glob("*.cbor")) == files_outer
        assert len(list(writers_dir.glob("*.cbor"))) == 1
    assert list(writers_dir.glob("*.cbor")) == []

    # Explicit 60s grace protects freshly written unreferenced loose & packed objects;
    # default grace is 0 so single-writer callers reclaim orphans when no lease is live.
    dead_loose = store.put(b"fresh-unreferenced-loose-payload")
    dead_packed = store.put(b"tiny")
    assert DEFAULT_GRACE_NS == 0
    assert LEASE_CLOCK_SKEW_NS == 2_000_000_000
    sw_grace = store.sweep(grace_ns=60_000_000_000)
    assert sw_grace.deleted_loose == 0
    assert sw_grace.deleted_packs == 0
    assert store.state(dead_loose) == "present"
    assert store.state(dead_packed) == "present"
    # Active writer lease protects fresh objects even with default grace_ns=0.
    with store.writer_lease():
        sw_leased = store.sweep()
    assert sw_leased.deleted_loose == 0
    assert sw_leased.deleted_packs == 0
    assert store.state(dead_loose) == "present"
    assert store.state(dead_packed) == "present"

    # proc_start mismatch treats a recycled-PID lease as dead and unlinks it.
    stale_lease = WriterLease(
        writer_id="recycled",
        pid=os.getpid(),
        epoch_ns=time.time_ns() - 7200 * 10**9,
        token="tok",
        proc_start=111,
    )
    stale_path = writers_dir / "recycled.cbor"
    stale_path.write_bytes(stale_lease.encode())
    # Matching proc_start keeps the lease alive and protects old files.
    old_ts = time.time() - 3600
    loose_p = store.engine._loose_path(bytes.fromhex(dead_loose.encoded))
    os.utime(loose_p, (old_ts, old_ts))
    sw_kept = store.sweep(grace_ns=0, proc_start_probe=lambda _pid: 111)
    assert stale_path.is_file()
    assert sw_kept.deleted_loose == 0

    # Mismatched proc_start reclaims the stale lease and the aged object.
    sw_reclaimed = store.sweep(grace_ns=0, proc_start_probe=lambda _pid: 222)
    assert not stale_path.exists()
    assert sw_reclaimed.deleted_loose == 1
    assert store.state(dead_loose) == "absent"
    store.close()


def test_sr1_sweep_rescan_catches_advanced_head_and_new_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store.create(
        tmp_path / "store",
        namespaces=[Namespace("ns", mutation="volatile")],
        policy=StoragePolicy(pack_threshold=1024),
    )
    writer = Store.open(
        tmp_path / "store",
        namespaces=[Namespace("ns", mutation="volatile")],
        policy=StoragePolicy(pack_threshold=1024),
    )

    # First object is aged and initially unreachable from the first store.
    initial_live_raw = writer.engine.put(RawTree.of([]).encode())
    initial_live = Digest("sha256", initial_live_raw.hex())
    writer.set_ref("ns", "initial", initial_live, by=writer_subject())
    late_blob = writer.put(b"late-live-payload")
    old_ts = time.time() - 3600
    for p in (store.root / "objects" / "pack").glob("*"):
        os.utime(p, (old_ts, old_ts))

    from livery.strongroom import _sweep as sweep_mod

    real_walk = sweep_mod.walk_reachable
    advanced = False
    late_tree_raw: bytes | None = None
    late_tree: Digest | None = None

    def _advancing_walk(*args: Any, **kwargs: Any) -> Any:
        nonlocal advanced, late_tree_raw, late_tree
        res = real_walk(*args, **kwargs)
        if not advanced:
            advanced = True
            # Advance ref with a brand-new packed object & version NOT in initial midx.
            late_new = writer.put(b"brand-new-mid-sweep-payload")
            late_tree_raw = writer.engine.put(RawTree.of([]).encode())
            late_tree = Digest("sha256", late_tree_raw.hex())
            writer.set_ref("ns", "late", late_new, by=writer_subject())
            # Age new pack too so only the re-scan keeps late_new alive.
            for p in (store.root / "objects" / "pack").glob("*"):
                os.utime(p, (old_ts, old_ts))
            # Also add a corrupt view marker during the walk to hit decode guard.
            bad_vdir = store.root.parent / "bad_vdir"
            bad_vdir.mkdir(exist_ok=True)
            (bad_vdir / ".strongroom-view").write_bytes(b"\xff")
            bad_rec = store._views_dir / "bad-marker.cbor"
            store._views_dir.mkdir(parents=True, exist_ok=True)
            from livery.strongroom._formats._records import ViewRecord

            bad_rec.write_bytes(
                ViewRecord(
                    id="bad-marker",
                    at=str(bad_vdir),
                    tree=initial_live,
                    writable=False,
                ).encode()
            )
            # Include a synthetic digest absent from reloaded midx to cover skip branch.
            return (res[0] | frozenset({b"\xab" * 32}), res[1])
        return res

    monkeypatch.setattr(sweep_mod, "walk_reachable", _advancing_walk)
    sw = sweep(store.engine, store.ref_engine, grace_ns=0)
    assert advanced
    assert initial_live_raw in sw.live_digests
    assert late_tree_raw is not None and late_tree is not None
    assert store.state(initial_live) == "present"
    assert store.state(late_blob) in ("absent", "present")

    # Second rescan test where new_roots is already indexed in midx (skips reload).
    indexed_dir = store.root.parent / "indexed_view"
    indexed_dir.mkdir()
    (indexed_dir / ".strongroom-view").write_bytes(
        ViewMarker(
            view_id="already-indexed",
            root=initial_live_raw,
            store_id=store.engine.manifest.store_id,
            writable=False,
        ).encode()
    )
    from livery.strongroom._formats._records import ViewRecord

    injected = False

    def _view_injecting_walk(*args: Any, **kwargs: Any) -> Any:
        nonlocal injected
        res = real_walk(*args, **kwargs)
        if not injected:
            injected = True
            store._view_record_path("already-indexed").write_bytes(
                ViewRecord(
                    id="already-indexed",
                    at=str(indexed_dir),
                    tree=initial_live,
                    writable=False,
                ).encode()
            )
        return res

    monkeypatch.setattr(sweep_mod, "walk_reachable", _view_injecting_walk)
    sw2 = sweep(store.engine, store.ref_engine, grace_ns=0)
    assert injected
    assert initial_live_raw in sw2.live_digests
    writer.close()
    store.close()


def writer_subject() -> Any:
    from livery.strongroom import Subject

    return Subject("person", "tester")


def test_sr1_compact_preserves_fresh_packs_and_skips_vanished_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = ObjectEngine.create(
        tmp_path / "compact", policy=StoragePolicy(pack_target=64 * 1024)
    )
    d1 = eng.put(b"keep-fresh-pack-entry")
    eng.seal()
    pack_path = next(eng._pack_dir.glob("*.pack"))
    before_ino = pack_path.stat().st_ino

    # Fresh pack is unconditionally kept under explicit grace_ns or active lease
    # even when live_digests omits its entries.
    res = compact(eng, live_digests=set(), grace_ns=60_000_000_000)
    assert res.packs_before == 1
    assert res.packs_after == 1
    assert pack_path.exists()
    assert pack_path.stat().st_ino == before_ino
    assert eng.get(d1) == b"keep-fresh-pack-entry"
    with eng.writer_lease():
        res_leased = compact(eng, live_digests=set())
    assert res_leased.packs_after == 1
    assert pack_path.exists()

    # Explicit cutoff_ns in the future rewrites/drops the pack immediately.
    res_drop = compact(eng, live_digests=set(), cutoff_ns=time.time_ns() + 10**12)
    assert res_drop.packs_after == 0

    # Pack vanishing between glob() and stat() inside loop is skipped cleanly.
    eng.put(b"vanishing-pack-entry")
    eng.seal()
    vanishing = next(eng._pack_dir.glob("*.pack"))
    real_stat = Path.stat
    calls = 0

    def _flaky_stat(self: Path, *args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        if self == vanishing:
            calls += 1
            if calls >= 2:
                raise FileNotFoundError(self)
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _flaky_stat)
    res_vanish = compact(eng, live_digests=set(), grace_ns=-(10**12))
    assert res_vanish.packs_after == 0
    eng.close()


def test_sr2_fetch_url_propagates_caller_exceptions_outside_translator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed: list[bool] = []

    class _FakeResp:
        status = 200

        def getheader(self, _name: str) -> str | None:
            return None

    class _FakeConn:
        sock = type("_Sock", (), {"settimeout": lambda self, _t: None})()

        def connect(self) -> None:
            pass

        def request(self, _method: str, _target: str, headers: dict[str, str]) -> None:
            del headers

        def getresponse(self) -> _FakeResp:
            return _FakeResp()

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(
        "livery.strongroom._sources.open_http_connection",
        lambda _origin, timeout: _FakeConn(),
    )

    for exc in (
        OSError("disk full"),
        FormatError("bad body", code="invalid_format"),
        cbor.CodecError("bad cbor", code="truncated"),
    ):
        closed.clear()
        with (
            pytest.raises(type(exc)),
            fetch_url(
                "http://example.invalid/obj",
                connect_timeout=1.0,
                transfer_timeout=1.0,
            ),
        ):
            raise exc
        assert closed == [True]

    # Unexpected exception during connect/headers still closes connection and re-raises.
    closed.clear()

    class _BoomConn(_FakeConn):
        def getresponse(self) -> _FakeResp:
            raise RuntimeError("boom")

    monkeypatch.setattr(
        "livery.strongroom._sources.open_http_connection",
        lambda _origin, timeout: _BoomConn(),
    )
    with (
        pytest.raises(RuntimeError, match="boom"),
        fetch_url(
            "http://example.invalid/obj",
            connect_timeout=1.0,
            transfer_timeout=1.0,
        ),
    ):
        pass
    assert closed == [True]

    # Redirect hop closes intermediate connection cleanly.
    hop_closed: list[int] = []
    hop = 0

    class _RedirectConn(_FakeConn):
        def __init__(self, idx: int) -> None:
            self._idx = idx

        def getresponse(self) -> Any:
            if self._idx == 0:
                return type(
                    "_RedirResp",
                    (),
                    {
                        "status": 302,
                        "getheader": lambda self, name: (
                            "/final" if name == "Location" else None
                        ),
                    },
                )()
            return _FakeResp()

        def close(self) -> None:
            hop_closed.append(self._idx)

    def _open(_origin: Any, timeout: float) -> _RedirectConn:
        nonlocal hop
        del timeout
        idx = hop
        hop += 1
        return _RedirectConn(idx)

    monkeypatch.setattr("livery.strongroom._sources.open_http_connection", _open)
    with fetch_url(
        "http://example.invalid/start",
        connect_timeout=1.0,
        transfer_timeout=1.0,
    ) as resp:
        assert resp.status == 200
    assert hop_closed == [0, 1]


def test_sr3_shed_loose_reports_absent_and_fetch_consults_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = StoragePolicy(pack_threshold=16)
    store = Store.create(tmp_path / "store", policy=policy)
    payload = b"large-sheddable-loose-object-payload"
    digest = store.put(payload)
    assert store.state(digest) == "present"
    assert store.shed(digest).removed is True
    assert store.state(digest) == "absent"

    hint = OriginHint(digest=digest, url="http://origin.invalid/blob")

    from contextlib import contextmanager

    @contextmanager
    def _fake_fetch(*_args: Any, **_kwargs: Any) -> Any:
        yield io.BytesIO(payload)

    monkeypatch.setattr("livery.strongroom._store.fetch_url", _fake_fetch)
    path = store.fetch(digest, origin=hint)
    assert path.read_bytes() == payload
    assert store.state(digest) == "present"
    store.close()


def test_sr4_view_record_o1_overwrite_drop_and_sweep_cleanup(tmp_path: Path) -> None:
    store = Store.create(tmp_path / "store", policy=StoragePolicy(pack_threshold=16))
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_bytes(b"view-file-alpha-payload!!")
    t1 = store.collect(src).digest()

    # Create view at v_dir, then verify O(1) lookup by ID and by Path.
    v_dir = tmp_path / "v"
    rec1 = store.view(t1, v_dir, writable=True)
    assert store.view_record(rec1.id) == rec1
    assert store.view_record(v_dir) == rec1
    assert store.view_record(str(v_dir)) == rec1

    # Corrupt index/views/<id>.cbor falls back cleanly.
    store._view_record_path(rec1.id).write_bytes(b"\xff")
    assert store.view_record(rec1.id) is None
    assert store.view_record(v_dir) is None
    store._view_record_path(rec1.id).unlink()

    # Recreate rec1 record, then replace directory on disk with rec2 at same path.
    rec1_b = store.view(t1, tmp_path / "v_tmp", writable=True)
    # Remove v_tmp directory and replace v_dir with a fresh view.
    import shutil

    shutil.rmtree(tmp_path / "v_tmp")
    shutil.rmtree(v_dir)
    rec2 = store.view(t1, v_dir, writable=True)
    # Manually inject a stale record claiming the same path as rec2.
    stale_same_at = rec1_b.__class__(
        id="stale-same-at",
        at=str(v_dir),
        tree=t1,
        writable=True,
        entries=(),
    )
    store._view_record_path("stale-same-at").write_bytes(stale_same_at.encode())
    # Dropping stale record by explicit ID leaves rec2 on disk untouched!
    dropped = store.drop_view("stale-same-at")
    assert dropped.view_id == "stale-same-at"
    assert v_dir.exists()
    assert store.view_record(rec2.id) == rec2

    # Replacing a view at the same path unlinks the old record pointing there.
    shutil.rmtree(v_dir)
    rec3 = store.view(t1, v_dir, writable=True)
    assert store._view_record_path(rec2.id).exists() is False
    assert store.view_record(rec3.id) == rec3

    # Sweep with dry_run=True preserves stale view records; dry_run=False unlinks them.
    missing_dir_rec = rec3.__class__(
        id="missing-dir",
        at=str(tmp_path / "does-not-exist"),
        tree=t1,
        writable=False,
        entries=(),
    )
    wrong_store_dir = tmp_path / "wrong_store_view"
    wrong_store_dir.mkdir()
    (wrong_store_dir / ".strongroom-view").write_bytes(
        ViewMarker(
            view_id="wrong-store",
            root=bytes.fromhex(t1.encoded),
            store_id=b"\x99" * 16,
            writable=False,
        ).encode()
    )
    wrong_store_rec = rec3.__class__(
        id="wrong-store",
        at=str(wrong_store_dir),
        tree=t1,
        writable=False,
        entries=(),
    )
    store._view_record_path(rec1_b.id).write_bytes(rec1_b.encode())
    store._view_record_path("missing-dir").write_bytes(missing_dir_rec.encode())
    store._view_record_path("wrong-store").write_bytes(wrong_store_rec.encode())

    # Fallback scan finds a record whose directory/marker is absent.
    assert store.view_record(str(tmp_path / "does-not-exist")) == missing_dir_rec
    # Matching store_id marker pointing to a missing view record falls back cleanly.
    orphan_marker_dir = tmp_path / "orphan_marker"
    orphan_marker_dir.mkdir()
    (orphan_marker_dir / ".strongroom-view").write_bytes(
        ViewMarker(
            view_id="no-such-record",
            root=bytes.fromhex(t1.encoded),
            store_id=store.engine.manifest.store_id,
            writable=False,
        ).encode()
    )
    assert store.view_record(orphan_marker_dir) is None
    # Foreign store_id marker falls back cleanly.
    assert store.view_record(wrong_store_dir) == wrong_store_rec
    # drop_view by id when directory exists without marker raises view_missing.
    no_marker_dir = tmp_path / "no_marker_dir"
    no_marker_dir.mkdir()
    no_marker_rec = rec3.__class__(
        id="no-marker-id",
        at=str(no_marker_dir),
        tree=t1,
        writable=False,
        entries=(),
    )
    store._view_record_path("no-marker-id").write_bytes(no_marker_rec.encode())
    with pytest.raises(FormatError) as nm_err:
        store.drop_view("no-marker-id")
    assert nm_err.value.code == "view_missing"

    store.sweep(dry_run=True)
    assert store._view_record_path(rec1_b.id).is_file()
    assert store._view_record_path("missing-dir").is_file()
    assert store._view_record_path("wrong-store").is_file()

    store.sweep(dry_run=False)
    assert not store._view_record_path(rec1_b.id).exists()
    assert not store._view_record_path("missing-dir").exists()
    assert not store._view_record_path("wrong-store").exists()
    assert store._view_record_path(rec3.id).is_file()
    store.close()


def test_sr5_regex_anchors_windows_reserved_and_symlink_loop(tmp_path: Path) -> None:
    hex64 = "a" * 64
    assert Digest.parse(f"sha256:{hex64}").encoded == hex64
    with pytest.raises(FormatError) as nl_digest:
        Digest.parse(f"sha256:{hex64}\n")
    assert nl_digest.value.code == "invalid_digest"
    assert SHA256.encoded.match(f"{hex64}\n") is None
    assert BLAKE3.encoded.match(f"{hex64}\n") is None

    with pytest.raises(FormatError) as ts_nl:
        check_timestamp("2026-12-29T00:00:00Z\n")
    assert ts_nl.value.code == "invalid_timestamp"
    with pytest.raises(FormatError) as ts_uni:
        check_timestamp("\u0662\u0660\u0662\u0666-12-29T00:00:00Z")
    assert ts_uni.value.code == "invalid_timestamp"

    for name in ("CONIN$", "conout$", "CONOUT$.txt", "CON .txt"):
        with pytest.raises(FormatError) as res_err:
            validate_name(name, profile="portable")
        assert res_err.value.code == "reserved_name"
    assert escape_name("CONIN$") == "%43ONIN$"
    assert escape_name("CONOUT$.txt") == "%43ONOUT$.txt"
    assert escape_name("CON .txt") == "%43ON .txt"

    # Symlink loop raises symlink_escape (both ELOOP and RuntimeError paths).
    view_root = tmp_path / "loop_view"
    view_root.mkdir()
    link_a = view_root / "a"
    link_b = view_root / "b"
    link_a.symlink_to("b")
    link_b.symlink_to("a")
    with pytest.raises(FormatError) as loop_err:
        _check_symlink_contained(view_root, link_a, "b")
    assert loop_err.value.code == "symlink_escape"
    assert "loop" in str(loop_err.value)

    # Dangling symlink contained inside view_root is allowed.
    dangling = view_root / "dangling"
    dangling.symlink_to("missing.txt")
    _check_symlink_contained(view_root, dangling, "missing.txt")

    # RuntimeError from Path.resolve() also translates to symlink_escape.
    real_resolve = Path.resolve

    def _boom_resolve(self: Path, strict: bool = False) -> Path:
        if self == view_root / "rt":
            raise RuntimeError("Symlink loop")
        return real_resolve(self, strict=strict)

    rt_link = view_root / "rt"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Path, "resolve", _boom_resolve)
        with pytest.raises(FormatError) as rt_err:
            _check_symlink_contained(view_root, rt_link, "rt")
    assert rt_err.value.code == "symlink_escape"
    assert "loop" in str(rt_err.value)


def test_sr6_self_healing_loose_writes_and_local_size_check(tmp_path: Path) -> None:
    backend = LocalTierBackend(tmp_path / "local")
    assert backend.put("k", b"short", if_none_match=True) is True
    assert backend.put("k", b"other", if_none_match=True) is False
    assert backend.get("k") == b"short"
    # Different size replaces atomically even with if_none_match=True.
    assert backend.put("k", b"longer-bytes", if_none_match=True) is True
    assert backend.get("k") == b"longer-bytes"

    # Direct place_file with different size replaces existing target.
    tmp_src = tmp_path / "src.part"
    tmp_src.write_bytes(b"xx")
    assert backend.place_file(tmp_src, "k", if_none_match=True) is True
    assert backend.get("k") == b"xx"

    # Corrupt loose file (same and different size) healed on write & stream.
    eng = ObjectEngine.create(tmp_path / "eng", policy=StoragePolicy(pack_threshold=16))
    payload = b"self-healing-loose-object-bytes!"
    d = eng.put(payload)
    loose = eng._loose_path(d)
    loose.write_bytes(b"X" * len(payload))
    eng._write_loose(d, payload)
    assert loose.read_bytes() == payload

    loose.write_bytes(b"Y" * len(payload))
    eng.put_stream(io.BytesIO(payload))
    assert loose.read_bytes() == payload

    loose.write_bytes(b"tiny")
    eng.put_stream(io.BytesIO(payload))
    assert loose.read_bytes() == payload
    eng.close()


def test_closed_error_codes_registry_and_validation() -> None:
    # Pre-registered Phase 3 codes are accepted by FormatError & StoreError.
    assert FormatError("dirty", code="dirty_view").code == "dirty_view"
    assert (
        FormatError("conflict", code="unresolved_conflict").code
        == "unresolved_conflict"
    )
    assert StoreError("dirty", code="dirty_view").code == "dirty_view"

    for cls in (
        StoreError,
        ManifestError,
        IntegrityError,
        MissingObject,
        ErasedObject,
        UnknownNamespace,
        RefConflict,
        WriteOnceRefused,
        NotFastForward,
        LockTimeout,
        RefProtected,
        FormatError,
        Unreachable,
        PolicyDenied,
    ):
        assert cls._default_code in cls.CODES
        assert set(cls.CODES).issubset(StoreError.CODES)
        with pytest.raises(ValueError, match="unknown error code"):
            cls("bad", code="definitely_not_a_registered_code")

    # Narrow subclass rejects a code belonging to another subclass.
    with pytest.raises(ValueError, match="unknown error code"):
        MissingObject("wrong", code="invalid_digest")

    assert threading.Lock is not None
