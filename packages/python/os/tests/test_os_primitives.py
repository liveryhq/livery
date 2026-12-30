"""FFI boundary, Path/buffer marshaling, OsError, and lifecycle tests."""

from __future__ import annotations

import os
import pickle
import subprocess
import sys
import time
from pathlib import Path

import pytest

import livery.os as los


class _CustomPath:
    """Minimal ``os.PathLike[str]`` implementation verifying PathLike marshaling."""

    def __init__(self, target: Path) -> None:
        self._target = target

    def __fspath__(self) -> str:
        return str(self._target)


def test_os_error_hierarchy_attributes_repr_and_pickle() -> None:
    e_domain = los.OsError("short read", code="short_read")
    assert isinstance(e_domain, OSError)
    assert e_domain.code == "short_read"
    assert e_domain.detail == "short read"
    assert e_domain.errno is None
    assert e_domain.filename is None
    assert e_domain.filename2 is None
    assert repr(e_domain) == "OsError('short read', code='short_read')"
    rt_domain = pickle.loads(pickle.dumps(e_domain))
    assert isinstance(rt_domain, los.OsError)
    assert rt_domain.code == "short_read"
    assert rt_domain.detail == "short read"

    e_paths = los.OsError(
        "exists",
        code="destination_exists",
        filename="/a",
        filename2="/b",
    )
    assert e_paths.filename == "/a"
    assert e_paths.filename2 == "/b"
    assert "filename='/a'" in repr(e_paths)
    assert "filename2='/b'" in repr(e_paths)
    rt_paths = pickle.loads(pickle.dumps(e_paths))
    assert rt_paths.filename == "/a"
    assert rt_paths.filename2 == "/b"

    e_errno_bare = los.OsError("denied", code="io", errno=13)
    assert e_errno_bare.errno == 13
    assert "errno=13" in repr(e_errno_bare)
    assert pickle.loads(pickle.dumps(e_errno_bare)).errno == 13

    e_errno_one = los.OsError("missing", code="io", errno=2, filename="/x")
    assert e_errno_one.errno == 2
    assert e_errno_one.filename == "/x"
    rt_one = pickle.loads(pickle.dumps(e_errno_one))
    assert rt_one.errno == 2
    assert rt_one.filename == "/x"

    e_errno_two = los.OsError(
        "rename failed",
        code="io_pair",
        errno=2,
        filename="/src",
        filename2="/dst",
    )
    assert e_errno_two.filename == "/src"
    assert e_errno_two.filename2 == "/dst"
    rt_two = pickle.loads(pickle.dumps(e_errno_two))
    assert rt_two.code == "io_pair"
    assert rt_two.filename2 == "/dst"


def test_shared_file_buffers_errors_and_lifecycle(tmp_path: Path) -> None:
    target = tmp_path / "pack.bin"
    los.atomic_write(_CustomPath(target), b"0123456789abcdef")

    with pytest.raises(los.OsError) as missing_exc:
        los.open_readonly_shared(tmp_path / "absent.bin")
    assert missing_exc.value.code == "io"
    assert missing_exc.value.errno is not None
    assert missing_exc.value.filename is not None

    with los.SharedFile(str(target)) as sf:
        assert isinstance(sf.path, Path)
        assert sf.path == target
        assert not sf.closed
        assert "open" in repr(sf)

        assert sf.read_at(4, 6) == b"456789"
        assert sf.read_exact_at(10, 6) == b"abcdef"

        dest = bytearray(6)
        assert sf.read_into_at(2, dest) == 6
        assert bytes(dest) == b"234567"

        mv_dest = bytearray(4)
        sf.read_exact_into_at(12, memoryview(mv_dest))
        assert bytes(mv_dest) == b"cdef"

        with pytest.raises(los.OsError) as short_exc:
            sf.read_exact_at(14, 6)
        assert short_exc.value.code == "short_read"

        with pytest.raises(los.OsError) as short_into_exc:
            sf.read_exact_into_at(14, bytearray(6))
        assert short_into_exc.value.code == "short_read"

        with pytest.raises(los.OsError) as over_exc:
            sf.read_exact_at((1 << 64) - 1, 4)
        assert over_exc.value.code == "offset_overflow"

        # Argument and buffer validation at the FFI boundary.
        with pytest.raises(ValueError, match="non-negative"):
            sf.read_at(-1, 4)
        with pytest.raises(ValueError, match="exceeds u64::MAX"):
            sf.read_at(1 << 70, 4)
        with pytest.raises(ValueError, match="non-negative"):
            sf.read_at(0, -1)
        with pytest.raises(TypeError):
            sf.read_into_at(0, 123)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="read-only"):
            sf.read_into_at(0, memoryview(b"1234"))
        with pytest.raises(BufferError, match="C-contiguous"):
            sf.read_into_at(0, memoryview(bytearray(8))[::2])

    assert sf.closed
    assert "closed" in repr(sf)
    sf.close()  # idempotent second close
    with pytest.raises(ValueError, match="closed SharedFile"):
        sf.read_at(0, 1)


def test_atomic_file_and_dir_context_managers_buffers_and_errors(
    tmp_path: Path,
) -> None:
    # Buffer input variants: bytes, bytearray, memoryview, and invalid type/durability.
    p1 = tmp_path / "b1.bin"
    los.atomic_write(p1, bytearray(b"ba"), durability="os")
    assert los.read_bytes_retry(p1) == b"ba"

    los.atomic_write(p1, memoryview(b"mv-full"), durability="full")
    assert los.read_bytes_retry(p1) == b"mv-full"

    assert not los.atomic_write_if_absent(p1, b"ignored")
    p2 = tmp_path / "if-absent.bin"
    assert los.atomic_write_if_absent(p2, b"created", durability="os")
    los.replace_atomic(p2, p1)
    assert los.read_bytes_retry(p1) == b"created"
    assert los.unlink_retry(p1) is True
    assert los.unlink_retry(p1) is False

    with pytest.raises(los.OsError) as rep_exc:
        los.replace_atomic(tmp_path / "no-src", tmp_path / "no-dst")
    assert rep_exc.value.code == "io_pair"
    assert rep_exc.value.filename is not None
    assert rep_exc.value.filename2 is not None

    with pytest.raises(ValueError, match="invalid durability"):
        los.atomic_write(p1, b"x", durability="bogus")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="bytes-like buffer"):
        los.atomic_write(p1, 12345)  # type: ignore[arg-type]
    with pytest.raises(los.OsError) as inv_path_exc:
        los.AtomicFile("")
    assert inv_path_exc.value.code == "invalid_path"

    # AtomicFile clean `with` auto-commit, explicit commit/abort, and exception abort.
    af_target = tmp_path / "staged.bin"
    with los.AtomicFile(af_target) as af:
        assert isinstance(af.staging_path, Path)
        assert isinstance(af.target_path, Path)
        assert af.target_path == af_target
        assert not af.closed
        assert "staging" in repr(af)
        assert af.write(b"hello ") == 6
        assert af.write(bytearray(b"world")) == 5
        af.flush()
    assert af.closed
    assert "closed" in repr(af)
    assert los.read_bytes_retry(af_target) == b"hello world"

    # Explicit commit_if_absent inside `with` leaves `__exit__` a clean no-op.
    with los.AtomicFile(af_target) as af_dup:
        af_dup.write(b"contender")
        assert af_dup.commit_if_absent() is False
    assert los.read_bytes_retry(af_target) == b"hello world"

    # Explicit commit().
    af_manual = los.AtomicFile(af_target)
    af_manual.write(b"manual")
    af_manual.commit()
    assert los.read_bytes_retry(af_target) == b"manual"

    # Exception inside `with` aborts and unlinks `.part` immediately.
    aborted_part: Path | None = None
    with pytest.raises(RuntimeError, match="boom"), los.AtomicFile(af_target) as af_err:
        aborted_part = af_err.staging_path
        assert aborted_part.is_file()
        af_err.write(b"discard")
        raise RuntimeError("boom")
    assert aborted_part is not None and not aborted_part.exists()
    af_err.abort()  # idempotent
    with pytest.raises(ValueError, match="closed AtomicFile"):
        af_err.write(b"x")
    with pytest.raises(ValueError, match="closed AtomicFile"):
        af_err.flush()
    with pytest.raises(ValueError, match="closed AtomicFile"):
        af_err.commit()

    # AtomicDir: replace=False/True, explicit methods, and sealed abort.
    view_dir = tmp_path / "view"
    with los.AtomicDir(view_dir, replace=False) as ad1:
        assert isinstance(ad1.staging_path, Path)
        assert isinstance(ad1.target_path, Path)
        assert not ad1.closed
        assert "staging" in repr(ad1)
        (ad1.staging_path / "v.txt").write_bytes(b"v1")
    assert ad1.closed
    assert "closed" in repr(ad1)
    assert (view_dir / "v.txt").read_bytes() == b"v1"

    with (
        pytest.raises(los.OsError) as exists_exc,
        los.AtomicDir(view_dir, replace=False) as ad_dup,
    ):
        (ad_dup.staging_path / "v.txt").write_bytes(b"dup")
    assert exists_exc.value.code == "destination_exists"

    with los.AtomicDir(view_dir, replace=True) as ad2:
        (ad2.staging_path / "v.txt").write_bytes(b"v2")
    assert (view_dir / "v.txt").read_bytes() == b"v2"

    # Explicit commit / commit_new / commit_replace / abort + sealed teardown.
    ad_commit_new = los.AtomicDir(tmp_path / "explicit-commit", replace=False)
    (ad_commit_new.staging_path / "f").write_bytes(b"c1")
    ad_commit_new.commit()
    assert (tmp_path / "explicit-commit" / "f").read_bytes() == b"c1"

    ad_commit_rep = los.AtomicDir(tmp_path / "explicit-commit", replace=True)
    (ad_commit_rep.staging_path / "f").write_bytes(b"c2")
    ad_commit_rep.commit()
    assert (tmp_path / "explicit-commit" / "f").read_bytes() == b"c2"

    with los.AtomicDir(tmp_path / "explicit-new") as ad_explicit_new:
        (ad_explicit_new.staging_path / "f").write_bytes(b"1")
        ad_explicit_new.commit_new()

    ad_explicit_rep = los.AtomicDir(tmp_path / "explicit-new")
    (ad_explicit_rep.staging_path / "f").write_bytes(b"2")
    ad_explicit_rep.commit_replace()

    sealed_part: Path | None = None
    with (
        pytest.raises(RuntimeError, match="abort-dir"),
        los.AtomicDir(view_dir) as ad_err,
    ):
        sealed_part = ad_err.staging_path
        (sealed_part / "ro.txt").write_bytes(b"ro")
        los.seal_readonly(sealed_part)
        raise RuntimeError("abort-dir")
    assert sealed_part is not None and not sealed_part.exists()
    ad_err.abort()
    with pytest.raises(ValueError, match="already closed"):
        ad_err.commit()
    with pytest.raises(ValueError, match="already closed"):
        ad_err.commit_new()
    with pytest.raises(ValueError, match="already closed"):
        ad_err.commit_replace()


def test_clone_seal_lock_host_and_qos_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # clone_file + clone_tree across CloneMode + seal_readonly + remove_sealed_all.
    src_dir = tmp_path / "src-pkg"
    src_dir.mkdir()
    src_file = src_dir / "tool.bin"
    src_file.write_bytes(b"immutable-payload")
    los.seal_readonly(src_dir)

    dst_ro = tmp_path / "cloned-ro.bin"
    assert los.clone_file(src_file, dst_ro, mode="readonly") in (
        "clone",
        "hardlink",
        "copy",
    )
    dst_rx = tmp_path / "cloned-rx.bin"
    assert los.clone_file(src_file, dst_rx, mode="readonly_executable") in (
        "clone",
        "hardlink",
        "copy",
    )
    if os.name != "nt":
        assert (dst_rx.stat().st_mode & 0o777) == 0o555
        assert (src_file.stat().st_mode & 0o777) == 0o444

    dst_rw = tmp_path / "cloned-rw.bin"
    assert los.clone_file(src_file, dst_rw) in ("clone", "copy")
    dst_rw.write_bytes(b"mutated-payload")
    assert src_file.read_bytes() == b"immutable-payload"

    with pytest.raises(ValueError, match="invalid clone mode"):
        los.clone_file(src_file, tmp_path / "bad.bin", mode="bogus")  # type: ignore[arg-type]

    dst_tree_ro = tmp_path / "tree-ro"
    assert los.clone_tree(src_dir, dst_tree_ro, mode="readonly") in (
        "clone",
        "hardlink",
        "copy",
    )
    dst_tree_rx = tmp_path / "tree-rx"
    assert los.clone_tree(src_dir, dst_tree_rx, mode="readonly_executable") in (
        "clone",
        "hardlink",
        "copy",
    )
    dst_tree_rw = tmp_path / "tree-rw"
    assert los.clone_tree(src_dir, dst_tree_rw, mode="writable") in ("clone", "copy")

    with pytest.raises(ValueError, match="invalid clone mode"):
        los.clone_tree(src_dir, tmp_path / "bad-tree", mode="bogus")  # type: ignore[arg-type]

    los.seal_readonly(dst_tree_ro)
    los.remove_sealed_all(dst_tree_ro)
    assert not dst_tree_ro.exists()
    los.remove_sealed_all(dst_tree_rx)
    assert not dst_tree_rx.exists()
    # Original hardlinked/cloned store blob remains sealed.
    assert not os.access(src_file, os.W_OK) or src_file.stat().st_mode != 0
    los.remove_sealed_all(src_dir)
    assert not src_dir.exists()

    # Process liveness + LockFile.
    me = os.getpid()
    assert los.process_alive(me) is True
    assert los.process_alive(0) is False
    assert isinstance(los.process_start_time(me), int)
    assert los.process_start_time(0) is None
    with pytest.raises(ValueError, match="pid must be"):
        los.process_alive(-1)
    with pytest.raises(ValueError, match="pid must be"):
        los.process_start_time(1 << 40)

    lock_path = tmp_path / "locks" / "pack.lock"
    with los.LockFile(lock_path) as lk:
        assert isinstance(lk.path, Path)
        assert lk.path == lock_path
        assert len(lk.token) == 32
        assert not lk.released
        assert "held" in repr(lk)

        with pytest.raises(los.OsError) as timeout_exc:
            los.LockFile.acquire(
                lock_path,
                token=b"contender",
                timeout=0.015,
                initial_backoff=0.001,
                max_backoff=0.005,
            )
        assert timeout_exc.value.code == "lock_timeout"
    assert lk.released
    assert "released" in repr(lk)
    assert lk.release() is False
    # Kernel lockfile inode remains on disk after release.
    assert lock_path.is_file()

    lk2 = los.LockFile.acquire(lock_path, token=memoryview(b"explicit-owner"))
    assert lk2.token == b"explicit-owner"
    assert lk2.release() is True

    with pytest.raises(los.OsError) as tok_exc:
        los.LockFile(lock_path, token=b"")
    assert tok_exc.value.code == "invalid_lock_token"
    with pytest.raises(los.OsError) as long_tok_exc:
        los.LockFile(lock_path, token=b"x" * 257)
    assert long_tok_exc.value.code == "invalid_lock_token"
    with pytest.raises(ValueError, match="finite non-negative"):
        los.LockFile(lock_path, timeout=-1.0)
    with pytest.raises(ValueError, match="finite non-negative"):
        los.LockFile(lock_path, timeout=float("nan"))
    with pytest.raises(ValueError, match="overflows Duration"):
        los.LockFile(lock_path, timeout=1e30)

    # Host classification, detection, equality/hash, and user_dir resolution.
    live_host = los.Host.detect()
    live_key = str(live_host)
    assert live_key in los.ALL_HOSTS
    assert not hasattr(live_host, "key")
    assert not hasattr(live_host, "as_str")
    assert live_host == los.Host(live_key)
    assert live_host == los.Host.parse(live_key)
    assert live_host != los.Host("linux-x64-musl") or live_key == "linux-x64-musl"
    assert (live_host == "not-a-host") is False
    assert (live_host != "not-a-host") is True
    with pytest.raises(TypeError):
        _ = live_host < live_host  # type: ignore[operator]
    assert hash(live_host) == hash(los.Host(live_key))
    assert str(live_host) == live_key
    assert repr(live_host) == f"Host({live_key!r})"
    assert live_host.platform in ("linux", "macos", "windows")
    assert live_host.arch in ("arm64", "x64")

    musl_h = los.Host.from_parts(platform="linux", arch="arm64", linux_libc="musl")
    assert str(musl_h) == "linux-arm64-musl"
    assert musl_h.linux_libc == "musl"
    assert musl_h.is_musl is True
    glibc_h = los.Host.from_parts("linux", "x64", linux_libc="glibc")
    assert glibc_h.linux_libc == "glibc"
    mac_h = los.Host.from_parts("macos", "arm64")
    assert mac_h.linux_libc is None
    assert mac_h.is_musl is False

    with pytest.raises(ValueError, match="invalid linux_libc"):
        los.Host.from_parts("linux", "x64", linux_libc="uclibc")  # type: ignore[arg-type]
    with pytest.raises(los.OsError) as bad_host_exc:
        los.Host.parse("plan9-mips")
    assert bad_host_exc.value.code == "unsupported_host"

    monkeypatch.setenv("LIVERY_OS_PY_TEST_HOST", "windows-arm64")
    assert str(los.Host.detect(env_prefix="LIVERY_OS_PY_TEST")) == "windows-arm64"
    monkeypatch.setenv("LIVERY_OS_PY_TEST_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("LIVERY_OS_PY_TEST_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("LIVERY_OS_PY_TEST_CONFIG_DIR", str(tmp_path / "cfg"))

    dir_cases: tuple[tuple[los.DirKind, los.DirLayout, Path], ...] = (
        ("data", "platform", tmp_path / "data"),
        ("data", "xdg", tmp_path / "data"),
        ("cache", "platform", tmp_path / "cache"),
        ("cache", "xdg", tmp_path / "cache"),
        ("config", "platform", tmp_path / "cfg"),
        ("config", "xdg", tmp_path / "cfg"),
    )
    for kind, layout, expected in dir_cases:
        resolved = los.user_dir(kind, layout, "LIVERY_OS_PY_TEST", "app")
        assert isinstance(resolved, Path)
        assert resolved == expected

    with pytest.raises(ValueError, match="invalid dir kind"):
        los.user_dir("bogus", "xdg", "LIVERY_OS_PY_TEST", "app")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="invalid dir layout"):
        los.user_dir("data", "bogus", "LIVERY_OS_PY_TEST", "app")  # type: ignore[arg-type]


def test_permissions_long_names_writable_clones_and_unreaped_child(
    tmp_path: Path,
) -> None:
    # 255-byte filename staging across atomic_write, atomic_write_if_absent, LockFile.
    long_name = "a" * 255
    long_file = tmp_path / long_name
    assert los.atomic_write_if_absent(long_file, b"v1") is True
    assert los.atomic_write_if_absent(long_file, b"v2") is False
    los.atomic_write(long_file, b"v3")
    assert los.read_bytes_retry(long_file) == b"v3"

    long_lock = tmp_path / ("l" * 255)
    with los.LockFile(long_lock):
        assert long_lock.is_file()

    # Permission preservation on atomic_write + writable clone of a sealed 0444 file.
    secret = tmp_path / "secret.env"
    secret.write_bytes(b"TOKEN=1")
    if os.name != "nt":
        secret.chmod(0o600)
        los.atomic_write(secret, b"TOKEN=2")
        assert (secret.stat().st_mode & 0o777) == 0o600

    sealed_src = tmp_path / "sealed-blob"
    sealed_src.write_bytes(b"immutable")
    los.seal_readonly(sealed_src)
    writable_dst = tmp_path / "writable-copy"
    los.clone_file(sealed_src, writable_dst, mode="writable")
    writable_dst.write_bytes(b"mutated")
    assert writable_dst.read_bytes() == b"mutated"
    assert sealed_src.read_bytes() == b"immutable"

    # clone_tree into itself fails cleanly with invalid_path without recursing.
    tree_src = tmp_path / "self-tree"
    tree_src.mkdir()
    (tree_src / "x.txt").write_bytes(b"ok")
    with pytest.raises(los.OsError) as self_exc:
        los.clone_tree(tree_src, tree_src / "sub" / "nested")
    assert self_exc.value.code == "invalid_path"
    assert not (tree_src / "sub").exists()

    # Exited-but-unreaped child process reports process_alive == False before wait().
    proc = subprocess.Popen([sys.executable, "-c", "raise SystemExit(0)"])
    try:
        deadline = time.monotonic() + 5.0
        while los.process_alive(proc.pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert los.process_alive(proc.pid) is False
        assert los.process_start_time(proc.pid) is None
    finally:
        proc.wait(timeout=5.0)


def test_utc_timestamp_golden_vectors_ordering_and_refusals() -> None:
    valid_vectors = [
        ("1970-01-01T00:00:00Z", 0, (1970, 1, 1, 0, 0, 0)),
        ("0000-01-01T00:00:00Z", los.UtcTimestamp.MIN_UNIX_SECS, (0, 1, 1, 0, 0, 0)),
        (
            "9999-12-31T23:59:59Z",
            los.UtcTimestamp.MAX_UNIX_SECS,
            (9999, 12, 31, 23, 59, 59),
        ),
        ("0000-02-29T12:34:56Z", -62_162_076_304, (0, 2, 29, 12, 34, 56)),
        ("2000-02-29T23:59:59Z", 951_868_799, (2000, 2, 29, 23, 59, 59)),
        ("1969-12-31T23:59:59Z", -1, (1969, 12, 31, 23, 59, 59)),
        ("2026-12-30T18:16:12Z", 1_798_654_572, (2026, 12, 30, 18, 16, 12)),
    ]
    parsed_items: list[los.UtcTimestamp] = []
    for text, expected_secs, parts in valid_vectors:
        ts = los.UtcTimestamp(text)
        assert ts == los.UtcTimestamp(text.encode("ascii"))
        assert ts == los.UtcTimestamp.parse(text)
        assert ts == los.UtcTimestamp.parse(text.encode("ascii"))
        assert ts == los.UtcTimestamp.parse(memoryview(text.encode("ascii")))
        assert ts == los.UtcTimestamp.from_bytes(text.encode("ascii"))
        assert ts == los.UtcTimestamp.from_bytes(bytearray(text.encode("ascii")))
        assert ts == los.UtcTimestamp.from_unix_secs(expected_secs)
        assert (ts.year, ts.month, ts.day, ts.hour, ts.minute, ts.second) == parts
        assert ts.unix_secs == expected_secs
        assert int(ts) == expected_secs
        assert str(ts) == text
        assert repr(ts) == f"UtcTimestamp({text!r})"
        assert bytes(ts) == text.encode("ascii")
        assert not hasattr(ts, "as_str")
        assert not hasattr(ts, "as_bytes")
        assert not hasattr(ts, "to_unix_secs")
        assert hash(ts) == hash(los.UtcTimestamp(text))
        assert pickle.loads(pickle.dumps(ts)) == ts
        parsed_items.append(ts)

    # Order isomorphism with Unix epoch seconds and richcmp edge cases.
    by_ts = sorted(parsed_items)
    by_secs = sorted(parsed_items, key=lambda item: item.unix_secs)
    assert by_ts == by_secs
    assert by_ts[0] < by_ts[-1]
    assert by_ts[0] <= by_ts[-1]
    assert by_ts[-1] > by_ts[0]
    assert by_ts[-1] >= by_ts[0]
    assert by_ts[0] != by_ts[-1]
    assert (by_ts[0] == "0000-01-01T00:00:00Z") is False
    with pytest.raises(TypeError):
        _ = by_ts[0] < "9999-12-31T23:59:59Z"  # type: ignore[operator]
    with pytest.raises(TypeError, match="str or bytes-like"):
        los.UtcTimestamp.parse(12345)  # type: ignore[arg-type]

    # Live clock helper and add_secs arithmetic.
    now_ts = los.UtcTimestamp.now()
    assert len(str(now_ts)) == los.UtcTimestamp.LEN
    epoch = los.UtcTimestamp("1970-01-01T00:00:00Z")
    assert str(epoch.add_secs(60)) == "1970-01-01T00:01:00Z"
    assert str(epoch.add_secs(-1)) == "1969-12-31T23:59:59Z"

    # Golden refusal vectors (all raising OsError with code == 'invalid_timestamp').
    refusals = [
        "",
        "2026-12-29T00:00:00.123Z",
        "2026-12-29T00:00:00+00:00",
        "2026-12-29T00:00:00-00:00",
        "2026-12-29T00:00:00z",
        "2026-12-29t00:00:00Z",
        "2026-12-29T00:00:00Z\n",
        "\u0662\u0660\u0662\u0666-12-29T00:00:00Z",
        "1900-02-29T00:00:00Z",
        "2026-02-29T00:00:00Z",
        "2026-04-31T00:00:00Z",
        "2026-06-31T00:00:00Z",
        "2026-09-31T00:00:00Z",
        "2026-11-31T00:00:00Z",
        "2026-00-15T00:00:00Z",
        "2026-13-15T00:00:00Z",
        "2026-01-00T00:00:00Z",
        "2026-01-32T00:00:00Z",
        "2026-12-29T24:00:00Z",
        "2026-12-29T23:60:00Z",
        "2026-12-29T23:59:60Z",
        "2026/12-29T00:00:00Z",
        "2026-12-29T00-00:00Z",
    ]
    for bad in refusals:
        with pytest.raises(los.OsError) as exc_info:
            los.UtcTimestamp(bad)
        assert exc_info.value.code == "invalid_timestamp"

    with pytest.raises(los.OsError) as bad_bytes_exc:
        los.UtcTimestamp.parse(b"\xff\xff\xff\xff-12-29T00:00:00Z")
    assert bad_bytes_exc.value.code == "invalid_timestamp"
    with pytest.raises(los.OsError) as bad_from_bytes_exc:
        los.UtcTimestamp.from_bytes(b"\xff\xff\xff\xff-12-29T00:00:00Z")
    assert bad_from_bytes_exc.value.code == "invalid_timestamp"
    with pytest.raises(TypeError, match="bytes-like"):
        los.UtcTimestamp.from_bytes(12345)  # type: ignore[arg-type]

    for bad_secs in (
        los.UtcTimestamp.MIN_UNIX_SECS - 1,
        los.UtcTimestamp.MAX_UNIX_SECS + 1,
    ):
        with pytest.raises(los.OsError) as range_exc:
            los.UtcTimestamp.from_unix_secs(bad_secs)
        assert range_exc.value.code == "invalid_timestamp"

    max_ts = los.UtcTimestamp("9999-12-31T23:59:59Z")
    min_ts = los.UtcTimestamp("0000-01-01T00:00:00Z")
    for base, delta in ((max_ts, 1), (max_ts, (1 << 63) - 1), (min_ts, -1)):
        with pytest.raises(los.OsError) as add_exc:
            base.add_secs(delta)
        assert add_exc.value.code == "invalid_timestamp"
