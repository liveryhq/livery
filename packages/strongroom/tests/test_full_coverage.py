"""Targeted edge-case tests lifting strongroom coverage to 100%."""

from __future__ import annotations

import concurrent.futures
import hashlib
import io
import os
import shutil
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import livery.strongroom as strongroom_pkg
from livery.strongroom import (
    Digest,
    Entry,
    ErasedObject,
    FormatError,
    IntegrityError,
    Link,
    LockTimeout,
    ManifestError,
    MissingObject,
    Namespace,
    NotFastForward,
    OriginHint,
    RefConflict,
    RefProtected,
    Store,
    Tree,
    ViewRecord,
    WriteOnceRefused,
    _objects,
    _rungs,
    _store,
    _views,
    cbor,
)
from livery.strongroom._backends import _local
from livery.strongroom._backends._fake import FakeTierBackend
from livery.strongroom._backends._local import LocalTierBackend
from livery.strongroom._compact import compact
from livery.strongroom._errors import Unreachable
from livery.strongroom._formats._annotation import Annotation, AnnotationRule
from livery.strongroom._formats._compression import (
    ENCODING_PLAIN,
    ENCODING_ZSTD,
    ENCODING_ZSTD_DELTA,
    ENCODING_ZSTD_DICT,
    compress_zstd,
    compress_zstd_delta,
    compress_zstd_dict,
    train_dictionary,
)
from livery.strongroom._formats._pack import PackInputEntry, build_pack_and_idx
from livery.strongroom._formats._policy import NamespaceConfig, StoragePolicy
from livery.strongroom._formats._prolly import (
    SCHEMA_DIRECTORY,
    SCHEMA_GENERIC,
    SCHEMA_REFS,
)
from livery.strongroom._formats._recipe import (
    ChunkSeg,
    LiteralSeg,
    Recipe,
    SpanSeg,
)
from livery.strongroom._formats._records import PrunedCut, TierListing, WriterLease
from livery.strongroom._formats._tree import (
    KIND_BLOB,
    KIND_CONFLICT,
    KIND_EXECUTABLE,
    KIND_FIFO,
    KIND_TREE,
    KIND_VERSION,
    ConflictTerm,
    TreeEntry,
)
from livery.strongroom._formats._tree import Tree as RawTree
from livery.strongroom._formats._version import Version
from livery.strongroom._locks import TokenLock
from livery.strongroom._objects import ObjectEngine
from livery.strongroom._prolly_map import EngineBlockStore, build_from_sorted
from livery.strongroom._refs import RefEngine
from livery.strongroom._sweep import sweep
from livery.strongroom._tier import PolicyDenied, TierCapabilities


def test_package_dir_and_local_backend_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "Store" in dir(strongroom_pkg)
    assert "cbor" in strongroom_pkg.__dir__()

    fsyncs: list[int] = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "fsync", fsyncs.append)
    _local._default_fullfsync(7)
    assert fsyncs == [7]

    backend = LocalTierBackend(tmp_path / "b")
    target = tmp_path / "b" / "k.bin"
    target.parent.mkdir(parents=True, exist_ok=True)
    real_link = os.link

    def link_denied_target_appears(
        src: os.PathLike[str] | str, dst: os.PathLike[str] | str
    ) -> None:
        del src
        Path(dst).write_bytes(b"raced")
        raise PermissionError("busy")

    monkeypatch.setattr(os, "link", link_denied_target_appears)
    assert backend.put("k.bin", b"new", if_none_match=True) is False
    assert target.read_bytes() == b"raced"

    def link_denied_missing(
        src: os.PathLike[str] | str, dst: os.PathLike[str] | str
    ) -> None:
        del src, dst
        raise PermissionError("denied")

    monkeypatch.setattr(os, "link", link_denied_missing)
    with pytest.raises(PermissionError) as exc_info:
        backend.put("m.bin", b"new", if_none_match=True)
    assert str(exc_info.value)
    monkeypatch.setattr(os, "link", real_link)


def test_compact_edge_cases(tmp_path: Path) -> None:
    eng = ObjectEngine.create(tmp_path / "empty")
    # Missing pack_dir.
    (tmp_path / "empty" / "objects" / "pack").rmdir()
    assert compact(eng).packs_before == 0
    # Existing empty pack_dir.
    (tmp_path / "empty" / "objects" / "pack").mkdir(parents=True)
    assert compact(eng).packs_before == 0

    # Duplicate digest across two packs, delta edge cases, and dict fallback.
    dup = b"duplicate-entry-" * 10
    dup_d = eng.put(dup)
    short_b = b"tiny"
    short_d = eng.put(short_b)
    rand1 = bytes((i * 73 + 11) % 256 for i in range(400))
    rand2 = bytes((i * 131 + 29) % 256 for i in range(400))
    r1_d = eng.put(rand1)
    r2_d = eng.put(rand2)
    eng.seal()

    # Force duplicate digest in a second pack.
    eng._thread_arena().entries[dup_d] = PackInputEntry(
        dup_d, dup, len(dup), encoding=ENCODING_PLAIN
    )
    eng.seal()

    # 8 incompressible samples so train_dict skips dict (dict_total >= std_total).
    for k in range(8):
        eng.put(hashlib.sha256(f"incomp-{k}".encode()).digest() * 4)
    eng.seal()

    res = compact(
        eng,
        train_dict=True,
        delta_pairs={
            bytes(32): dup_d,  # missing target
            r1_d: bytes(32),  # missing base
            dup_d: short_d,  # base < 8 bytes
            r2_d: r1_d,  # incompressible delta
        },
        dict_size=1024,
    )
    assert res.packs_after == 1
    assert res.dict_digest is None
    assert eng.get(dup_d) == dup

    # Exercise candidate_dict_d already in plains.
    samples = [f"rec-{i:02d}:".encode() + b"shared-dict-pat-" * 12 for i in range(24)]
    d_bytes = train_dictionary(samples, dict_size=1024)
    eng2 = ObjectEngine.create(tmp_path / "dict_in_plains")
    for s in samples:
        eng2.put(s)
    eng2.put(d_bytes)
    eng2.seal()
    res2 = compact(eng2, train_dict=True, dict_size=1024)
    assert res2.packs_after == 1
    assert res2.dict_digest in (None, hashlib.sha256(d_bytes).digest())
    eng2.close()
    eng.close()


def test_objects_seal_lock_recipe_midx_vlog_and_erase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idx_dir = tmp_path / "locks"
    idx_dir.mkdir()
    lock_path = idx_dir / "seal.lock"

    # Dead PID lock broken and retried.
    lock_path.write_bytes(
        cbor.encode({"pid": 999999, "token": "dead", "at_ns": time.time_ns()})
    )
    with TokenLock(idx_dir / "seal.lock", timeout=0.5, label="seal lock"):
        assert lock_path.is_file()

    # Live PID lock times out.
    lock_path.write_bytes(
        cbor.encode({"pid": os.getpid(), "token": "live", "at_ns": time.time_ns()})
    )
    with (
        pytest.raises(LockTimeout),
        TokenLock(idx_dir / "seal.lock", timeout=0.02, label="seal lock"),
    ):
        pass
    lock_path.unlink()

    # __exit__ tolerates deleted lock file and non-matching token.
    sl = TokenLock(idx_dir / "seal.lock", label="seal lock")
    sl.__enter__()
    lock_path.write_bytes(
        cbor.encode({"pid": os.getpid(), "token": "other", "at_ns": time.time_ns()})
    )
    sl.__exit__(None, None, None)
    lock_path.unlink()
    sl.__enter__()
    lock_path.unlink()
    sl.__exit__(None, None, None)

    # Corrupt midx ignored on open/reload.
    eng = ObjectEngine.create(tmp_path / "eng", policy=StoragePolicy(pack_threshold=32))
    eng._midx_path.write_bytes(b"not-a-midx")
    eng._midx = None
    eng._midx_stamp = None
    eng._load_midx_if_present()
    assert eng._midx is None

    # RecipeStream read(0), context manager, and close.
    rec = Recipe(total_size=4, segments=(LiteralSeg(b"TEST"),))
    rec_d = eng.put(rec.encode())
    eng.seal()
    with eng.open_stream(rec_d) as stream:
        assert stream.read(0) == b""
        stream.seek(100, io.SEEK_SET)
        assert stream.read(4) == b""
        stream.seek(0, io.SEEK_SET)
        assert stream.read() == b"TEST"

    # verified.log retry and exhaustion on os.open PermissionError.
    sleeps: list[float] = []
    # `_objects` holds its own name for the sleep, so it is patched there.
    monkeypatch.setattr(_objects, "_sleep_fn", sleeps.append)
    real_open = os.open
    open_calls = 0

    def flaky_vlog_open(path: Any, flags: int, mode: int = 0o777) -> int:
        nonlocal open_calls
        if str(path).endswith("verified.log"):
            open_calls += 1
            if open_calls < 3:
                raise PermissionError("busy")
        return real_open(path, flags, mode)

    monkeypatch.setattr(os, "open", flaky_vlog_open)
    eng._append_verified_log(bytes(32), 10)
    assert open_calls == 3
    assert len(sleeps) == 2

    def always_denied_open(path: Any, flags: int, mode: int = 0o777) -> int:
        if str(path).endswith("verified.log"):
            raise PermissionError("locked")
        return real_open(path, flags, mode)

    monkeypatch.setattr(os, "open", always_denied_open)
    with pytest.raises(PermissionError) as exc_info:
        eng._append_verified_log(bytes(32), 10)
    assert str(exc_info.value)
    monkeypatch.setattr(os, "open", real_open)
    eng._vlog_path.unlink(missing_ok=True)

    # put_many with loose object (> pack_threshold) and ErasedObject refusal.
    big = b"Z" * 80
    [big_d] = eng.put_many([(big, None)])
    assert eng.stat(big_d).location == "loose"
    eng.erase(big_d, by_kind="person", by_value="t", reason="drop")
    with pytest.raises(ErasedObject):
        eng.put_many([(big, None)])

    # build_listing skips .tombstone and write_listing writes listing.cbor.
    listing_path = eng.write_listing()
    assert listing_path.is_file()

    # rebuild_index catches corrupt loose object bytes.
    bad_d = hashlib.sha256(b"good").digest()
    bad_p = eng._loose_path(bad_d)
    bad_p.parent.mkdir(parents=True, exist_ok=True)
    bad_p.write_bytes(b"corrupt")
    with pytest.raises(IntegrityError) as int_exc:
        eng.rebuild_index()
    assert int_exc.value.code == "digest_mismatch"
    assert str(int_exc.value)
    bad_p.unlink()

    # erase invalid digest length and all surviving encodings in one pack.
    with pytest.raises(FormatError) as fmt_exc:
        eng.erase(b"short", by_kind="person", by_value="t", reason="bad")
    assert fmt_exc.value.code == "invalid_digest"
    assert str(fmt_exc.value)

    p_eng = ObjectEngine.create(tmp_path / "erase_enc")
    samples = [f"s-{i:02d}:".encode() + b"erase-dict-body-" * 12 for i in range(10)]
    dict_b = train_dictionary(samples, dict_size=1024)
    dict_d = hashlib.sha256(dict_b).digest()
    base_b = b"delta-base-line-" * 12
    base_d = hashlib.sha256(base_b).digest()
    delt_b = base_b + b"tail!"
    delt_d = hashlib.sha256(delt_b).digest()
    zstd_b = b"standalone-zstd-" * 12
    zstd_d = hashlib.sha256(zstd_b).digest()
    plain_b = b"plain!"
    plain_d = hashlib.sha256(plain_b).digest()
    gone_b = b"erase-me!"
    gone_d = hashlib.sha256(gone_b).digest()
    pack_b, idx_b, pack_d = build_pack_and_idx(
        [
            PackInputEntry(dict_d, dict_b, len(dict_b), encoding=ENCODING_PLAIN),
            PackInputEntry(base_d, base_b, len(base_b), encoding=ENCODING_PLAIN),
            PackInputEntry(
                delt_d,
                compress_zstd_delta(delt_b, base_b),
                len(delt_b),
                encoding=ENCODING_ZSTD_DELTA,
                ref_digest=base_d,
            ),
            PackInputEntry(
                samples[0] and hashlib.sha256(samples[0]).digest(),
                compress_zstd_dict(samples[0], dict_b),
                len(samples[0]),
                encoding=ENCODING_ZSTD_DICT,
                ref_digest=dict_d,
            ),
            PackInputEntry(
                zstd_d, compress_zstd(zstd_b), len(zstd_b), encoding=ENCODING_ZSTD
            ),
            PackInputEntry(plain_d, plain_b, len(plain_b), encoding=ENCODING_PLAIN),
            PackInputEntry(gone_d, gone_b, len(gone_b), encoding=ENCODING_PLAIN),
        ]
    )
    (p_eng._pack_dir / f"{pack_d.hex()}.pack").write_bytes(pack_b)
    (p_eng._pack_dir / f"{pack_d.hex()}.idx").write_bytes(idx_b)
    p_eng.rebuild_index()
    p_eng.erase(gone_d, by_kind="person", by_value="t", reason="purge")
    assert p_eng.get(delt_d) == delt_b
    assert p_eng.get(hashlib.sha256(samples[0]).digest()) == samples[0]
    assert p_eng.get(zstd_d) == zstd_b
    assert p_eng.get(plain_d) == plain_b

    # Erasing sole entry in a pack leaves zero survivors.
    solo_eng = ObjectEngine.create(tmp_path / "solo")
    solo_d = solo_eng.put(b"only-one")
    solo_eng.seal()
    solo_eng.erase(solo_d, by_kind="person", by_value="t", reason="empty")
    assert list(solo_eng._pack_dir.glob("*.pack")) == []
    solo_eng.close()
    p_eng.close()
    eng.close()


def test_objects_remote_pack_errors_and_encodings(tmp_path: Path) -> None:
    samples = [f"r-{i:02d}:".encode() + b"remote-dict-body-" * 10 for i in range(8)]
    dict_b = train_dictionary(samples, dict_size=1024)
    dict_d = hashlib.sha256(dict_b).digest()
    s0_d = hashlib.sha256(samples[0]).digest()
    base_b = b"remote-base-" * 12
    base_d = hashlib.sha256(base_b).digest()
    delt_b = base_b + b"delta!"
    delt_d = hashlib.sha256(delt_b).digest()

    pack_b, idx_b, pack_d = build_pack_and_idx(
        [
            PackInputEntry(dict_d, dict_b, len(dict_b), encoding=ENCODING_PLAIN),
            PackInputEntry(
                s0_d,
                compress_zstd_dict(samples[0], dict_b),
                len(samples[0]),
                encoding=ENCODING_ZSTD_DICT,
                ref_digest=dict_d,
            ),
            PackInputEntry(base_d, base_b, len(base_b), encoding=ENCODING_PLAIN),
            PackInputEntry(
                delt_d,
                compress_zstd_delta(delt_b, base_b),
                len(delt_b),
                encoding=ENCODING_ZSTD_DELTA,
                ref_digest=base_d,
            ),
        ]
    )
    pack_name = f"{pack_d.hex()}.pack"
    idx_name = f"{pack_d.hex()}.idx"

    # Valid remote dict and delta fetch.
    src = FakeTierBackend(
        capabilities=TierCapabilities(random_read=True, list_prefix=True)
    )
    src.put(f"objects/pack/{pack_name}", pack_b)
    src.put(f"objects/pack/{idx_name}", idx_b)
    eng = ObjectEngine.create(tmp_path / "r_ok", sources=[src])
    assert eng.get(s0_d) == samples[0]
    assert eng.get(delt_d) == delt_b
    eng.close()

    # PolicyDenied on list_prefix and listing.cbor and idx head.
    denied_list_src = FakeTierBackend(
        capabilities=TierCapabilities(random_read=True, list_prefix=True)
    )

    def _deny_list(prefix: str = "", *, grant: Any = None) -> list[Any]:
        del prefix, grant
        raise PolicyDenied("HTTP 403")

    denied_list_src.list = _deny_list  # type: ignore[method-assign]
    d1_eng = ObjectEngine.create(tmp_path / "r_deny_list", sources=[denied_list_src])
    with pytest.raises(PolicyDenied):
        d1_eng.get(s0_d)
    d1_eng.close()

    denied_listing_src = FakeTierBackend(
        capabilities=TierCapabilities(random_read=True, list_prefix=False)
    )
    denied_listing_src.inject_policy_denied("listing.cbor", 403)
    d2_eng = ObjectEngine.create(
        tmp_path / "r_deny_listing", sources=[denied_listing_src]
    )
    with pytest.raises(PolicyDenied):
        d2_eng.get(s0_d)
    d2_eng.close()

    # Unreachable on list_prefix / listing.cbor / missing idx skipped cleanly.
    miss_idx_src = FakeTierBackend(
        capabilities=TierCapabilities(random_read=True, list_prefix=False)
    )
    miss_idx_src.put(
        "listing.cbor",
        TierListing(b"\x11" * 16, (pack_name,), ()).encode(),
    )
    miss_idx_src.inject_policy_denied(f"objects/pack/{idx_name}", 403)
    m_eng = ObjectEngine.create(tmp_path / "r_idx_deny", sources=[miss_idx_src])
    with pytest.raises(PolicyDenied):
        m_eng.get(s0_d)
    m_eng.close()

    # Truncated entry (< 20 bytes), invalid has_ref, and missing ref target.
    def _bad_remote_engine(
        name: str, data: bytes, idx_data: bytes, mutate: Any
    ) -> ObjectEngine:
        fake = FakeTierBackend(
            capabilities=TierCapabilities(random_read=True, list_prefix=False)
        )
        fake.put(
            "listing.cbor",
            TierListing(b"\x22" * 16, (pack_name,), ()).encode(),
        )
        fake.put(f"objects/pack/{pack_name}", mutate(data))
        fake.put(f"objects/pack/{idx_name}", idx_data)
        return ObjectEngine.create(tmp_path / name, sources=[fake])

    # has_ref = 2 invalid on first entry (offset 16).
    e_href = _bad_remote_engine(
        "r_href",
        pack_b,
        idx_b,
        lambda raw: raw[:19] + b"\x02" + raw[20:],
    )
    with pytest.raises(FormatError) as exc_info:
        e_href.get(dict_d)
    assert exc_info.value.code == "invalid_format"
    assert str(exc_info.value)
    e_href.close()

    # Truncated entry (< 20 bytes) via single-entry pack shorter than 20 bytes.
    tiny_pack_b, tiny_idx_b, tiny_pack_d = build_pack_and_idx(
        [PackInputEntry(dict_d, dict_b, len(dict_b), encoding=ENCODING_PLAIN)]
    )
    short_pack_src = FakeTierBackend(
        capabilities=TierCapabilities(random_read=True, list_prefix=True)
    )
    short_pack_src.put(
        f"objects/pack/{tiny_pack_d.hex()}.pack", tiny_pack_b[: 16 + 5 + 32]
    )
    short_pack_src.put(f"objects/pack/{tiny_pack_d.hex()}.idx", tiny_idx_b)
    e_trunc = ObjectEngine.create(tmp_path / "r_trunc", sources=[short_pack_src])
    with pytest.raises(FormatError) as exc_info:
        e_trunc.get(dict_d)
    assert exc_info.value.code == "truncated"
    assert str(exc_info.value)
    e_trunc.close()

    # Truncated ref_digest (has_ref=1, len < 52).
    tref_src = FakeTierBackend(
        capabilities=TierCapabilities(random_read=True, list_prefix=True)
    )
    tref_src.put(f"objects/pack/{pack_name}", pack_b)
    tref_src.put(f"objects/pack/{idx_name}", idx_b)

    def _tref_range(_k: str, _o: int, _ln: int, *, grant: Any = None) -> bytes:
        del grant
        return (
            struct.pack(">BBBBQQ", 0, ENCODING_PLAIN, 0, 1, len(dict_b), 0)
            + b"\x00" * 4
        )

    tref_src.get_range = _tref_range  # type: ignore[method-assign,assignment]
    e_tref = ObjectEngine.create(tmp_path / "r_tref", sources=[tref_src])
    with pytest.raises(FormatError) as tref_exc:
        e_tref.get(dict_d)
    assert tref_exc.value.code == "truncated"
    e_tref.close()

    # Missing ref_digest target inside remote pack.
    orphan_src = FakeTierBackend(
        capabilities=TierCapabilities(random_read=True, list_prefix=True)
    )
    orphan_src.put(f"objects/pack/{pack_name}", pack_b)
    orphan_src.put(f"objects/pack/{idx_name}", idx_b)
    e_orphan = ObjectEngine.create(tmp_path / "r_orphan", sources=[orphan_src])
    orig_read_remote = e_orphan._read_remote_pack_entry

    def _no_base(
        source: Any,
        pack_key: str,
        idx: Any,
        sorted_offsets: tuple[int, ...],
        digest: bytes,
        *,
        grant: Any = None,
    ) -> bytes | None:
        if digest == base_d:
            return None
        return orig_read_remote(
            source, pack_key, idx, sorted_offsets, digest, grant=grant
        )

    e_orphan._read_remote_pack_entry = _no_base  # type: ignore[method-assign]
    with pytest.raises(FormatError) as orphan_exc:
        e_orphan.get(delt_d)
    assert orphan_exc.value.code == "missing_ref_target"
    assert str(orphan_exc.value)
    e_orphan.close()
    orphan_d = delt_d

    # Encoded remote pack entry missing ref_digest (has_ref=0) raises FormatError.
    from livery.strongroom._formats._pack import decode_idx

    s0_row = decode_idx(idx_b).lookup(s0_d)
    assert s0_row is not None
    noref_off = s0_row.offset
    e_noref = _bad_remote_engine(
        "r_noref",
        pack_b,
        idx_b,
        lambda raw: (
            raw[: noref_off + 3]
            + b"\x00"
            + raw[noref_off + 4 : noref_off + 20]
            + raw[noref_off + 52 :]
            + b"\x00" * 32
        ),
    )
    with pytest.raises(FormatError) as noref_exc:
        e_noref.get(s0_d)
    assert noref_exc.value.code == "missing_ref_target"
    assert str(noref_exc.value)
    e_noref.close()

    # Unreachable during remote pack fetch is skipped cleanly.
    unr_src = FakeTierBackend(
        capabilities=TierCapabilities(random_read=True, list_prefix=True)
    )

    def _missing_list(prefix: str = "", *, grant: Any = None) -> list[Any]:
        del prefix, grant
        raise MissingObject("empty")

    unr_src.list = _missing_list  # type: ignore[method-assign]
    e_unr = ObjectEngine.create(tmp_path / "r_unr", sources=[unr_src])
    with pytest.raises(MissingObject):
        e_unr.get(orphan_d)
    e_unr.close()


def test_refs_policies_conflicts_window_and_grouped_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = ObjectEngine.create(tmp_path / "refs")
    refs = RefEngine(
        eng,
        {
            "wo": NamespaceConfig(mutation="write-once", durability="os"),
            "mono": NamespaceConfig(mutation="monotone", durability="os"),
            "win": NamespaceConfig(
                mutation="volatile",
                merge="conflict",
                history="window",
                history_window=2,
                durability="os",
            ),
        },
        lock_timeout=0.5,
        stale_lock_ns=50_000_000,
    )
    d1 = eng.put(b"val-1")
    d2 = eng.put(b"val-2")

    # Corrupt refs/<ns> file.
    refs._refs_dir.mkdir(parents=True, exist_ok=True)
    refs._head_path("wo").write_bytes(b"badhex")
    with pytest.raises(FormatError) as exc_info:
        refs.head_version_digest("wo")
    assert exc_info.value.code == "invalid_digest"
    assert str(exc_info.value)
    refs._head_path("wo").unlink()

    # write-once policies.
    refs.set_ref("wo", "absent", None)  # deleting absent ref is a no-op
    refs.set_ref("wo", "k", d1)
    refs.set_ref("wo", "k", d1)  # idempotent same target
    with pytest.raises(WriteOnceRefused):
        refs.set_ref("wo", "k", None)
    with pytest.raises(WriteOnceRefused):
        refs.set_ref("wo", "k", d2)
    with pytest.raises(WriteOnceRefused):
        refs.set_ref("wo", "k", d2, expected=None)

    # monotone policies + ancestor traversal edge cases.
    refs.set_ref("mono", "m", d1)
    with pytest.raises(RefProtected):
        refs.set_ref("mono", "m", None)
    v1 = Version(tree=refs._empty_tree(), parents=())
    v1_d = eng.put(v1.encode())
    bad_parent_d = eng.put(b"not-a-version")
    v1b = Version(tree=refs._empty_tree(), parents=(v1_d,))
    v1b_d = eng.put(v1b.encode())
    ver2 = Version(
        tree=refs._empty_tree(),
        parents=tuple(sorted([v1_d, v1b_d, bad_parent_d])),
    )
    ver2_d = eng.put(ver2.encode())
    refs.set_ref("mono", "chain", v1_d)
    assert refs._is_ancestor(v1_d, v1_d) is True
    assert refs._is_ancestor(v1_d, ver2_d) is True
    refs.set_ref("mono", "chain", ver2_d)
    with pytest.raises(NotFastForward):
        refs.set_ref("mono", "chain", v1_d)

    # Stale lock breaking.
    lock_p = refs._lock_path("win")
    h1 = refs.set_ref("win", "a", d1, meta_updates={"a": "m1", "b": "m2"})
    lock_p.write_bytes(
        cbor.encode(
            {"pid": os.getpid(), "token": "old", "at_ns": time.time_ns() - 10**9}
        )
    )
    h2 = refs.set_ref("win", "a", None, meta_updates={"b": None})
    h3 = refs.set_ref("win", "x", d2, base_version=h1)
    assert h2 != h3
    assert list((eng.root / "index" / "pruned").glob("*.cbor"))

    # Conflicted ref from concurrent base_version=c_base writes on same key.
    d3 = eng.put(b"v3")
    refs.set_ref("win", "c", d1)
    c_base = refs.head_version_digest("win")
    refs.set_ref("win", "c", d2, base_version=c_base)
    refs.set_ref("win", "c", d3, base_version=c_base)
    assert isinstance(refs.get_ref_raw("win", "c"), list)
    assert isinstance(refs.list_refs("win", prefix="c")["c"], list)
    with pytest.raises(RefConflict):
        refs.get_ref("win", "c")
    with pytest.raises(FormatError) as exc_info:
        refs.resolve_ref("win", "c", bytes(32))
    assert exc_info.value.code == "invalid_digest"
    assert str(exc_info.value)
    refs.resolve_ref("win", "c", d2)
    assert refs.get_ref("win", "c") == d2

    # Invalid ref value type in prolly leaf raises FormatError.
    monkeypatch.setattr(
        "livery.strongroom._refs.prolly_get", lambda *_a, **_kw: (True, 42)
    )
    with pytest.raises(FormatError) as exc_info:
        refs._read_value_from_tree(bytes(32), "bad")
    assert exc_info.value.code == "invalid_format"
    assert str(exc_info.value)
    monkeypatch.undo()

    # _submit_grouped propagates exception to concurrent queued caller.
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = [
            pool.submit(refs.set_ref, "wo", "k", d2 if i % 2 else d1) for i in range(4)
        ]
        errors = [f.exception() for f in futs if f.exception() is not None]
    assert errors
    eng.close()


def test_store_facade_pid_probes_and_views_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # _pid_alive_posix, _pid_alive_windows, _pid_alive_unknown.
    assert _store._pid_alive_unknown(1) is True

    def _raise_missing(_pid: int, _sig: int) -> None:
        raise ProcessLookupError()

    def _raise_perm(_pid: int, _sig: int) -> None:
        raise PermissionError()

    monkeypatch.setattr(os, "kill", _raise_missing)
    assert _store._pid_alive_posix(1) is False
    monkeypatch.setattr(os, "kill", _raise_perm)
    assert _store._pid_alive_posix(1) is True
    monkeypatch.undo()

    class _FakeKernel:
        def __init__(self, handle: int, ok: int, code: int) -> None:
            self._handle = handle
            self._ok = ok
            self._code = code

        def OpenProcess(self, _a: int, _b: bool, _pid: int) -> int:
            return self._handle

        def GetExitCodeProcess(self, _h: int, out: Any) -> int:
            out._obj.value = self._code
            return self._ok

        def CloseHandle(self, _h: int) -> None:
            return None

    assert (
        _store._pid_alive_windows(
            1, kernel32=_FakeKernel(0, 0, 0), last_error=lambda: 5
        )
        is True
    )
    assert (
        _store._pid_alive_windows(
            1, kernel32=_FakeKernel(0, 0, 0), last_error=lambda: 87
        )
        is False
    )
    assert (
        _store._pid_alive_windows(
            1, kernel32=_FakeKernel(1, 0, 0), last_error=lambda: 0
        )
        is True
    )
    assert (
        _store._pid_alive_windows(
            1, kernel32=_FakeKernel(1, 1, 259), last_error=lambda: 0
        )
        is True
    )
    assert (
        _store._pid_alive_windows(
            1, kernel32=_FakeKernel(1, 1, 0), last_error=lambda: 0
        )
        is False
    )

    # Namespace / ViewRecord / Entry / Tree / Store creation refusals.
    with pytest.raises(FormatError):
        Namespace("a/b")
    with pytest.raises(FormatError):
        Namespace("ok", mutation="bogus")  # type: ignore[arg-type]
    with pytest.raises(FormatError):
        Namespace("ok", merge="bogus")  # type: ignore[arg-type]
    with pytest.raises(FormatError):
        Namespace("ok", history="bogus")  # type: ignore[arg-type]
    with pytest.raises(FormatError):
        Namespace("ok", durability="bogus")  # type: ignore[arg-type]
    with pytest.raises(FormatError):
        ViewRecord.decode(cbor.encode([1, 2]))
    with pytest.raises(FormatError):
        ViewRecord.decode(cbor.encode({"id": 1}))
    with pytest.raises(FormatError):
        ViewRecord.decode(
            cbor.encode(
                {
                    "id": "v",
                    "at": "2026-12-24T10:00:00Z",
                    "tree": bytes(32),
                    "writable": False,
                    "entries": [[1, 2]],
                }
            )
        )
    with pytest.raises(FormatError):
        ViewRecord.decode(
            cbor.encode(
                {
                    "id": 1,
                    "at": "2026-12-24T10:00:00Z",
                    "tree": bytes(32),
                    "writable": False,
                    "entries": [],
                }
            )
        )
    with pytest.raises(FormatError):
        ViewRecord.decode(b"\xff")
    vr_with_paths = ViewRecord(
        id="v1",
        at="2026-12-24T10:00:00Z",
        tree=Digest("sha256", "1" * 64),
        writable=False,
        paths=("a/b", "c"),
    )
    assert ViewRecord.decode(vr_with_paths.encode()) == vr_with_paths
    with pytest.raises(FormatError):
        Entry.from_tree_entry(TreeEntry(KIND_BLOB, "x", 0, None))
    with pytest.raises(FormatError):
        Entry.from_tree_entry(TreeEntry(99, "x", 0, bytes(32)))
    decoded_tree = Tree.decode(
        Tree.of(
            [
                Entry("a.txt", "blob", Digest("sha256", "1" * 64), 3),
                Link("l.txt", "a.txt"),
            ]
        ).encode()
    )
    assert len(decoded_tree.entries) == 2

    with pytest.raises(ManifestError) as exc_info:
        Store.create(tmp_path / "bad_alg", algorithm="md5")
    assert exc_info.value.code == "manifest_error"
    assert str(exc_info.value)
    with pytest.raises(ManifestError) as exc_info:
        Store.open(tmp_path / "missing_store")
    assert exc_info.value.code == "manifest_error"
    assert str(exc_info.value)
    corrupt_dir = tmp_path / "corrupt_store"
    corrupt_dir.mkdir()
    (corrupt_dir / "strongroom.cbor").write_bytes(b"bad")
    with pytest.raises(ManifestError):
        Store.open(corrupt_dir)

    # _ProgressingSourceWrapper full surface.
    fake_src = FakeTierBackend()
    fake_src.put("k", b"val")
    notes: list[str] = []
    wrap = _store._ProgressingSourceWrapper(fake_src, fake_src, notes.append)
    wrap._report(Exception("plain"))
    assert wrap.get_range("k", 0, 2) == b"va"
    assert wrap.get_ranges("k", [(0, 1)]) == [b"v"]
    assert wrap.head("k").size == 3
    assert len(wrap.list()) == 1
    assert wrap.put("k2", b"x") is True
    wrap.delete("k2")
    assert wrap.path("k") is None

    # Store auto_seal=False, objects() with midx=None, evict(), reachable(),
    # fetch() local/offline/OriginHint success, scrub(), record(), view/drop_view().
    ns = Namespace("docs", mutation="volatile", history="none")
    store = Store.create(tmp_path / "st", namespaces=[ns], auto_seal=False)
    d1 = store.put(b"one")
    [d2] = store.put_many([(b"two", None)])
    d3 = store.land(b"three").digest
    store.engine._midx = None
    assert d1 in store.objects()
    assert store.write_listing().is_file()
    assert store.compact().packs_after >= 1
    assert store.evict(d2) is True

    # Reachable over SRT1, SRP1 (directory + refs), SRV1, and missing digest.
    dir_p = build_from_sorted(
        store.ref_engine._blocks,
        [(b"f", [KIND_BLOB, 3, bytes.fromhex(d1.encoded)])],
        schema_id=SCHEMA_DIRECTORY,
    )
    ver_p = store.engine.put(Version(tree=dir_p, parents=()).encode())
    missing_p = hashlib.sha256(b"not-there").digest()
    top_t = RawTree.of(
        [
            TreeEntry(KIND_TREE, "d", 0, dir_p),
            TreeEntry(KIND_VERSION, "v", 0, ver_p),
            TreeEntry(KIND_BLOB, "m", 1, missing_p),
        ]
    )
    top_d = store.put(top_t.encode())
    reached = store.reachable(top_d)
    assert d1 in reached and top_d in reached

    # Record missing/bare fallback and drop_ref.
    assert store.record("docs", "absent") is None
    store.ref_engine.set_ref("docs", "bare", bytes.fromhex(d1.encoded))
    assert store.record("docs", "bare") is not None
    store.drop_ref("docs", "bare")
    assert store.ref("docs", "bare") is None

    # Fetch local hit and live localhost OriginHint hit.
    assert store.fetch(d1).is_file()
    payload = b"origin-bytes"
    payload_d = Digest("sha256", hashlib.sha256(payload).hexdigest())

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    thr = threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True)
    thr.start()
    try:
        hint = OriginHint(payload_d, f"http://127.0.0.1:{port}/obj")
        assert store.fetch(payload_d, origin=hint).read_bytes() == payload
    finally:
        srv.shutdown()

    # Corrupt loose object caught by scrub().
    bad_store = Store.create(
        tmp_path / "scrub_bad",
        namespaces=[ns],
        policy=StoragePolicy(pack_threshold=4),
    )
    loose_d = bad_store.put(b"abcdefg")
    bad_store.object_path(loose_d).write_bytes(b"tampered")
    assert loose_d in bad_store.scrub().corrupt
    bad_store.close()

    # Corrupt view record ignored, drop_view tolerates missing view dir.
    (store._views_dir).mkdir(parents=True, exist_ok=True)
    (store._views_dir / "bad.cbor").write_bytes(cbor.encode([1, 2]))
    v_dest = tmp_path / "view_dir"
    v_rec = store.view(Digest("sha256", dir_p.hex()), v_dest, writable=True)
    assert store.view_record(v_rec.id) == v_rec
    assert store.view_record("none") is None
    _rungs.remove_tree(v_dest)
    assert store.drop_view(v_rec.id).view_id == v_rec.id

    with pytest.raises(FormatError) as alg_exc:
        store.get(Digest("blake3", "0" * 64))
    assert alg_exc.value.code == "unknown_algorithm"
    assert str(alg_exc.value)
    assert d3 != d1
    store.close()


def test_sweep_and_views_path_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = ObjectEngine.create(tmp_path / "sw", policy=StoragePolicy(pack_threshold=16))
    cfg = NamespaceConfig(mutation="volatile", merge="conflict", durability="os")
    refs = RefEngine(eng, {"ns": cfg})

    # Dead writer lease unlinked, corrupt writer lease skipped.
    writers = eng.root / "index" / "writers"
    writers.mkdir(parents=True, exist_ok=True)
    (writers / "bad.cbor").write_bytes(b"\xff")
    dead_lease = writers / "dead.cbor"
    dead_lease.write_bytes(WriterLease("dead", 999999, time.time_ns(), "tok").encode())

    # Extra undeclared ref files (valid, dotfile, lock, bad hex).
    refs._refs_dir.mkdir(parents=True, exist_ok=True)
    (refs._refs_dir / ".hidden").write_text("x", "ascii")
    (refs._refs_dir / "extra.lock").write_text("x", "ascii")
    (refs._refs_dir / "bad").write_text("zzzz", "ascii")

    # Dead packed object whose entire pack gets reclaimed.
    eng.put(b"dead-pack-obj")
    eng.seal()

    # Build reachable graph covering attachments, receipt, pruned cut, SRR1 SpanSeg,
    # SRA1 Annotation, KIND_VERSION, KIND_CONFLICT, SCHEMA_DIRECTORY, SCHEMA_REFS.
    att_d = eng.put(b"att")
    rec_blob_d = eng.put(b"rcpt")
    span_leaf_d = eng.put(b"span-leaf")
    inner_r_d = eng.put(
        Recipe(total_size=9, segments=(ChunkSeg(span_leaf_d, 9),)).encode()
    )
    outer_r_d = eng.put(
        Recipe(total_size=9, segments=(SpanSeg(inner_r_d, 9),)).encode()
    )
    ann_target_d = eng.put(b"ann-target")
    ann_d = eng.put(
        Annotation(ann_target_d, (AnnotationRule("", {"k": "v"}),)).encode()
    )
    conf_a = eng.put(b"ca")
    conf_b = eng.put(b"cb")
    conf_pair = tuple(sorted([conf_a, conf_b]))
    dir_p = build_from_sorted(
        refs._blocks,
        [(b"item", [KIND_EXECUTABLE, 3, att_d])],
        schema_id=SCHEMA_DIRECTORY,
    )
    refs_p = build_from_sorted(
        refs._blocks,
        [(b"one", att_d), (b"two", list(conf_pair))],
        schema_id=SCHEMA_REFS,
    )
    old_parent_d = eng.put(Version(tree=dir_p, parents=()).encode())
    pruned_dir = eng.root / "index" / "pruned"
    pruned_dir.mkdir(parents=True, exist_ok=True)
    (pruned_dir / f"{old_parent_d.hex()}.cbor").write_bytes(
        PrunedCut(old_parent_d, "ns", time.time_ns()).encode()
    )
    nested_v_d = eng.put(
        Version(
            tree=refs_p,
            parents=(old_parent_d,),
            attachments={"a": att_d},
            receipt=rec_blob_d,
        ).encode()
    )
    root_t = RawTree.of(
        [
            TreeEntry(KIND_TREE, "dir", 0, dir_p),
            TreeEntry(KIND_TREE, "rec", 9, outer_r_d),
            TreeEntry(KIND_TREE, "ann", 0, ann_d),
            TreeEntry(KIND_VERSION, "ver", 0, nested_v_d),
            TreeEntry(
                KIND_CONFLICT,
                "cf",
                0,
                adds=tuple(
                    sorted(
                        (
                            ConflictTerm(KIND_BLOB, 2, conf_a),
                            ConflictTerm(KIND_BLOB, 2, conf_b),
                        ),
                        key=lambda t: t.canonical_key(),
                    )
                ),
            ),
        ]
    )
    root_t_d = eng.put(root_t.encode())
    refs.set_ref("ns", "root", root_t_d)
    (refs._refs_dir / "extra").write_bytes(nested_v_d)

    eng._midx = None
    res = sweep(eng, refs, grace_ns=-(10**12))
    assert not dead_lease.exists()
    assert res.deleted_packs >= 1

    # _views.path() handles os.link FileExistsError and OSError fallbacks.
    blob_d = eng.put(b"extract-me")
    p3_d = eng.put(b"extract-race")
    eng.seal()

    def _link_exists(_s: Any, _d: Any) -> None:
        raise FileExistsError()

    monkeypatch.setattr(os, "link", _link_exists)
    p1 = _views.path(eng, blob_d)
    assert not p1.exists()  # simulated race skipped link without creating file

    def _link_oserror(_s: Any, _d: Any) -> None:
        raise OSError("EXDEV")

    monkeypatch.setattr(os, "link", _link_oserror)
    p2 = _views.path(eng, blob_d)
    assert p2.read_bytes() == b"extract-me"

    def _link_oserror_with_file(_s: Any, dst: Any) -> None:
        Path(dst).write_bytes(b"extract-race")
        raise OSError("EXDEV")

    monkeypatch.setattr(os, "link", _link_oserror_with_file)
    p3 = _views.path(eng, p3_d)
    assert p3.read_bytes() == b"extract-race"

    eng.close()


def test_remaining_branches_to_full_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.strongroom._formats._prolly import (
        ProllyChild,
        ProllyInternal,
    )

    # _compact: winning delta_pairs + winning train_dict (dict not in plains)
    # + train_dict with too-short samples.
    eng_c = ObjectEngine.create(tmp_path / "c_win")
    base_raw = b"".join(hashlib.sha256(f"b-{i}".encode()).digest() for i in range(40))
    # Append/rearrange pseudo-random chunks so raw prefix delta beats standalone zstd.
    target_raw = base_raw[32:] + base_raw[:32] + b"EXTRA"
    b_d = eng_c.put(base_raw)
    t_d = eng_c.put(target_raw)
    eng_c.seal()
    r_delta = compact(eng_c, delta_pairs={t_d: b_d})
    assert r_delta.packs_after == 1
    assert eng_c.get(t_d) == target_raw

    # Winning dict training with candidate_dict_d NOT in plains.
    eng_d = ObjectEngine.create(tmp_path / "d_win")
    # Build 20 incompressible-ish samples sharing pseudo-random dict segments.
    shared_a = hashlib.sha256(b"A").digest() * 4
    shared_b = hashlib.sha256(b"B").digest() * 4
    shared_c = hashlib.sha256(b"C").digest() * 4
    for i in range(24):
        noise = hashlib.sha256(f"n-{i}".encode()).digest()
        eng_d.put(shared_a + noise + shared_b + shared_c)
    eng_d.seal()
    r_dict = compact(eng_d, train_dict=True, dict_size=512)
    assert r_dict.packs_after == 1
    eng_d.close()

    # train_dict=True with 8 short (<16 byte) samples skips training.
    eng_s = ObjectEngine.create(tmp_path / "d_short")
    for i in range(10):
        eng_s.put(f"tiny-{i}".encode())
    eng_s.seal()
    assert compact(eng_s, train_dict=True, dict_size=512).dict_digest is None
    eng_s.close()
    eng_c.close()

    # _objects: _load_midx_if_present vanishes mid-read; put_many duplicate in arena;
    # open_stream PolicyDenied & MissingObject on head; erase with no pack_dir.
    eng_o = ObjectEngine.create(tmp_path / "o_edges")
    eng_o.put(b"seed")
    eng_o.seal()
    eng_o._midx_stamp = None
    real_rbr = _local.read_bytes_retry

    def _vanish_midx(p: Path) -> bytes:
        if p == eng_o._midx_path:
            raise FileNotFoundError()
        return real_rbr(p)

    monkeypatch.setattr("livery.strongroom._objects.read_bytes_retry", _vanish_midx)
    eng_o._load_midx_if_present()
    monkeypatch.setattr("livery.strongroom._objects.read_bytes_retry", real_rbr)

    eng_o.put_many([(b"dup", None), (b"dup", None)])

    miss_src = FakeTierBackend()
    deny_src = FakeTierBackend()
    deny_src.inject_policy_denied(
        f"objects/sha256/{bytes(32).hex()[:2]}/{bytes(32).hex()[2:]}", 403
    )
    eng_r = ObjectEngine.create(tmp_path / "o_rem", sources=[miss_src, deny_src])
    with pytest.raises(PolicyDenied):
        eng_r.open_stream(bytes(32))
    eng_r.close()

    eng_np = ObjectEngine.create(tmp_path / "o_nopack")
    (eng_np.root / "objects" / "pack").rmdir()
    eng_np.erase(bytes(32), by_kind="person", by_value="t", reason="gone")
    eng_np.close()
    eng_o.close()

    # _refs: _is_ancestor with unknown ancestor, monotone conflict RefConflict,
    # and _head_lock __exit__ when lock vanished / token changed.
    eng_rf = ObjectEngine.create(tmp_path / "rf_edges")
    refs_rf = RefEngine(
        eng_rf,
        {
            "mono": NamespaceConfig(mutation="monotone", durability="os"),
            "vol": NamespaceConfig(mutation="volatile", durability="os"),
        },
    )
    d_a = eng_rf.put(b"a")
    d_b = eng_rf.put(b"b")
    assert refs_rf._is_ancestor(bytes(32), d_a) is False
    with pytest.raises(RefConflict):
        refs_rf._check_mutation_policy(
            "mono", refs_rf.namespaces["mono"], "k", [d_a, d_b], d_a
        )
    eng_rf.close()

    # _store: reachable on SRP1 internal node, fetch PolicyDenied, offline OriginHint,
    # and views() with Entry + nested dir.
    ns = Namespace("docs", mutation="volatile", history="none")
    st_deny_src = FakeTierBackend()
    target_d = Digest("sha256", hashlib.sha256(b"forbidden").hexdigest())
    st_deny_src.inject_policy_denied(
        f"objects/sha256/{target_d.encoded[:2]}/{target_d.encoded[2:]}", 403
    )
    st = Store.create(
        tmp_path / "st_edges",
        namespaces=[ns],
        sources=[st_deny_src],
        offline=True,
    )
    with pytest.raises(PolicyDenied):
        st.fetch(target_d)
    leaf_d = st.put(b"leaf")
    leaf_raw = bytes.fromhex(leaf_d.encoded)
    internal = ProllyInternal(
        schema_id=SCHEMA_REFS,
        level=1,
        children=(
            ProllyChild(
                max_key=b"z",
                child=leaf_raw,
                subtree_count=1,
                subtree_bytes=4,
            ),
        ),
    )
    int_d = st.put(internal.encode())
    assert leaf_d in st.reachable(int_d)
    st.close()

    # _sweep: empty store rebuilds midx, non-pruned parent version,
    # blob_maybe_structured with KIND_HINT_STRUCTURED, dead loose vanishing mid-sweep.
    eng_sw = ObjectEngine.create(
        tmp_path / "sw_edges", policy=StoragePolicy(pack_threshold=16)
    )
    refs_sw = RefEngine(eng_sw, {"ns": NamespaceConfig(mutation="volatile")})
    eng_sw._midx = None
    assert sweep(eng_sw, refs_sw).reachable_objects == 0

    hidden_tree_d = eng_sw.put(RawTree.of([]).encode())
    att_blob_d = eng_sw.put(RawTree.of([]).encode())
    parent_v_d = eng_sw.put(Version(tree=hidden_tree_d, parents=()).encode())
    child_v_d = eng_sw.put(
        Version(
            tree=hidden_tree_d,
            parents=(parent_v_d,),
            attachments={"x": att_blob_d},
        ).encode()
    )
    # Extra undeclared ref pointing to child_v_d.
    refs_sw._refs_dir.mkdir(parents=True, exist_ok=True)
    (refs_sw._refs_dir / "ext").write_bytes(child_v_d)
    # Put a loose dead blob and remove it on disk so stat() raises FileNotFoundError.
    ghost_d = eng_sw.put(b"ghost-loose-payload-" * 3)
    eng_sw.seal()
    eng_sw._loose_path(ghost_d).unlink()
    sw_res = sweep(eng_sw, refs_sw, grace_ns=-(10**12))
    assert sw_res.reachable_objects >= 2
    eng_sw.close()


def test_final_branch_polish(tmp_path: Path) -> None:
    # _objects: put() auto-seal when arena.payload_bytes >= pack_target.
    auto_eng = ObjectEngine.create(
        tmp_path / "auto_seal", policy=StoragePolicy(pack_target=4096)
    )
    d_auto = auto_eng.put(os.urandom(5000))
    assert auto_eng.stat(d_auto).location == "packed"
    # TokenLock.__exit__ when _token is already None.
    tl = threading.Lock()
    sl = TokenLock(auto_eng._index_dir / "seal.lock", thread_lock=tl, label="seal lock")
    tl.acquire()
    sl.__exit__(None, None, None)
    # _source_packs cache hit on second miss.
    cached_src = FakeTierBackend(
        capabilities=TierCapabilities(random_read=True, list_prefix=True)
    )
    c_eng = ObjectEngine.create(tmp_path / "cache_src", sources=[cached_src])
    with pytest.raises(MissingObject):
        c_eng.get(bytes(32))
    with pytest.raises(MissingObject):
        c_eng.get(bytes(32))
    # open_stream on absent object whose source raises MissingObject on head().
    with pytest.raises(MissingObject):
        c_eng.open_stream(bytes(32))
    c_eng.close()
    auto_eng.close()

    # _refs: _is_ancestor diamond hitting seen set + non-ref_meta header
    # + meta_updates retaining deleted key.
    rf_eng = ObjectEngine.create(tmp_path / "rf_pol")
    rf = RefEngine(
        rf_eng,
        {
            "ns": NamespaceConfig(mutation="volatile", durability="os"),
        },
    )
    empty_t = rf._empty_tree()
    v0 = rf_eng.put(Version(tree=empty_t, parents=()).encode())
    v1a = rf_eng.put(
        Version(tree=empty_t, parents=(v0,), headers=(("b", "1"),)).encode()
    )
    v1b = rf_eng.put(
        Version(tree=empty_t, parents=(v0,), headers=(("b", "2"),)).encode()
    )
    ver2 = rf_eng.put(Version(tree=empty_t, parents=tuple(sorted([v1a, v1b]))).encode())
    assert rf._is_ancestor(bytes(32), ver2) is False
    rf.set_ref("ns", "h", empty_t, headers=[("custom", "val")], meta_updates={"h": "1"})
    rf.set_ref("ns", "h", None, meta_updates={"h": "kept"})
    # _head_lock __exit__ with deleted lock and wrong token.
    with rf._head_lock("ns"):
        rf._lock_path("ns").unlink()
    with rf._head_lock("ns"):
        rf._lock_path("ns").write_bytes(
            cbor.encode({"pid": os.getpid(), "token": "wrong", "at_ns": time.time_ns()})
        )
    rf._lock_path("ns").unlink()
    rf_eng.close()

    # _store: seal(), evict() absent, scrub() with midx=None,
    # record() with non-ref_meta header & bad row, reachable() edge cases,
    # Tree.decode unknown kind, _ProgressingSourceWrapper Unreachable without status.
    ns = Namespace("docs", mutation="volatile", history="none")
    st = Store.create(tmp_path / "st_pol", namespaces=[ns])
    st.seal()
    absent_d = Digest("sha256", "0" * 64)
    assert st.evict(absent_d) is False
    st.engine._midx = None
    assert st.scrub().checked == 0

    # Record with custom header + malformed ref_meta attachment row.
    bad_meta_root = build_from_sorted(
        st.ref_engine._blocks,
        [(b"bad", [1, 2])],
        schema_id=SCHEMA_GENERIC,
    )
    v_hdr = st.engine.put(
        Version(
            tree=st.ref_engine._empty_tree(),
            parents=(),
            attachments={"ref_meta": bad_meta_root},
            headers=(("other", 1),),
        ).encode()
    )
    st.ref_engine._write_head("docs", v_hdr, "os")
    assert st.ref_engine.get_ref_meta("docs", "absent") is None
    assert st.ref_engine.get_ref_meta("docs", "bad") == [1, 2]
    assert st.record("docs", "bad") is None
    st.ref_engine.set_ref("docs", "bad", None, meta_updates={"bad": None})
    head_after_drop = st.ref_engine.head_version("docs")
    assert head_after_drop is not None and "ref_meta" not in head_after_drop.attachments
    assert st.ref_engine.get_ref_meta("docs", "bad") is None
    # Empty namespace get_ref_meta, empty clock stamp, and malformed meta_raw fallback.
    from livery.strongroom import Subject

    empty_st = Store.create(
        tmp_path / "st_empty_meta", namespaces=[ns], clock=lambda: ""
    )
    assert empty_st.ref_engine.get_ref_meta("docs", "x") is None
    ed = empty_st.put(b"empty-clock")
    empty_st.set_ref("docs", "k", ed, by=Subject("person", "w"))
    ed_raw = bytes.fromhex(ed.encoded)
    empty_st.ref_engine.set_ref(
        "docs", "k", ed_raw, meta_updates={"k": [ed_raw, "person", "w", "", "bad"]}
    )
    fallback_rec = empty_st.record("docs", "k")
    assert fallback_rec is not None and fallback_rec.by.value == "unknown"
    empty_st.close()
    # Store.drop with index/views/ present but strongroom.cbor absent.
    no_manifest_views = tmp_path / "no_manifest_views"
    (no_manifest_views / "index" / "views").mkdir(parents=True)
    assert Store.drop(no_manifest_views) is True

    # reachable() on SCHEMA_DIRECTORY with short list & SCHEMA_GENERIC leaf.
    short_dir = build_from_sorted(
        st.ref_engine._blocks,
        [(b"x", [KIND_BLOB, 1])],
        schema_id=SCHEMA_GENERIC,
    )
    short_d = Digest("sha256", short_dir.hex())
    assert short_d in st.reachable(short_d)

    # _ProgressingSourceWrapper Unreachable without status.
    notes: list[str] = []
    wrap = _store._ProgressingSourceWrapper(
        FakeTierBackend(), FakeTierBackend(), notes.append
    )
    wrap._report(Unreachable("offline"))
    assert notes and "offline" in notes[0]

    # Store.view with parked FIFO entry.
    fifo_t = RawTree.of([TreeEntry(KIND_FIFO, "pipe")])
    fifo_d = st.put(fifo_t.encode())
    v_fifo = st.view(fifo_d, tmp_path / "fifo_view", writable=True)
    assert any(e.rung == "parked" for e in v_fifo.entries)
    st.drop_view(v_fifo.id)
    st.close()

    # _sweep: marked_extra (absent ChunkSeg digest), SRV1 traversed as any_node,
    # pruned head version skipped, and dead pack vanished before stat().
    sw_eng = ObjectEngine.create(tmp_path / "sw_pol")
    sw_refs = RefEngine(sw_eng, {"ns": NamespaceConfig(mutation="volatile")})
    ghost_chunk = hashlib.sha256(b"never-stored-chunk").digest()
    rec_d = sw_eng.put(
        Recipe(total_size=5, segments=(ChunkSeg(ghost_chunk, 5),)).encode()
    )
    parent_v = sw_eng.put(Version(tree=rec_d, parents=()).encode())
    child_v = sw_eng.put(Version(tree=rec_d, parents=(parent_v,)).encode())
    t_ver = sw_eng.put(RawTree.of([TreeEntry(KIND_VERSION, "v", 0, child_v)]).encode())
    # Wrap child_v under KIND_TREE so sweep visits SRV1 in the `any_node` branch.
    t_any = sw_eng.put(RawTree.of([TreeEntry(KIND_TREE, "v", 0, child_v)]).encode())
    top_t = sw_eng.put(
        RawTree.of(
            [
                TreeEntry(KIND_TREE, "a", 0, t_ver),
                TreeEntry(KIND_TREE, "b", 0, t_any),
            ]
        ).encode()
    )
    sw_refs.set_ref("ns", "r", top_t)
    # Create a dead pack and delete it before sweep calls pack_path.stat().
    dead_d = sw_eng.put(b"vanishing-pack-obj")
    sw_eng.seal()
    dead_pack = sw_eng.stat(dead_d).pack_name
    assert dead_pack is not None
    (sw_eng._pack_dir / dead_pack).unlink()
    # Pruned head version skipped cleanly.
    pruned_head = sw_eng.put(Version(tree=sw_refs._empty_tree(), parents=()).encode())
    pruned_dir = sw_eng.root / "index" / "pruned"
    pruned_dir.mkdir(parents=True, exist_ok=True)
    (pruned_dir / f"{pruned_head.hex()}.cbor").write_bytes(
        PrunedCut(pruned_head, "ns", time.time_ns()).encode()
    )
    (sw_refs._refs_dir / "pruned_ns").write_bytes(pruned_head)
    from unittest.mock import patch

    from livery.strongroom._backends._local import read_bytes_retry as _orig_read

    def _flaky_read(path: Path) -> bytes:
        if path.name == "pruned_ns":
            raise OSError("transient")
        return _orig_read(path)

    with patch("livery.strongroom._sweep.read_bytes_retry", side_effect=_flaky_read):
        res = sweep(sw_eng, sw_refs, grace_ns=-(10**12))
    res = sweep(sw_eng, sw_refs, grace_ns=-(10**12))
    assert res.reachable_objects >= 1
    sw_eng.close()

    # _views: path() returns cached file when already extracted.
    v_eng = ObjectEngine.create(tmp_path / "v_pol")
    vb_d = v_eng.put(b"cached-blob")
    v_eng.seal()
    first_p = _views.path(v_eng, vb_d)
    assert _views.path(v_eng, vb_d) == first_p
    v_eng.close()


def test_ultra_branch_closure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # _store: _raw_digest bytes & wrong algo; Entry.from_tree_entry edge cases;
    # Tree.decode skipping non-mapped kind; _ProgressingSourceWrapper HTTP status;
    # objects() with midx=None; reachable() SCHEMA_DIRECTORY/GENERIC variations;
    # capture() skipping FIFO.
    assert _store._raw_digest(b"\x01" * 32, "sha256") == b"\x01" * 32
    with pytest.raises(FormatError) as exc_info:
        _store._raw_digest(Digest("sha256", "0" * 64), "blake3")
    assert exc_info.value.code == "unknown_algorithm"
    assert str(exc_info.value)
    with pytest.raises(FormatError) as exc_info:
        Entry.from_tree_entry(TreeEntry(KIND_FIFO, "p"))
    assert exc_info.value.code == "invalid_digest"
    assert str(exc_info.value)
    fake_te = TreeEntry(KIND_FIFO, "p")
    object.__setattr__(fake_te, "digest", bytes(32))
    with pytest.raises(FormatError) as exc_info:
        Entry.from_tree_entry(fake_te)
    assert exc_info.value.code == "unknown_kind"
    assert str(exc_info.value)

    mixed_raw = RawTree.of(
        [
            TreeEntry(KIND_BLOB, "a", 1, bytes(32)),
            TreeEntry(KIND_FIFO, "p"),
        ]
    ).encode()
    decoded_mixed = Tree.decode(mixed_raw)
    assert len(decoded_mixed.entries) == 1

    notes: list[str] = []
    wrap = _store._ProgressingSourceWrapper(
        FakeTierBackend(), FakeTierBackend(), notes.append
    )
    wrap._report(Unreachable("down", status=503))
    assert any("HTTP 503" in n for n in notes)

    st = Store.create(tmp_path / "st_u")
    st.engine._midx = None
    assert st.objects() == []
    st.engine._midx = None
    assert st.scrub().checked == 0

    b32 = bytes(range(32))
    dir_mix = build_from_sorted(
        st.ref_engine._blocks,
        [
            (b"a", [KIND_FIFO]),
        ],
        schema_id=SCHEMA_DIRECTORY,
    )
    gen_mix = build_from_sorted(
        st.ref_engine._blocks,
        [
            (b"a", b32),
            (b"b", 123),
        ],
        schema_id=SCHEMA_GENERIC,
    )
    d_dm = Digest("sha256", dir_mix.hex())
    d_gm = Digest("sha256", gen_mix.hex())
    assert d_dm in st.reachable(d_dm)
    assert Digest("sha256", b32.hex()) in st.reachable(d_gm)

    if hasattr(os, "mkfifo"):
        cap_dir = tmp_path / "cap_fifo"
        cap_dir.mkdir()
        (cap_dir / "ok.txt").write_bytes(b"ok")
        os.mkfifo(cap_dir / "pipe")
        st.collect(cap_dir)
        # _views.collect() skipping FIFO and with stat_cache=False.
        _views.collect(st.engine, cap_dir, stat_cache=False)

    st.close()

    # _views: malformed stat cache row + _materialize_blob fallback.
    ve = ObjectEngine.create(tmp_path / "ve_u")
    sc_dir = tmp_path / "sc_target"
    sc_dir.mkdir()
    (sc_dir / "f.txt").write_bytes(b"hello")
    sc_p = _views._stat_cache_path(ve, sc_dir)
    sc_p.parent.mkdir(parents=True, exist_ok=True)
    sc_p.write_bytes(cbor.encode({"bad": [1, 2]}))
    assert _views._load_stat_cache(ve, sc_dir) == ({}, 0)
    ve.close()

    # _sweep: empty writers dir, empty refs dir, midx=None, duplicate absent
    # ChunkSeg + absent attachment (marked_extra + _is_structured_hint None),
    # SCHEMA_REFS with list containing non-bytes and int value, dead pack kept
    # by grace_ns.
    sw_e = ObjectEngine.create(tmp_path / "sw_u")
    sw_r = RefEngine(sw_e, {"ns": NamespaceConfig(mutation="volatile")})
    shutil.rmtree(sw_e._writers_dir)
    shutil.rmtree(sw_r._refs_dir)
    sw_e._midx = None
    assert sweep(sw_e, sw_r).reachable_objects == 0
    sw_r._refs_dir.mkdir(parents=True, exist_ok=True)

    ghost = hashlib.sha256(b"absent-ghost").digest()
    rec_g = sw_e.put(
        Recipe(
            total_size=10,
            segments=(ChunkSeg(ghost, 5), ChunkSeg(ghost, 5)),
        ).encode()
    )
    empty_td = sw_r._empty_tree()
    refs_d = build_from_sorted(
        sw_r._blocks,
        [
            (b"a", rec_g),
            (b"b", sorted([rec_g, empty_td])),
        ],
        schema_id=SCHEMA_REFS,
    )
    ver_g = sw_e.put(
        Version(tree=refs_d, parents=(), attachments={"g": ghost}).encode()
    )
    sw_r._write_head("ns", ver_g, "os")
    sw_e.put(b"fresh-dead-pack-obj")
    sw_e.seal()
    res_u = sweep(sw_e, sw_r, grace_ns=10**12)
    assert res_u.deleted_packs == 0
    assert res_u.reachable_objects >= 3
    sw_e.close()

    # _refs: set_refs with matching expected + retaining ref_meta when
    # meta_updates is None.
    re_e = ObjectEngine.create(tmp_path / "re_u")
    re_r = RefEngine(re_e, {"ns": NamespaceConfig(mutation="volatile")})
    et = re_r._empty_tree()
    re_r.set_ref("ns", "k", et, meta_updates={"k": "meta1"})
    re_r.set_ref("ns", "k", et, expected=et, meta_updates=None)
    re_r.set_refs("ns", {"k": None}, meta_updates={"k": "keep"})
    re_r.set_refs("ns", {"k": et}, meta_updates=None)
    re_r.set_ref("ns", "k", et, meta_updates={"missing": None})
    re_r.set_ref("ns", "empty_rm", None, meta_updates={"empty_rm": None})
    re_e.close()
    # Remote pack listing with optional pack_sizes populates _source_pack_sizes cache.
    ps_src = ObjectEngine.create(tmp_path / "ps_src")
    ps_d = ps_src.put(b"pack-size-cache-payload")
    ps_src.seal()
    ps_listing = ps_src.build_listing(include_pack_sizes=True)
    assert ps_listing.pack_sizes
    ps_src.write_listing(include_pack_sizes=True)
    ps_backend = FakeTierBackend(
        capabilities=TierCapabilities(random_read=True, list_prefix=False)
    )
    for rel_key in [
        "listing.cbor",
        *[f"objects/pack/{pn}" for pn in ps_listing.packs],
        *[f"objects/pack/{pn.removesuffix('.pack')}.idx" for pn in ps_listing.packs],
    ]:
        ps_backend.put(rel_key, (ps_src.root / rel_key).read_bytes())
    ps_client = ObjectEngine.create(tmp_path / "ps_client", sources=[ps_backend])
    assert ps_client.get(ps_d) == b"pack-size-cache-payload"
    assert ps_client._source_pack_sizes
    ps_client.close()
    ps_src.close()

    # _compact: candidate_dict_d already in store's plains when dict_total < std_total.
    ce = ObjectEngine.create(tmp_path / "ce_u")
    samples = [
        f'{{"prefix":"common-shared-dictionary-payload-xyz-{i:04d}","v":{i}}}'.encode()
        for i in range(40)
    ]
    for s in samples:
        ce.put(s)
    ce.seal()
    dict_b = train_dictionary(samples, dict_size=4096)
    ce.put(dict_b)
    ce.seal()
    monkeypatch.setattr(
        "livery.strongroom._compact.train_dictionary",
        lambda _s, *, dict_size: dict_b,
    )
    compact(ce, train_dict=True, dict_size=4096)
    ce.close()


def test_final_100_percent_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.strongroom._backends._http import HttpTierBackend
    from livery.strongroom._prolly_map import diff

    # _objects: build_listing with no pack_dir + non-digest file in alg_dir;
    # _fetch_from_sources with random_read=False; open_stream with on_fallback=None.
    no_rand = FakeTierBackend(capabilities=TierCapabilities(random_read=False))
    oe = ObjectEngine.create(tmp_path / "oe_p", sources=[no_rand])
    shutil.rmtree(oe._pack_dir)
    odd_dir = oe.root / "objects" / "sha256" / "aa"
    odd_dir.mkdir(parents=True, exist_ok=True)
    (odd_dir / "notadigest").write_bytes(b"x")
    listing = oe.build_listing()
    assert listing.packs == ()
    with pytest.raises(MissingObject):
        oe.get(bytes(32))
    oe.close()

    remote_src = FakeTierBackend(capabilities=TierCapabilities(random_read=False))
    rem_data = b"remote-stream-bytes"
    rem_d = hashlib.sha256(rem_data).digest()
    remote_src.put(f"objects/sha256/{rem_d.hex()[:2]}/{rem_d.hex()[2:]}", rem_data)
    oe2 = ObjectEngine.create(tmp_path / "oe_p2", sources=[remote_src])
    with oe2.open_stream(rem_d, on_fallback=None) as stream:
        assert stream.read() == rem_data
    oe2.close()

    # _sweep: dead pack kept by grace_ns when pack contains zero live entries.
    sw_e = ObjectEngine.create(tmp_path / "sw_p")
    sw_r = RefEngine(sw_e, {"ns": NamespaceConfig(mutation="volatile")})
    sw_e.put(b"isolated-dead-pack-obj")
    sw_e.seal()
    live_t = sw_e.put(RawTree.of([]).encode())
    sw_r.set_ref("ns", "r", live_t)
    res = sweep(sw_e, sw_r, grace_ns=10**12)
    assert res.deleted_packs == 0
    sw_e.close()

    # _views: _materialize_blob fallback when all rungs fail once;
    # view() cleanup when stage already removed; verify_annotations skipping FIFO.
    ve = ObjectEngine.create(
        tmp_path / "ve_p",
        policy=StoragePolicy(pack_threshold=4),
    )
    vb = ve.put(b"mat-blob")
    orig_clone = _rungs.CLONE
    orig_copy = _rungs.copy
    copy_calls = 0

    def _no_clone(src: Path, dst: Path) -> None:
        raise _rungs.RungUnavailable("no clone")

    def _flaky_copy(src: Path, dst: Path) -> None:
        nonlocal copy_calls
        copy_calls += 1
        if copy_calls == 1:
            raise _rungs.RungUnavailable("first copy fails")
        orig_copy(src, dst)

    monkeypatch.setattr(_rungs, "CLONE", _no_clone)
    monkeypatch.setattr(_rungs, "copy", _flaky_copy)
    dest_p = tmp_path / "mat_dest"
    _views._materialize_blob(ve, vb, dest_p, executable=False, writable=True)
    assert dest_p.read_bytes() == b"mat-blob"
    monkeypatch.setattr(_rungs, "CLONE", orig_clone)
    monkeypatch.setattr(_rungs, "copy", orig_copy)

    fifo_d = ve.put(RawTree.of([TreeEntry(KIND_FIFO, "pipe")]).encode())
    ann = Annotation(
        target=fifo_d,
        rules=(AnnotationRule(prefix="", claims={"k": "v"}),),
    )
    _views.check_required_annotations(ve, fifo_d, ann, required_keys=("k",))

    def _fail_and_drop_stage(*args: object, **kwargs: object) -> None:
        dest = args[2]
        assert isinstance(dest, Path)
        shutil.rmtree(dest.parent, ignore_errors=True)
        raise RuntimeError("boom")

    monkeypatch.setattr(_views, "_materialize_blob", _fail_and_drop_stage)
    blob_tree = ve.put(RawTree.of([TreeEntry(KIND_BLOB, "a", 8, vb)]).encode())
    with pytest.raises(RuntimeError) as exc_info:
        _views.view(ve, blob_tree, tmp_path / "fail_view", writable=True)
    assert str(exc_info.value)
    ve.close()

    # _backends/_http: get_ranges when server returns shorter bytes than requested.
    hb = HttpTierBackend("https://example.invalid")
    monkeypatch.setattr(hb, "get_range", lambda key, off, length, *, grant=None: b"ab")
    assert hb.get_ranges("k", [(0, 4)]) == []

    # _prolly_map: diff two multi-level trees with mismatched child spans.
    pe = ObjectEngine.create(tmp_path / "pe_p")
    p_blocks = EngineBlockStore(pe)
    keys_a = [(f"k{i:04d}".encode(), i) for i in range(600)]
    keys_b = [(f"k{i:04d}".encode(), i) for i in range(250)]
    root_a = build_from_sorted(p_blocks, keys_a)
    root_b = build_from_sorted(p_blocks, keys_b)
    changes_ab = list(diff(p_blocks, root_a, root_b))
    changes_ba = list(diff(p_blocks, root_b, root_a))
    assert len(changes_ab) == 350
    assert len(changes_ba) == 350
    pe.close()

    from livery.strongroom._digest import digest_of

    with pytest.raises(FormatError) as fmt_exc:
        Digest.parse("md5:" + "0" * 32)
    assert fmt_exc.value.code == "unknown_algorithm"
    assert str(fmt_exc.value)
    with pytest.raises(FormatError) as fmt_exc:
        Digest.parse("sha256:0123")
    assert fmt_exc.value.code == "invalid_digest"
    assert str(fmt_exc.value)
    assert Digest("sha256", "ab" + "0" * 62).path_parts == ("sha256", "ab", "0" * 62)
    with pytest.raises(FormatError) as fmt_exc:
        digest_of(b"x", algorithm="md5")
    assert fmt_exc.value.code == "unknown_algorithm"
    assert str(fmt_exc.value)

    lb_dup = LocalTierBackend(tmp_path / "lb_dup")
    assert lb_dup.put("k", b"1", if_none_match=True) is True
    assert lb_dup.put("k", b"1", if_none_match=True) is False


def test_rungs_cross_platform_seams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ctypes
    import ctypes.util
    import types

    from livery.strongroom._formats._prolly import (
        ProllyChild,
        ProllyInternal,
        ProllyLeaf,
    )
    from livery.strongroom._prolly_map import diff

    src = tmp_path / "r_src"
    src.write_bytes(b"data")
    dst = tmp_path / "r_dst"

    # _rungs._darwin_libc() missing libc and clone_darwin success/error paths.
    monkeypatch.setattr(_rungs, "_DARWIN_LIBC", None)
    monkeypatch.setattr(ctypes.util, "find_library", lambda _n: None)
    with pytest.raises(_rungs.RungUnavailable) as exc_info:
        _rungs._darwin_libc()
    assert exc_info.value.code == "rung_unavailable"
    assert str(exc_info.value)

    monkeypatch.setattr(
        _rungs,
        "_DARWIN_LIBC",
        types.SimpleNamespace(clonefile=lambda _s, _d, _f: 0),
    )
    _rungs.clone_darwin(src, dst)

    monkeypatch.setattr(
        _rungs,
        "_DARWIN_LIBC",
        types.SimpleNamespace(clonefile=lambda _s, _d, _f: -1),
    )
    monkeypatch.setattr(ctypes, "get_errno", lambda: 22)
    with pytest.raises(_rungs.RungUnavailable) as exc_info:
        _rungs.clone_darwin(src, dst)
    assert exc_info.value.code == "rung_unavailable"
    assert str(exc_info.value)

    # _rungs.clone_linux success and FICLONE OSError fallback (works on all OSes).
    real_fcntl = sys.modules.get("fcntl")
    if real_fcntl is None:
        fake_fcntl = types.ModuleType("fcntl")
        monkeypatch.setitem(sys.modules, "fcntl", fake_fcntl)
        target_fcntl: Any = fake_fcntl
    else:
        target_fcntl = real_fcntl
    monkeypatch.setattr(target_fcntl, "ioctl", lambda _dfd, _op, _sfd: 0, raising=False)
    _rungs.clone_linux(src, dst)

    def _fail_ioctl(_dfd: int, _op: int, _sfd: int) -> int:
        raise OSError(95, "not supported")

    monkeypatch.setattr(target_fcntl, "ioctl", _fail_ioctl, raising=False)
    with pytest.raises(_rungs.RungUnavailable) as exc_info:
        _rungs.clone_linux(src, dst)
    assert exc_info.value.code == "rung_unavailable"
    assert str(exc_info.value)
    assert not dst.exists()

    # _rungs.clone_unavailable, hardlink, _symlink, remove, remove_tree seams.
    with pytest.raises(_rungs.RungUnavailable) as exc_info:
        _rungs.clone_unavailable(src, dst)
    assert exc_info.value.code == "rung_unavailable"
    assert str(exc_info.value)
    with pytest.raises(_rungs.RungUnavailable) as exc_info:
        _rungs.hardlink(tmp_path / "missing_src", dst)
    assert exc_info.value.code == "rung_unavailable"
    assert str(exc_info.value)

    orig_symlink = os.symlink

    def _deny_symlink(*_a: object, **_kw: object) -> None:
        raise OSError(1, "denied")

    monkeypatch.setattr(os, "symlink", _deny_symlink)
    with pytest.raises(_rungs.RungUnavailable) as exc_info:
        _rungs._symlink("t", tmp_path / "bad_sym")
    assert exc_info.value.code == "rung_unavailable"
    assert str(exc_info.value)
    monkeypatch.setattr(os, "symlink", orig_symlink)

    _rungs.remove(tmp_path / "nonexistent_file")

    ro_f = tmp_path / "ro_f"
    ro_f.write_bytes(b"x")
    unlink_calls = 0

    def _flaky_unlink(path: Path) -> None:
        nonlocal unlink_calls
        unlink_calls += 1
        if unlink_calls == 1:
            raise PermissionError("ro")
        os.unlink(path)

    monkeypatch.setattr(_rungs, "_unlink", _flaky_unlink)
    _rungs.remove(ro_f)
    assert not ro_f.exists()

    ro_d = tmp_path / "ro_d"
    (ro_d / "sub").mkdir(parents=True)
    (ro_d / "sub" / "f").write_bytes(b"x")
    rmtree_calls = 0

    def _flaky_rmtree(path: Path) -> None:
        nonlocal rmtree_calls
        rmtree_calls += 1
        if rmtree_calls == 1:
            raise PermissionError("ro")
        shutil.rmtree(path)

    monkeypatch.setattr(_rungs, "_rmtree", _flaky_rmtree)
    _rungs.remove_tree(ro_d)
    assert not ro_d.exists()

    # _backends/_local.py lines 225-226: os.link FileExistsError race.
    orig_link = os.link
    lb_race = LocalTierBackend(tmp_path / "lb_race")

    def _race_link(_src: Path | str, target: Path | str) -> None:
        Path(target).write_bytes(b"winner")
        raise FileExistsError

    monkeypatch.setattr(os, "link", _race_link)
    assert lb_race.put("race.bin", b"loser", if_none_match=True) is False
    monkeypatch.setattr(os, "link", orig_link)

    # _store.py (716->717, 898->905) and _sweep.py (95->96) with midx=None.
    st_m = Store.create(tmp_path / "st_midx_none")
    monkeypatch.setattr(st_m.engine, "seal", lambda: [])
    monkeypatch.setattr(st_m.engine, "_load_midx_if_present", lambda: None)
    st_m.engine._midx = None
    assert st_m.objects() == []
    st_m.engine._midx = None
    assert st_m.scrub().checked == 0
    st_m.engine._midx = None
    assert sweep(st_m.engine, st_m.ref_engine).reachable_objects == 0
    st_m.close()

    # _prolly_map.py (658->675, 679->683, 683->687): asymmetric internal nodes.
    pe = ObjectEngine.create(tmp_path / "pe_asym")
    pb = EngineBlockStore(pe)
    leaf1 = pe.put(ProllyLeaf(SCHEMA_GENERIC, ((b"a", 1),)).encode())
    leaf2 = pe.put(ProllyLeaf(SCHEMA_GENERIC, ((b"c", 2),)).encode())
    leaf_all = pe.put(ProllyLeaf(SCHEMA_GENERIC, ((b"a", 1), (b"c", 3))).encode())
    int_two = pe.put(
        ProllyInternal(
            SCHEMA_GENERIC,
            1,
            (
                ProllyChild(b"a", leaf1, 1, 10),
                ProllyChild(b"c", leaf2, 1, 10),
            ),
        ).encode()
    )
    int_one = pe.put(
        ProllyInternal(
            SCHEMA_GENERIC,
            1,
            (ProllyChild(b"c", leaf_all, 2, 20),),
        ).encode()
    )
    assert len(list(diff(pb, int_two, int_one))) == 1
    assert len(list(diff(pb, int_one, int_two))) == 1
    pe.close()


def test_ci_linux_windows_union_polish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ctypes
    import ctypes.util
    import stat
    import types

    from livery.strongroom import _objects as objects_mod
    from livery.strongroom._formats._prolly import (
        ProllyChild,
        ProllyInternal,
        ProllyLeaf,
    )
    from livery.strongroom._prolly_map import diff

    # 1. Darwin _default_fullfsync on Linux/Windows (_backends/_local.py:72-78).
    fcntl_calls: list[tuple[int, int, int]] = []

    def _fake_fcntl(fd: int, cmd: int, arg: int = 0) -> int:
        fcntl_calls.append((fd, cmd, arg))
        return 0

    with monkeypatch.context() as m:
        existing_fcntl = sys.modules.get("fcntl")
        if existing_fcntl is not None:
            m.setattr(existing_fcntl, "fcntl", _fake_fcntl, raising=False)
            m.setattr(existing_fcntl, "F_FULLFSYNC", 51, raising=False)
        else:
            fake_mod: Any = types.ModuleType("fcntl")
            fake_mod.fcntl = _fake_fcntl
            fake_mod.F_FULLFSYNC = 51
            m.setitem(sys.modules, "fcntl", fake_mod)
        m.setattr(sys, "platform", "darwin")
        _local._default_fullfsync(11)
        assert fcntl_calls == [(11, 51, 0)]

    # 2. Darwin _darwin_libc() CDLL initialization on Linux/Windows (_rungs.py:52-56).
    with monkeypatch.context() as m:
        m.setattr(_rungs, "_DARWIN_LIBC", None)
        m.setattr(ctypes.util, "find_library", lambda _name: "libc.dylib")

        def _fake_cdll(name: str, **_kw: Any) -> Any:
            return types.SimpleNamespace(name=name)

        m.setattr(ctypes, "CDLL", _fake_cdll)
        libc_obj: Any = _rungs._darwin_libc()
        assert libc_obj.name == "libc.dylib"

    # 3. _rungs._writable early return on symlink (_rungs.py:148-149).
    with monkeypatch.context() as m:

        def _fake_lstat(_p: Any) -> Any:
            return types.SimpleNamespace(st_mode=stat.S_IFLNK | 0o777)

        m.setattr(os, "lstat", _fake_lstat)
        _rungs._writable(tmp_path / "dangling_sym")

    # 4. Zero-attempt loop exits (_local.py:35,47; _objects.py:536).
    z_eng = ObjectEngine.create(tmp_path / "z_eng")
    with monkeypatch.context() as m:
        m.setattr(_local, "_WIN_RETRY_ATTEMPTS", 0)
        m.setattr(objects_mod, "_WIN_RETRY_ATTEMPTS", 0)
        _local.unlink_atomic(tmp_path / "nope")
        _local.replace_atomic(tmp_path / "a", tmp_path / "b")
        with pytest.raises(OSError):
            z_eng._append_verified_log_locked(bytes(32), 1, 0)
    z_eng.close()

    # 5. Asymmetric trailing-child ProllyInternal diff (_prolly_map.py:658-687).
    pe = ObjectEngine.create(tmp_path / "pe_trail")
    pb = EngineBlockStore(pe)
    leaf1 = pe.put(ProllyLeaf(SCHEMA_GENERIC, ((b"a", 1),)).encode())
    leaf2 = pe.put(ProllyLeaf(SCHEMA_GENERIC, ((b"c", 2),)).encode())
    int_short = pe.put(
        ProllyInternal(
            SCHEMA_GENERIC,
            1,
            (ProllyChild(b"a", leaf1, 1, 10),),
        ).encode()
    )
    int_long = pe.put(
        ProllyInternal(
            SCHEMA_GENERIC,
            1,
            (
                ProllyChild(b"a", leaf1, 1, 10),
                ProllyChild(b"c", leaf2, 1, 10),
            ),
        ).encode()
    )
    assert len(list(diff(pb, int_short, int_long))) == 1
    assert len(list(diff(pb, int_long, int_short))) == 1
    pe.close()

    # 6. RefEngine.list_refs non-bytes/non-list fallthrough & _head_lock LockTimeout.
    r_eng = ObjectEngine.create(tmp_path / "r_eng")
    rf = RefEngine(r_eng, namespaces={"ns": NamespaceConfig()})
    d = r_eng.put(b"val")
    rf.set_ref("ns", "k", d)
    with monkeypatch.context() as m:
        m.setattr(
            "livery.strongroom._refs.prolly_range_iter",
            lambda *_a, **_kw: iter([(b"k", 123)]),
        )
        assert rf.list_refs("ns") == {}
    rf._lock_path("ns").write_bytes(
        cbor.encode({"pid": os.getpid(), "token": "held", "at_ns": time.time_ns()})
    )
    with monkeypatch.context() as m:
        m.setattr(rf, "_lock_timeout", 0.0)
        with pytest.raises(LockTimeout), rf._head_lock("ns"):
            pass
    rf._lock_path("ns").unlink()
    r_eng.close()

    # 7a. _views.path loose-stat missing-file fallthrough (_views.py:86->88).
    v_eng = ObjectEngine.create(tmp_path / "v_eng")
    bd = v_eng.put(b"abc")
    v_eng.seal()
    with monkeypatch.context() as m:
        m.setattr(
            v_eng,
            "stat",
            lambda _d: objects_mod.ObjectStat(
                digest=bd, size=3, location="loose", pack_name=None
            ),
        )
        extracted = _views.path(v_eng, bd)
        assert extracted.read_bytes() == b"abc"
    v_eng.close()

    # 7b. Store.view records actual rungs returned by _views.view.
    st = Store.create(tmp_path / "st_park")
    td = st.put(Tree.of([]).encode())
    view_at = tmp_path / "park_at"

    def _fake_view(*_a: Any, **_kw: Any) -> _views.ViewReport:
        view_at.mkdir(parents=True, exist_ok=True)
        (view_at / _views.VIEW_MARKER_NAME).write_bytes(b"m")
        (view_at / "p.txt").write_bytes(b"x")
        return _views.ViewReport(
            view_id="vp1",
            at=view_at,
            entries=1,
            escaped={},
            parked=("p.txt",),
            over_limit=(),
            rungs=(("p.txt", "parked"),),
        )

    with monkeypatch.context() as m:
        m.setattr(_views, "view", _fake_view)
        rec = st.view(td, view_at, writable=True)
        assert [e.rung for e in rec.entries] == ["parked"]
    st.close()
