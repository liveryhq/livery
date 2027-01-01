"""Tests for tier backends: local, pooled HTTP, redirects, and fake faults."""

from __future__ import annotations

import errno
import hashlib
import http.client
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from livery.strongroom._backends._fake import FakeTierBackend
from livery.strongroom._backends._http import HttpTierBackend, coalesce_ranges
from livery.strongroom._backends._local import (
    LocalTierBackend,
    durable_sync_fd,
    read_bytes_retry,
    replace_atomic,
    unlink_atomic,
)
from livery.strongroom._errors import IntegrityError, MissingObject, Unreachable
from livery.strongroom._formats._manifest import MANIFEST_NAME, Manifest
from livery.strongroom._formats._pack import PackInputEntry, build_pack_and_idx
from livery.strongroom._formats._records import TierListing
from livery.strongroom._tier import Grant, PolicyDenied, validate_tier_key


def _start_server(
    handler_cls: type[BaseHTTPRequestHandler],
) -> tuple[ThreadingHTTPServer, int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    return (server, port)


# 1. Refusals first.


def test_validate_tier_key_refusals() -> None:
    for bad in ("", "/abs", "dir/", "a\\b", "a\x00b", "a//b", "a/./b", "a/../b"):
        with pytest.raises(ValueError):
            validate_tier_key(bad)
    assert validate_tier_key("objects/pack/a.pack") == "objects/pack/a.pack"


def test_local_backend_refusals_and_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.strongroom._backends import _local

    backend = LocalTierBackend(tmp_path / "tier", durability="full")
    assert backend.list() == []
    with pytest.raises(MissingObject):
        backend.get("missing")
    with pytest.raises(MissingObject):
        backend.head("missing")
    with pytest.raises(MissingObject):
        backend.get_range("missing", 0, 4)
    with pytest.raises(ValueError):
        backend.get_range("x", -1, 4)

    assert backend.put("a/b.bin", b"0123456789", if_none_match=True) is True
    assert backend.put("a/b.bin", b"overwrite!", if_none_match=True) is False
    assert backend.get("a/b.bin") == b"0123456789"
    assert backend.get_range("a/b.bin", 0, 0) == b""
    assert backend.get_ranges("a/b.bin", [(0, 3), (5, 4)]) == [b"012", b"5678"]
    # Exercise Windows lseek+read fallback when os.pread is absent.
    monkeypatch.setattr(_local, "_pread_fn", None)
    assert backend.get_range("a/b.bin", 2, 3) == b"234"
    with pytest.raises(IntegrityError):
        backend.get_range("a/b.bin", 8, 5)
    assert backend.head("a/b.bin").size == 10
    assert backend.list("a/")[0].key == "a/b.bin"
    assert backend.path("a/b.bin") == tmp_path / "tier" / "a" / "b.bin"
    backend.delete("a/b.bin")
    assert backend.path("a/b.bin") is None

    # durable_sync_fd falls back to os.fsync when fullfsync raises OSError.
    fsync_calls: list[int] = []

    def boom(_fd: int) -> None:
        raise OSError(errno.ENOTSUP, "unsupported")

    monkeypatch.setattr(_local, "_fullfsync_fn", boom)
    monkeypatch.setattr(os, "fsync", lambda fd: fsync_calls.append(fd))
    durable_sync_fd(3, "full")
    durable_sync_fd(3, "os")
    assert fsync_calls == [3]


def test_http_backend_policy_redirect_strip_and_caller_error_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_headers: dict[str, dict[str, str]] = {}
    d_obj = b"0123456789abcdef"
    manifest = Manifest("sha256", 1, bytes(range(16))).encode()
    listing = TierListing(bytes(range(16)), ("p.pack",), ()).encode()
    _, idx_b, _ = build_pack_and_idx(
        [PackInputEntry(hashlib.sha256(d_obj).digest(), d_obj, len(d_obj))]
    )

    class _TargetHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_GET(self) -> None:
            seen_headers["target"] = {k.lower(): v for k, v in self.headers.items()}
            self.send_response(200)
            self.send_header("Content-Length", str(len(d_obj)))
            self.end_headers()
            self.wfile.write(d_obj)

    target_srv, target_port = _start_server(_TargetHandler)

    class _MainHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def _send(
            self, code: int, body: bytes, extra: dict[str, str] | None = None
        ) -> None:
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            if extra:
                for k, v in extra.items():
                    self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_HEAD(self) -> None:
            if self.path == "/obj":
                self._send(200, d_obj)
            elif self.path == "/no-len":
                self.send_response(200)
                self.end_headers()
            else:
                self._send(404, b"")

        def do_GET(self) -> None:
            seen_headers[self.path] = {k.lower(): v for k, v in self.headers.items()}
            if self.path == "/403":
                self._send(403, b"denied")
            elif self.path == "/451":
                self._send(451, b"legal")
            elif self.path == "/401":
                self._send(401, b"auth")
            elif self.path == "/500":
                self._send(500, b"boom")
            elif self.path == "/missing":
                self._send(404, b"nope")
            elif self.path == "/redirect-cross":
                self._send(
                    302,
                    b"",
                    {"Location": f"http://127.0.0.1:{target_port}/landed"},
                )
            elif self.path == "/redirect-no-loc":
                self._send(302, b"")
            elif self.path == "/redirect-bad":
                self._send(302, b"", {"Location": "ftp://example.com/x"})
            elif self.path == "/redirect-loop":
                self._send(302, b"", {"Location": "/redirect-loop"})
            elif self.path == "/obj":
                rng = self.headers.get("Range")
                if rng:
                    spec = rng.removeprefix("bytes=")
                    s_str, e_str = spec.split("-")
                    s, e = int(s_str), int(e_str)
                    self._send(206, d_obj[s : e + 1])
                else:
                    self._send(200, d_obj)
            elif self.path == "/short-range":
                self._send(206, b"xy")
            elif self.path == f"/{MANIFEST_NAME}":
                self._send(200, manifest)
            elif self.path == "/listing.cbor":
                self._send(200, listing)
            elif self.path == "/p.idx":
                self._send(200, idx_b)
            else:
                self._send(404, b"")

    main_srv, main_port = _start_server(_MainHandler)
    try:
        grant = Grant((("Authorization", "Bearer secret"), ("X-Grant", "tok")))
        client = HttpTierBackend(
            f"http://127.0.0.1:{main_port}",
            default_grant=grant,
            max_redirects=2,
            coalesce_gap=2,
        )
        with pytest.raises(ValueError):
            HttpTierBackend("ftp://example.com")

        # Policy denials abort cleanly and never map to MissingObject.
        for path in ("/401", "/403", "/451"):
            with pytest.raises(PolicyDenied):
                client.get(path.lstrip("/"))
        with pytest.raises(MissingObject):
            client.get("missing")
        with pytest.raises(Unreachable):
            client.get("500")
        with pytest.raises(Unreachable):
            client.get("redirect-no-loc")
        with pytest.raises(Unreachable):
            client.get("redirect-bad")
        with pytest.raises(Unreachable):
            client.get("redirect-loop")
        with pytest.raises(Unreachable):
            client.head("no-len")

        # Cross-origin redirect strips Authorization and custom Grant headers.
        assert client.get("redirect-cross") == d_obj
        assert "authorization" not in seen_headers["target"]
        assert "x-grant" not in seen_headers["target"]

        # Caller OSError (ENOSPC) inside stream consumer propagates untouched.
        def disk_full(_data: bytes) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        with pytest.raises(OSError) as exc_info:
            client.stream_get("obj", disk_full)
        assert exc_info.value.errno == errno.ENOSPC

        # Range coalescing, short range refusal, head, manifest/listing/idx caching.
        assert client.get_range("obj", 0, 0) == b""
        assert client.get_ranges("obj", []) == []
        assert client.get_ranges("obj", [(0, 3), (4, 3), (12, 4), (0, 0)]) == [
            b"012",
            b"456",
            b"cdef",
            b"",
        ]
        with pytest.raises(ValueError):
            client.get_range("obj", -1, 2)
        with pytest.raises(IntegrityError):
            client.get_range("short-range", 0, 5)
        assert client.head("obj").size == len(d_obj)
        assert client.read_manifest() == client.read_manifest()
        assert client.read_listing() == client.read_listing()
        assert client.read_pack_index("p.idx") == client.read_pack_index("p.idx")
        with pytest.raises(PolicyDenied):
            client.list()
        with pytest.raises(PolicyDenied):
            client.put("x", b"1")
        with pytest.raises(PolicyDenied):
            client.delete("x")
        assert client.path("obj") is None

        # Simulate RemoteDisconnected reconnect retry on keep-alive connection.
        origin = ("http", "127.0.0.1", main_port)
        conn = client._get_conn(origin)
        real_req = conn.request
        calls = 0

        def flaky_req(*args: Any, **kwargs: Any) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise http.client.RemoteDisconnected("closed")
            real_req(*args, **kwargs)

        monkeypatch.setattr(conn, "request", flaky_req)
        assert client.get("obj") == d_obj
        client.close()
        client.close()

        # Verify persistent RemoteDisconnected raises Unreachable after retry.
        def always_reset(*args: Any, **kwargs: Any) -> None:
            del args, kwargs
            raise http.client.RemoteDisconnected("always")

        def fake_get_conn(orig: tuple[str, str, int]) -> Any:
            class _BrokenConn:
                def request(self, *args: Any, **kwargs: Any) -> None:
                    always_reset(*args, **kwargs)

                def close(self) -> None:
                    return None

            return _BrokenConn()

        monkeypatch.setattr(client, "_get_conn", fake_get_conn)
        with pytest.raises(Unreachable) as unr_exc:
            client.get("obj")
        assert unr_exc.value.code == "source_unavailable"
        assert str(unr_exc.value)
    finally:
        main_srv.shutdown()
        target_srv.shutdown()


def test_coalesce_ranges_and_fake_backend() -> None:
    assert coalesce_ranges([]) == []
    assert coalesce_ranges([(0, 0)]) == []
    assert coalesce_ranges([(10, 5), (0, 4), (17, 3)], max_gap=2) == [
        (0, 4),
        (10, 10),
    ]

    fake = FakeTierBackend()
    assert fake.put("a", b"abcdef", if_none_match=True) is True
    assert fake.put("a", b"other", if_none_match=True) is False
    assert fake.get("a") == b"abcdef"
    assert fake.get_ranges("a", [(0, 2), (4, 2)]) == [b"ab", b"ef"]
    assert fake.head("a").size == 6
    assert fake.list("a")[0].key == "a"
    fake.torn_ranges.add("a")
    with pytest.raises(IntegrityError):
        fake.get_range("a", 0, 3)
    fake.inject_policy_denied("secret", 451)
    with pytest.raises(PolicyDenied):
        fake.get("secret")
    with pytest.raises(MissingObject):
        fake.get("missing")
    with pytest.raises(MissingObject):
        fake.get_range("missing", 0, 1)
    with pytest.raises(MissingObject):
        fake.head("missing")
    with pytest.raises(ValueError):
        fake.get_range("a", -1, 1)
    fake.delete("a")
    assert fake.path("a") is None


def test_http_backend_get_range_slices_200_full_body() -> None:
    payload = b"0123456789abcdef"

    class _FullBodyHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv, port = _start_server(_FullBodyHandler)
    try:
        client = HttpTierBackend(f"http://127.0.0.1:{port}")
        assert client.get_range("pack", 4, 6) == b"456789"
        with pytest.raises(IntegrityError) as exc_info:
            client.get_range("pack", 12, 8)
        assert exc_info.value.code == "digest_mismatch"
        assert str(exc_info.value)
    finally:
        srv.shutdown()


def test_windows_permission_error_retries_and_exhaustion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.strongroom._backends import _local

    sleeps: list[float] = []
    monkeypatch.setattr(_local, "_sleep_fn", sleeps.append)

    src = tmp_path / "src.bin"
    dst = tmp_path / "dst.bin"
    src.write_bytes(b"hello")

    real_replace = os.replace
    replace_attempts = 0

    def flaky_replace(a: os.PathLike[str], b: os.PathLike[str]) -> None:
        nonlocal replace_attempts
        replace_attempts += 1
        if replace_attempts < 3:
            raise PermissionError("sharing violation")
        real_replace(a, b)

    monkeypatch.setattr(os, "replace", flaky_replace)
    replace_atomic(src, dst)
    assert dst.read_bytes() == b"hello"
    assert replace_attempts == 3
    assert len(sleeps) == 2

    real_read_bytes = Path.read_bytes
    read_attempts = 0

    def flaky_read(self: Path) -> bytes:
        nonlocal read_attempts
        read_attempts += 1
        if read_attempts < 3:
            raise PermissionError("locked")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", flaky_read)
    assert read_bytes_retry(dst) == b"hello"
    assert read_attempts == 3

    real_unlink = Path.unlink
    unlink_attempts = 0

    def flaky_unlink(self: Path, missing_ok: bool = False) -> None:
        nonlocal unlink_attempts
        unlink_attempts += 1
        if unlink_attempts < 3:
            raise PermissionError("delete pending")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    unlink_atomic(dst)
    assert not dst.exists()
    assert unlink_attempts == 3

    # Permanent exhaustion re-raises and cleans up replace source temp file.
    def always_denied(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise PermissionError("permanent")

    src2 = tmp_path / "src2.bin"
    src2.write_bytes(b"tmp")
    monkeypatch.setattr(os, "replace", always_denied)
    monkeypatch.setattr(Path, "unlink", real_unlink)
    with pytest.raises(PermissionError) as exc_info:
        replace_atomic(src2, dst)
    assert str(exc_info.value)
    assert not src2.exists()

    monkeypatch.setattr(Path, "read_bytes", always_denied)
    with pytest.raises(PermissionError) as exc_info:
        read_bytes_retry(tmp_path / "any.bin")
    assert str(exc_info.value)

    monkeypatch.setattr(Path, "unlink", always_denied)
    with pytest.raises(PermissionError) as exc_info:
        unlink_atomic(tmp_path / "any.bin")
    assert str(exc_info.value)

    # Missing file propagates immediately without retrying.
    sleeps.clear()
    monkeypatch.setattr(Path, "read_bytes", real_read_bytes)
    with pytest.raises(FileNotFoundError):
        read_bytes_retry(tmp_path / "absent.bin")
    assert sleeps == []
