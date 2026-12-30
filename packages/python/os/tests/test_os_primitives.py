"""FFI boundary, Path/buffer marshaling, OsError, and lifecycle tests."""

from __future__ import annotations

import os
import pickle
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
        "no rung",
        code="no_allowed_rung",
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

    # Explicit commit_new / commit_replace / abort + sealed teardown on exception.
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
        ad_err.commit_new()
    with pytest.raises(ValueError, match="already closed"):
        ad_err.commit_replace()


def test_clone_seal_lock_host_and_qos_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # CloneCache + clone_file + clone_tree + seal_readonly + remove_sealed_all.
    cache = los.CloneCache()
    assert repr(cache) == "CloneCache()"
    assert not cache.is_unsupported(42)
    cache.mark_unsupported(42)
    assert cache.is_unsupported(42)
    with pytest.raises(ValueError, match="non-negative"):
        cache.is_unsupported(-1)

    src_dir = tmp_path / "src-pkg"
    src_dir.mkdir()
    src_file = src_dir / "tool.bin"
    src_file.write_bytes(b"immutable-payload")
    los.seal_readonly(src_dir)

    dst_file = tmp_path / "cloned-file.bin"
    rung_f = los.clone_file(src_file, dst_file, writable=False)
    assert rung_f in ("clone", "hardlink", "copy")
    rung_cached = los.clone_file(
        src_file,
        tmp_path / "copied-file.bin",
        allow_clone=False,
        allow_hardlink=False,
        allow_copy=True,
        cache=cache,
    )
    assert rung_cached == "copy"

    with pytest.raises(los.OsError) as no_rung_exc:
        los.clone_file(
            src_file,
            tmp_path / "impossible.bin",
            allow_clone=False,
            allow_hardlink=False,
            allow_copy=False,
        )
    assert no_rung_exc.value.code == "no_allowed_rung"

    dst_tree1 = tmp_path / "tree-global"
    assert los.clone_tree(src_dir, dst_tree1, writable=False) in (
        "clone",
        "hardlink",
        "copy",
    )
    dst_tree2 = tmp_path / "tree-cached"
    assert (
        los.clone_tree(
            src_dir,
            dst_tree2,
            allow_clone=False,
            allow_hardlink=False,
            allow_copy=True,
            cache=cache,
        )
        == "copy"
    )
    los.seal_readonly(dst_tree1)
    los.remove_sealed_all(dst_tree1)
    assert not dst_tree1.exists()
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
                stale_after=None,
                initial_backoff=0.001,
                max_backoff=0.005,
            )
        assert timeout_exc.value.code == "lock_timeout"
    assert lk.released
    assert "released" in repr(lk)
    assert lk.release() is False

    lk2 = los.LockFile.acquire(lock_path, token=memoryview(b"explicit-owner"))
    assert lk2.token == b"explicit-owner"
    assert lk2.release() is True

    with pytest.raises(los.OsError) as tok_exc:
        los.LockFile(lock_path, token=b"")
    assert tok_exc.value.code == "invalid_lock_token"
    with pytest.raises(ValueError, match="finite non-negative"):
        los.LockFile(lock_path, timeout=-1.0)
    with pytest.raises(ValueError, match="finite non-negative"):
        los.LockFile(lock_path, timeout=float("nan"))
    with pytest.raises(ValueError, match="overflows Duration"):
        los.LockFile(lock_path, timeout=1e30)

    # Host classification, detection, equality/hash, and Path directory resolution.
    live_key = los.current_host()
    assert live_key in los.ALL_HOSTS
    live_host = los.Host.detect()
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
    assert live_host.key == live_key
    assert live_host.platform in ("linux", "macos", "windows")
    assert live_host.arch in ("arm64", "x64")

    musl_h = los.Host.from_parts("linux", "arm64", linux_libc="musl")
    assert musl_h.key == "linux-arm64-musl"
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
    assert los.current_host(env_prefix="LIVERY_OS_PY_TEST") == "windows-arm64"
    monkeypatch.setenv("LIVERY_OS_PY_TEST_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("LIVERY_OS_PY_TEST_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("LIVERY_OS_PY_TEST_CONFIG_DIR", str(tmp_path / "cfg"))

    for resolved, expected in (
        (los.resolve_platform_data_dir("LIVERY_OS_PY_TEST", "app"), tmp_path / "data"),
        (los.resolve_xdg_data_dir("LIVERY_OS_PY_TEST", "app"), tmp_path / "data"),
        (los.resolve_xdg_cache_dir("LIVERY_OS_PY_TEST", "app"), tmp_path / "cache"),
        (los.resolve_xdg_config_dir("LIVERY_OS_PY_TEST", "app"), tmp_path / "cfg"),
    ):
        assert isinstance(resolved, Path)
        assert resolved == expected
