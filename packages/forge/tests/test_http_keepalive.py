"""Tests for the stdlib HTTP keep-alive connection pool and request timing hooks."""

from __future__ import annotations

import concurrent.futures
import http.client
import http.server
import io
import json
import ssl
import threading
import urllib.error
import urllib.request
from http.client import HTTPMessage
from typing import Any, cast

import pytest

import livery.footman as footman
import livery.forge._dev as dev_mod
from livery.forge import (
    ForgeError,
    GiteaForge,
    GithubForge,
    GitlabForge,
    KeepAliveOpener,
    default_opener,
    get_request_observer,
    observe_requests,
    set_request_observer,
)
from livery.forge._http import JsonClient, _PooledResponse, _RefuseRedirect
from livery.forge.testing import Cassette, Exchange, FakeForge, ReplayOpener


def _clear_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(var, raising=False)


def test_keepalive_pool_reuses_single_socket_across_sequential_requests_and_404s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """30 sequential JSON requests and 404 probes reuse 1 TCP socket and close."""
    _clear_proxy_env(monkeypatch)
    accepted_peers: set[tuple[str, int]] = set()
    seen_headers: list[tuple[str, str]] = []
    peer_lock = threading.Lock()

    class _Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            with peer_lock:
                accepted_peers.add(self.client_address)
                seen_headers.append(
                    (
                        self.headers.get("Connection", ""),
                        self.headers.get("User-Agent", ""),
                    )
                )
            if self.path.startswith("/missing"):
                payload = b'{"message":"not found"}'
                self.send_response(404)
            elif self.path.startswith("/close"):
                payload = b'{"closing":true}'
                self.send_response(200)
                self.send_header("Connection", "close")
            else:
                payload = b'{"ok":true}'
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()

    events: list[tuple[str, str, int, float]] = []
    try:
        with (
            default_opener(
                observer=lambda m, u, s, d: events.append((m, u, s, d))
            ) as opener,
            JsonClient(
                f"http://127.0.0.1:{port}",
                headers={"Accept": "application/json"},
                opener=opener,
            ) as client,
        ):
            for idx in range(30):
                ans = client.request(f"/items?page={idx}")
                assert ans == {"ok": True}
            # 404 with none_on=(404,) still drains response body and keeps socket warm.
            assert client.request("/missing", none_on=(404,)) is None
            assert client.request("/after-404") == {"ok": True}
            assert len(accepted_peers) == 1
            assert all(conn == "keep-alive" for conn, _ua in seen_headers)
            assert all(ua == "livery-forge" for _conn, ua in seen_headers)

            # Server Connection: close evicts socket; next request opens a 2nd.
            assert client.request("/close") == {"closing": True}
            assert client.request("/after-close") == {"ok": True}
            assert len(accepted_peers) == 2

        # Exiting context manager deterministically emptied idle pool.
        assert opener._idle == {}
    finally:
        server.shutdown()
        server.server_close()

    assert len(events) == 34
    assert events[0][0] == "GET"
    assert events[0][2] == 200
    assert events[30][2] == 404
    assert all(dur >= 0.0 for *_rest, dur in events)


def test_keepalive_stale_socket_retries_once_for_idempotent_and_not_for_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stale pooled sockets retry once on GET/PUT/DELETE/retryable, never on POST."""
    _clear_proxy_env(monkeypatch)
    created: list[_FakeHTTPConn] = []

    class _FakeResp:
        def __init__(
            self,
            body: bytes = b'{"ok":1}',
            *,
            status: int = 200,
            will_close: bool = False,
            read_exc: BaseException | None = None,
        ) -> None:
            self._body = body
            self.status = status
            self.reason = "OK"
            self.will_close = will_close
            self._read_exc = read_exc
            self.headers = HTTPMessage()
            self.headers["Content-Type"] = "application/json"

        def read(self) -> bytes:
            if self._read_exc is not None:
                raise self._read_exc
            return self._body

    class _FakeSock:
        def __init__(self) -> None:
            self.timeout: float | None = None

        def settimeout(self, val: float | None) -> None:
            self.timeout = val

    class _FakeHTTPConn(http.client.HTTPConnection):
        def __init__(
            self,
            host: str,
            port: int,
            *,
            timeout: float = 30.0,
            context: ssl.SSLContext | None = None,
        ) -> None:
            super().__init__(host, port, timeout=timeout)
            self.host = host
            self.port = port
            self.timeout = timeout
            self.context = context
            self.sock: Any = _FakeSock()
            self.closed = False
            self.fail_next: BaseException | None = None
            self.next_resp: _FakeResp = _FakeResp()
            self.requests: list[tuple[str, str, dict[str, str]]] = []
            created.append(self)

        def request(  # type: ignore[override]
            self,
            method: str,
            url: str,
            body: bytes | None = None,
            headers: dict[str, str] | None = None,
        ) -> None:
            del body
            self.requests.append((method, url, dict(headers or {})))
            if self.fail_next is not None:
                exc = self.fail_next
                self.fail_next = None
                raise exc

        def getresponse(self) -> Any:
            return self.next_resp

        def close(self) -> None:
            self.closed = True
            self.sock = None

    monkeypatch.setattr(http.client, "HTTPConnection", _FakeHTTPConn)
    monkeypatch.setattr(http.client, "HTTPSConnection", _FakeHTTPConn)

    custom_ctx = ssl.create_default_context()
    opener = KeepAliveOpener(ssl_context=custom_ctx, max_idle_per_origin=2)

    # 1. Warm HTTPS socket on default port 443 with empty path.
    req1 = urllib.request.Request(
        "https://api.example",
        headers={"User-Agent": "custom-ua", "Connection": "keep-alive"},
    )
    with opener.open(req1, timeout=12.0) as resp1:
        assert resp1.read(3) == b'{"o'
        assert resp1.read() == b'k":1}'
    assert len(created) == 1
    assert created[0].context is custom_ctx
    assert created[0].requests[0][1] == "/"
    sent_headers = {k.lower(): v for k, v in created[0].requests[0][2].items()}
    assert sent_headers["user-agent"] == "custom-ua"
    assert sent_headers["connection"] == "keep-alive"

    # 2. Simulate server closing idle socket -> GET retries once on fresh connection.
    created[0].fail_next = http.client.RemoteDisconnected("closed idle")
    req2 = urllib.request.Request("https://api.example/v1/user", method="GET")
    resp2 = opener.open(req2, timeout=25.0)
    assert resp2.read() == b'{"ok":1}'
    assert created[0].closed
    assert len(created) == 2
    assert created[1].timeout == 25.0

    # 3. Retryable flag on POST also retries once when pooled socket resets.
    created[1].fail_next = ConnectionResetError("reset idle")
    req_retry_post = urllib.request.Request(
        "https://api.example/v1/idempotent", data=b"{}", method="POST"
    )
    req_retry_post.retryable = True  # type: ignore[attr-defined]
    assert opener.open(req_retry_post).read() == b'{"ok":1}'
    assert len(created) == 3

    # 4. Non-idempotent POST on stale pooled socket does NOT retry.
    created[2].fail_next = BrokenPipeError("broken pipe")
    req_post = urllib.request.Request(
        "https://api.example/v1/items", data=b"{}", method="POST"
    )
    with pytest.raises(BrokenPipeError):
        opener.open(req_post)
    assert created[2].closed

    # 5. Fresh connection raising RemoteDisconnected on GET does NOT loop/retry.
    orig_make = opener._make_connection

    def _make_failing_fresh(
        scheme: str, host: str, port: int, timeout: float
    ) -> http.client.HTTPConnection:
        conn = cast(_FakeHTTPConn, orig_make(scheme, host, port, timeout))
        conn.fail_next = http.client.RemoteDisconnected("immediate drop")
        return conn

    monkeypatch.setattr(opener, "_make_connection", _make_failing_fresh)
    with pytest.raises(http.client.RemoteDisconnected):
        opener.open(urllib.request.Request("http://api.example/v1/ping"))
    monkeypatch.setattr(opener, "_make_connection", orig_make)

    # 6. Generic OSError during request and during response.read() evicts connection.
    def _make_timeout_conn(
        scheme: str, host: str, port: int, timeout: float
    ) -> http.client.HTTPConnection:
        conn = cast(_FakeHTTPConn, orig_make(scheme, host, port, timeout))
        conn.fail_next = TimeoutError("timed out")
        return conn

    monkeypatch.setattr(opener, "_make_connection", _make_timeout_conn)
    with pytest.raises(TimeoutError):
        opener.open(urllib.request.Request("http://api.example/v1/slow"))

    def _make_read_drop_conn(
        scheme: str, host: str, port: int, timeout: float
    ) -> http.client.HTTPConnection:
        conn = cast(_FakeHTTPConn, orig_make(scheme, host, port, timeout))
        conn.next_resp = _FakeResp(read_exc=http.client.IncompleteRead(b"x", 10))
        return conn

    monkeypatch.setattr(opener, "_make_connection", _make_read_drop_conn)
    with pytest.raises(http.client.IncompleteRead):
        opener.open(urllib.request.Request("http://api.example/v1/drop"))
    monkeypatch.setattr(opener, "_make_connection", orig_make)

    # 7. Pool cap eviction, dead idle socket skipping, and generation bump on close().
    c_a = _FakeHTTPConn("api.example", 80)
    c_b = _FakeHTTPConn("api.example", 80)
    c_c = _FakeHTTPConn("api.example", 80)
    key = ("http", "api.example", 80)
    gen = opener._generation
    opener._checkin(key, c_a, gen)
    opener._checkin(key, c_b, gen)
    # 3rd checkin exceeds max_idle_per_origin=2 -> evicts oldest c_a.
    opener._checkin(key, c_c, gen)
    assert c_a.closed
    # Mark top candidate c_c's sock as None so _checkout skips & closes it and pops c_b.
    c_c.sock = None
    popped, reused, popped_gen = opener._checkout(key, "api.example", 15.0)
    assert popped is c_b and reused is True
    assert c_c.closed
    # Close opener while c_b is checked out; returning c_b with stale gen closes it!
    opener.close()
    opener._checkin(key, c_b, popped_gen)
    assert c_b.closed
    assert opener._idle == {}


def test_keepalive_multithreaded_concurrency_and_unsupported_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent threads safely share a KeepAliveOpener bounded by max_idle."""
    _clear_proxy_env(monkeypatch)

    class _Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            payload = json.dumps({"path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    opener = KeepAliveOpener(max_idle_per_origin=2)
    try:
        with pytest.raises(urllib.error.URLError, match="unsupported URL"):
            opener.open(urllib.request.Request("ftp://example.com/file"))

        def _worker(idx: int) -> str:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/t/{idx}")
            with opener.open(req, timeout=5.0) as resp:
                return str(json.loads(resp.read())["path"])

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(_worker, range(24)))
        assert results == [f"/t/{idx}" for idx in range(24)]
        key = ("http", "127.0.0.1", port)
        assert len(opener._idle.get(key, ())) <= 2
    finally:
        opener.close()
        server.shutdown()
        server.server_close()


def test_keepalive_proxy_fallback_and_no_proxy_bypass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proxy env vars delegate to redirect-refusing urllib opener unless bypassed."""
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    monkeypatch.setenv("NO_PROXY", "internal.example")

    ssl_ctx = ssl.create_default_context()
    events: list[tuple[str, str, int]] = []
    opener = KeepAliveOpener(
        ssl_context=ssl_ctx,
        observer=lambda m, u, s, _d: events.append((m, u, s)),
    )

    class _FakeProxyDirector:
        def __init__(self) -> None:
            self.calls = 0

        def open(self, request: urllib.request.Request, timeout: float = 30.0) -> Any:
            del timeout
            self.calls += 1
            if "err" in request.full_url:
                raise urllib.error.HTTPError(
                    request.full_url,
                    502,
                    "Bad Gateway",
                    HTTPMessage(),
                    io.BytesIO(b"gw"),
                )
            if "down" in request.full_url:
                raise urllib.error.URLError("proxy unreachable")
            return _PooledResponse(
                b'{"proxied":true}',
                status=200,
                reason="OK",
                headers=HTTPMessage(),
                url=request.full_url,
            )

    # First exercise real _get_proxy_opener lazy construction (both cached & uncached,
    # with custom SSLContext and with default ssl_context=None).
    built = opener._get_proxy_opener()
    assert opener._get_proxy_opener() is built
    built_handlers: list[Any] = cast(Any, built).handlers
    assert any(isinstance(h, _RefuseRedirect) for h in built_handlers)
    plain_proxy_opener = KeepAliveOpener()._get_proxy_opener()
    plain_handlers: list[Any] = cast(Any, plain_proxy_opener).handlers
    assert any(isinstance(h, _RefuseRedirect) for h in plain_handlers)
    assert (
        _RefuseRedirect().redirect_request(
            urllib.request.Request("https://a.example"),
            io.BytesIO(),
            302,
            "Found",
            HTTPMessage(),
            "https://b.example",
        )
        is None
    )

    fake_director = _FakeProxyDirector()
    opener._proxy_opener = fake_director  # type: ignore[assignment]

    resp = opener.open(urllib.request.Request("https://external.example/api"))
    assert resp.read() == b'{"proxied":true}'
    with pytest.raises(urllib.error.HTTPError):
        opener.open(urllib.request.Request("https://external.example/err"))
    with pytest.raises(urllib.error.URLError):
        opener.open(urllib.request.Request("https://external.example/down"))

    assert fake_director.calls == 3
    assert events == [
        ("GET", "https://external.example/api", 200),
        ("GET", "https://external.example/err", 502),
        ("GET", "https://external.example/down", 0),
    ]

    # NO_PROXY host (empty comma entries, leading dot, and port) bypasses proxy.
    from livery.forge._http import _uses_env_proxy

    monkeypatch.setenv("NO_PROXY", " , .internal.example:443")
    assert _uses_env_proxy("https", "internal.example") is False
    assert _uses_env_proxy("https", "api.internal.example") is False
    assert _uses_env_proxy("https", "external.example") is True


def test_request_observers_forge_context_managers_and_footman_profile_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Observer hooks fire across ReplayOpener/custom openers, and _dev spans."""
    seen_default: list[tuple[str, str, int]] = []
    seen_scoped: list[tuple[str, str, int]] = []

    def _default_obs(method: str, url: str, status: int, _ms: float) -> None:
        seen_default.append((method, url, status))

    def _scoped_obs(method: str, url: str, status: int, _ms: float) -> None:
        seen_scoped.append((method, url, status))

    prev = set_request_observer(_default_obs)
    try:
        assert get_request_observer() is _default_obs
        cassette = Cassette(
            [
                Exchange(
                    "GET",
                    "https://api.github.com/user",
                    "",
                    200,
                    "OK",
                    "application/json",
                    '{"login":"octo"}',
                ),
                Exchange(
                    "GET",
                    "https://api.github.com/missing",
                    "",
                    404,
                    "Not Found",
                    "application/json",
                    "{}",
                ),
            ]
        )
        replay = ReplayOpener(cassette)
        with GithubForge("https://api.github.com", token="tok", opener=replay) as gh:
            assert gh.whoami() == "octo"
            with observe_requests(_scoped_obs):
                assert get_request_observer() is _scoped_obs
                assert gh._client.request("/missing", none_on=(404,)) is None

        assert seen_default == [("GET", "https://api.github.com/user", 200)]
        assert seen_scoped == [("GET", "https://api.github.com/missing", 404)]

        # With observer=None, non-KeepAliveOpener takes the zero-overhead fast path.
        unobserved_replay = ReplayOpener(
            Cassette(
                [
                    Exchange(
                        "GET",
                        "https://api.github.com/user",
                        "",
                        200,
                        "OK",
                        "application/json",
                        '{"login":"quiet"}',
                    )
                ]
            )
        )
        set_request_observer(None)
        try:
            with GithubForge(
                "https://api.github.com", token="tok", opener=unobserved_replay
            ) as gh_quiet:
                assert get_request_observer() is None
                assert gh_quiet.whoami() == "quiet"
        finally:
            set_request_observer(_default_obs)
        assert len(seen_default) == 1

        # Custom opener raising transport error notifies active observer with status=0,
        # and deduplicates when local_observer is identical to active observer.
        class _BoomOpener:
            def open(
                self, request: urllib.request.Request, /, *, timeout: float = 30.0
            ) -> Any:
                del request, timeout
                raise OSError("boom")

        with (
            JsonClient(
                "https://gitea.example/api/v1", headers={}, opener=_BoomOpener()
            ) as jc,
            pytest.raises(ForgeError, match="server unreachable"),
        ):
            jc.request("/version")
        assert seen_default[-1] == ("GET", "https://gitea.example/api/v1/version", 0)

        # Deduplication when opener.observer is same callable as context observer.
        dedup_calls: list[int] = []

        def _same_obs(_m: str, _u: str, status: int, _ms: float) -> None:
            dedup_calls.append(status)

        from livery.forge._http import _emit_request_timing

        with observe_requests(_same_obs):
            _emit_request_timing(_same_obs, "GET", "https://x.example", 200, 1.0)
        assert dedup_calls == [200]

        # Exercise GiteaForge, GitlabForge, and FakeForge context managers / close().
        with GiteaForge("https://gitea.example/api/v1", token="t") as gt:
            assert gt.token == "t"
        with GitlabForge("https://gitlab.example/api/v4", token="t") as gl:
            assert gl.token == "t"
        with FakeForge() as fk:
            assert not fk.closed
        assert fk.closed

        # Outside a running Footman task, _dev._record_footman_span is a safe no-op.
        dev_mod._record_footman_span("GET", "https://api.github.com/user", 200, 4.5)

        # Inside a running Footman task, _dev._record_footman_span appends forge spans!
        ctx = footman.Context(task="probe", in_task=True)
        with footman.use_context(ctx):
            dev_mod._record_footman_span(
                "GET", "https://api.github.com/user", 200, 12.5
            )
            dev_mod._record_footman_span("POST", "https://api.github.com", 0, 3.0)

        span_names = [(s.stream, s.name) for s in ctx.sections]
        assert ("forge", "GET /user [200]") in span_names
        assert ("forge", "POST / [ERR]") in span_names
    finally:
        set_request_observer(prev)
