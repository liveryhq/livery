"""Regression tests covering Strongroom Phase 2 deduplication and safety fixes."""

from __future__ import annotations

import io
import os
import time
from pathlib import Path

import pytest

import livery.strongroom as strongroom
from livery.strongroom import (
    ALGORITHMS,
    Digest,
    FormatError,
    MissingObject,
    Namespace,
    PolicyDenied,
    RefConflict,
    Store,
    Subject,
    cbor,
    digest_of,
    digest_stream,
    fetch_url,
)
from livery.strongroom._compact import compact
from livery.strongroom._formats._annotation import Annotation, AnnotationRule
from livery.strongroom._formats._policy import NamespaceConfig, StoragePolicy
from livery.strongroom._formats._recipe import ChunkSeg, Recipe
from livery.strongroom._formats._tree import (
    KIND_BLOB,
    KIND_CONFLICT,
    KIND_TREE,
    ConflictTerm,
    Tree,
    TreeEntry,
)
from livery.strongroom._formats._version import Version
from livery.strongroom._locks import TokenLock
from livery.strongroom._objects import KIND_HINT_STRUCTURED, ObjectEngine
from livery.strongroom._refs import RefEngine
from livery.strongroom._sweep import sweep


def test_store_error_exports_and_error_codes_present() -> None:
    exported_store_errors = {
        name
        for name in strongroom.__all__
        if isinstance(getattr(strongroom, name), type)
        and issubclass(getattr(strongroom, name), strongroom.StoreError)
    }
    assert exported_store_errors == {
        "StoreError",
        "ManifestError",
        "IntegrityError",
        "MissingObject",
        "ErasedObject",
        "UnknownNamespace",
        "RefConflict",
        "WriteOnceRefused",
        "NotFastForward",
        "LockTimeout",
        "RefProtected",
        "FormatError",
        "Unreachable",
        "PolicyDenied",
    }

    assert MissingObject("gone").code == "object_missing"
    assert RefConflict("race").code == "ref_conflict"
    assert PolicyDenied("denied", status=403).code == "policy_denied"
    assert PolicyDenied("denied", status=403).status == 403
    assert FormatError("bad", code="invalid_digest").code == "invalid_digest"

    with pytest.raises(cbor.CodecError) as exc_info:
        cbor.decode(b"\x18\x01")
    assert exc_info.value.code == "not_shortest_form"
    assert str(exc_info.value)

    with pytest.raises(FormatError) as fmt_exc:
        Digest.parse("md5:" + "0" * 32)
    assert fmt_exc.value.code == "unknown_algorithm"


def test_blake3_store_and_single_digest_registry(tmp_path: Path) -> None:
    assert "blake3" in ALGORITHMS
    d_buf = digest_of(b"hello blake3", algorithm="blake3")
    d_stm = digest_stream(io.BytesIO(b"hello blake3"), algorithm="blake3")
    assert d_buf == d_stm
    assert Digest.parse(str(d_buf)) == d_buf

    st = Store.create(tmp_path / "b3", algorithm="blake3")
    landed = st.land(b"blake3 payload")
    assert landed.digest.algorithm == "blake3"
    assert st.get(landed.digest) == b"blake3 payload"
    st.close()


def test_fetch_url_strips_headers_on_https_downgrade_and_raises_policy_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[tuple[str, str, int], dict[str, str]]] = []

    class _FakeResp:
        def __init__(self, status: int, location: str | None = None) -> None:
            self.status = status
            self._location = location

        def getheader(self, name: str) -> str | None:
            if name.lower() == "location":
                return self._location
            return None

        def read(self) -> bytes:
            return b"ok"

    class _FakeConn:
        def __init__(self, origin: tuple[str, str, int], responses: list[_FakeResp]):
            self.origin = origin
            self.sock = type("_Sock", (), {"settimeout": lambda _s, _t: None})()
            self._responses = responses

        def connect(self) -> None:
            return None

        def request(self, _method: str, _target: str, *, headers: dict[str, str]):
            seen.append((self.origin, dict(headers)))

        def getresponse(self) -> _FakeResp:
            return self._responses.pop(0)

        def close(self) -> None:
            return None

    queue = [
        _FakeResp(302, "http://api.example:8443/asset"),
        _FakeResp(200),
    ]
    monkeypatch.setattr(
        "livery.strongroom._sources.open_http_connection",
        lambda origin, *, timeout: _FakeConn(origin, queue),
    )
    with fetch_url(
        "https://api.example:8443/go",
        connect_timeout=1.0,
        transfer_timeout=1.0,
        headers={"Authorization": "Bearer secret"},
    ) as resp:
        assert resp.read() == b"ok"
    assert seen[0][1] == {"Authorization": "Bearer secret"}
    assert seen[1][1] == {}

    for status in (401, 403, 451):
        denied_queue = [_FakeResp(status)]
        monkeypatch.setattr(
            "livery.strongroom._sources.open_http_connection",
            lambda origin, *, timeout, q=denied_queue: _FakeConn(origin, q),
        )
        with (
            pytest.raises(PolicyDenied) as denied,
            fetch_url(
                "https://api.example/secret",
                connect_timeout=1.0,
                transfer_timeout=1.0,
            ),
        ):
            pass
        assert denied.value.status == status
        assert denied.value.code == "policy_denied"


def test_erase_preserves_structured_kind_hint_and_compact_rolls_and_skips(
    tmp_path: Path,
) -> None:
    eng = ObjectEngine.create(tmp_path / "eng", policy=StoragePolicy(pack_target=4096))
    refs = RefEngine(eng, {"ns": NamespaceConfig(mutation="volatile")})
    leaf_d = eng.put(b"keep-me-alive")
    tree_d = eng.put(Tree.of([TreeEntry(KIND_BLOB, "a.txt", 13, leaf_d)]).encode())
    dead_d = eng.put(b"erase-me-now")
    eng.seal()

    eng.erase(dead_d, by_kind="person", by_value="dev", reason="purge")
    assert eng._midx is not None
    rec = eng._midx.lookup(tree_d)
    assert rec is not None and rec.kind_hint == KIND_HINT_STRUCTURED

    refs.set_ref("ns", "root", tree_d)
    sw = sweep(eng, refs, grace_ns=-(10**12))
    assert leaf_d in sw.live_digests
    assert eng.get(leaf_d) == b"keep-me-alive"

    # Seal without dirty entries or verified.log skips rebuilding index/midx.
    midx_stat = eng._midx_path.stat()
    assert eng.seal() == []
    assert eng._midx_path.stat().st_ino == midx_stat.st_ino

    # Compact rolls multiple output packs when total payload exceeds pack_target.
    from livery.strongroom._compact import _roll_pack_batches
    from livery.strongroom._formats._pack import (
        PackInputEntry,
        decode_pack_entry_header,
    )

    c_eng = ObjectEngine.create(
        tmp_path / "roll", policy=StoragePolicy(pack_target=4096)
    )
    digests = [c_eng.put(os.urandom(3000)) for _ in range(4)]
    c_eng.seal()
    res = compact(c_eng, train_dict=False)
    assert res.packs_after >= 2
    for d in digests:
        assert len(c_eng.get(d)) == 3000
    rolled = _roll_pack_batches(
        [PackInputEntry(d, os.urandom(2500), 2500) for d in digests[:2]],
        target_bytes=4096,
    )
    assert len(rolled) == 2

    # Already-full pack with zero dead/dup entries is kept untouched on compact().
    full_eng = ObjectEngine.create(
        tmp_path / "full", policy=StoragePolicy(pack_target=4096)
    )
    big_d = full_eng.put(os.urandom(5000))
    full_eng.seal()
    before_packs = sorted((full_eng._pack_dir).glob("*.pack"))
    assert len(before_packs) == 1
    before_ino = before_packs[0].stat().st_ino
    kept = compact(full_eng, train_dict=False)
    assert kept.packs_after == 1
    assert sorted((full_eng._pack_dir).glob("*.pack"))[0].stat().st_ino == before_ino
    assert len(full_eng.get(big_d)) == 5000

    # Multi-hop delta_pairs keeps chained references in the same rolled pack.
    mh_eng = ObjectEngine.create(
        tmp_path / "multihop", policy=StoragePolicy(pack_target=4096)
    )
    b1 = os.urandom(3000)
    b2 = b1 + b"step-two-" * 8
    b3 = b2 + b"step-three-" * 8
    d_b1, d_b2, d_b3 = mh_eng.put(b1), mh_eng.put(b2), mh_eng.put(b3)
    mh_eng.seal()
    compact(mh_eng, delta_pairs={d_b3: d_b2, d_b2: d_b1})
    assert mh_eng.get(d_b3) == b3
    mh_eng.close()

    # Remote pack entry encoding mismatch raises FormatError.
    from livery.strongroom._backends._fake import FakeTierBackend
    from livery.strongroom._formats._pack import build_pack_and_idx
    from livery.strongroom._tier import TierCapabilities

    p_b, i_b, p_d = build_pack_and_idx([PackInputEntry(d_b1, b1, len(b1))])
    bad_src = FakeTierBackend(
        capabilities=TierCapabilities(random_read=True, list_prefix=True)
    )
    bad_src.put(f"objects/pack/{p_d.hex()}.pack", p_b[:17] + b"\x01" + p_b[18:])
    bad_src.put(f"objects/pack/{p_d.hex()}.idx", i_b)
    bad_eng = ObjectEngine.create(tmp_path / "bad_enc", sources=[bad_src])
    with pytest.raises(FormatError) as hdr_exc:
        bad_eng.get(d_b1)
    assert hdr_exc.value.code == "invalid_format"
    assert str(hdr_exc.value)
    bad_eng.close()

    # Direct coverage for truncated pack header and HTTPS connection factory.
    from livery.strongroom._backends._http import open_http_connection

    with pytest.raises(FormatError) as short_hdr:
        decode_pack_entry_header(b"short", 0)
    assert short_hdr.value.code == "truncated"
    https_conn = open_http_connection(("https", "example.com", 443), timeout=1.0)
    https_conn.close()

    full_eng.close()
    c_eng.close()
    eng.close()


def test_store_cas_collect_unescape_and_unified_reachable(tmp_path: Path) -> None:
    st = Store.create(
        tmp_path / "st",
        namespaces=[Namespace("tools", mutation="volatile")],
    )
    by = Subject("person", "dev")
    d1 = st.put(b"one")
    d2 = st.put(b"two")

    # CAS: previous=None creates; repeating previous=None or wrong digest conflicts.
    st.set_ref("tools", "k", d1, previous=None, by=by)
    with pytest.raises(RefConflict):
        st.set_ref("tools", "k", d2, previous=None, by=by)
    with pytest.raises(RefConflict):
        st.set_ref("tools", "k", d2, previous=d2, by=by)
    st.set_ref("tools", "k", d2, previous=d1, by=by)
    with pytest.raises(RefConflict):
        st.drop_ref("tools", "k", previous=d1)
    with pytest.raises(RefConflict):
        st.drop_ref("tools", "k", previous=None)
    st.drop_ref("tools", "k", previous=d2)
    assert st.ref("tools", "k") is None

    # External collect preserves literal '%' filenames; view->collect unescapes %XX.
    ext = tmp_path / "ext"
    ext.mkdir()
    (ext / "100%.txt").write_bytes(b"pct")
    ext_tree = st.collect(ext)
    assert [e.name for e in ext_tree.entries] == ["100%.txt"]

    view_at = tmp_path / "v_pct"
    v_rec = st.view(ext_tree.digest(), view_at, writable=True)
    assert v_rec.entries
    valid_rungs = ("clone", "hardlink", "copy", "symlink", "parked")
    assert all(e.rung in valid_rungs for e in v_rec.entries)
    round_trip = st.collect(view_at)
    assert [e.name for e in round_trip.entries] == ["100%.txt"]
    st.drop_view(v_rec.id)

    # Unified Store.reachable traverses SRR1 Recipe, SRA1 Annotation, attachments,
    # and KIND_CONFLICT candidates.
    leaf_a = st.put(b"chunk-a")
    leaf_b = st.put(b"cand-b")
    att_d = st.put(b"attachment-bytes")
    leaf_a_b = bytes.fromhex(leaf_a.encoded)
    leaf_b_b = bytes.fromhex(leaf_b.encoded)
    att_b = bytes.fromhex(att_d.encoded)
    rec_d = st.put(Recipe(total_size=7, segments=(ChunkSeg(leaf_a_b, 7),)).encode())
    ann_target = st.put(b"annotated-target")
    ann_target_b = bytes.fromhex(ann_target.encoded)
    ann_d = st.put(
        Annotation(ann_target_b, (AnnotationRule("", {"license": "MIT"}),)).encode()
    )
    conflict_t = st.put(
        Tree.of(
            [
                TreeEntry(
                    KIND_CONFLICT,
                    "c",
                    adds=tuple(
                        sorted(
                            (
                                ConflictTerm(KIND_BLOB, 7, leaf_a_b),
                                ConflictTerm(KIND_BLOB, 6, leaf_b_b),
                            ),
                            key=lambda t: t.canonical_key(),
                        )
                    ),
                ),
                TreeEntry(KIND_TREE, "r", 0, bytes.fromhex(rec_d.encoded)),
                TreeEntry(KIND_TREE, "a", 0, bytes.fromhex(ann_d.encoded)),
            ]
        ).encode()
    )
    ver_d = st.put(
        Version(
            tree=bytes.fromhex(conflict_t.encoded),
            parents=(),
            attachments={"notes": att_b},
        ).encode()
    )
    reached = st.reachable(ver_d)
    assert {
        leaf_a,
        leaf_b,
        rec_d,
        ann_d,
        ann_target,
        att_d,
        conflict_t,
        ver_d,
    }.issubset(reached)
    st.close()


def test_token_lock_proc_start_reuse_detection(tmp_path: Path) -> None:
    import threading

    from livery.strongroom._errors import LockTimeout
    from livery.strongroom._sweep import walk_reachable

    lock_path = tmp_path / "reuse.lock"
    with TokenLock(lock_path, proc_start=100, timeout=0.5, label="reuse"):
        info = cbor.decode(lock_path.read_bytes())
        assert type(info) is dict and info["proc_start"] == 100

    lock_path.write_bytes(
        cbor.encode(
            {
                "pid": os.getpid(),
                "token": "stale-pid",
                "at_ns": time.time_ns(),
                "proc_start": 100,
            }
        )
    )
    # Matching proc_start keeps the lock held and releases thread_lock on timeout.
    tl = threading.Lock()
    with (
        pytest.raises(LockTimeout),
        TokenLock(
            lock_path,
            proc_start=100,
            proc_start_probe=lambda _pid: 100,
            thread_lock=tl,
            timeout=0.01,
            label="reuse",
        ),
    ):
        pass
    assert not tl.locked()

    # Mismatched proc_start detects PID reuse and breaks the stale lock.
    with TokenLock(
        lock_path,
        proc_start=200,
        proc_start_probe=lambda _pid: 200,
        timeout=0.5,
        label="reuse",
    ):
        assert lock_path.is_file()

    # walk_reachable with midx=None and allow_missing=False checks structured blobs.
    w_eng = ObjectEngine.create(tmp_path / "w_eng")
    bd = w_eng.put(b"plain-blob")
    live, bitset = walk_reachable(
        w_eng, [(bd, "blob_maybe_structured")], midx=None, allow_missing=False
    )
    assert bd in live and bitset is None
    w_eng.close()
