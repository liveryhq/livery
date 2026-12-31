"""The HTTP plumbing every REST backend shares.

One JSON client over urllib: authenticated requests, refusal of
redirects, error translation into livery.forge.ForgeError with the
server's words attached, and pagination that is complete or raises.
The network seam is the opener, anything satisfying
livery.forge.testing.UrlOpener, so a backend records and replays its
traffic by construction argument alone.
"""

from __future__ import annotations

import email.utils
import http.client
import io
import json
import math
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from email.message import Message
from http.client import HTTPMessage
from types import TracebackType
from typing import IO, Any, Protocol, Self

from livery.forge._errors import ForgeError, RateLimited
from livery.forge._types import RateBudget

#: Items asked for per page. Every forge here clamps at or above 50, so
#: a batch shorter than this means the last page has been reached.
PAGE_SIZE = 50

#: Pages any one listing walks before the completeness rule raises: the
#: listing is not complete, so "not found" would be a guess.
PAGE_CAP = 40

#: Redirects one asset download follows before it raises. A forge sends
#: at most two hops (the API, then the signed store URL); more is a
#: loop, not a route.
REDIRECT_HOPS = 5

#: Default cap on idle pooled HTTP connections retained per ``(scheme, host, port)``.
DEFAULT_MAX_IDLE_PER_ORIGIN = 8


class RequestObserver(Protocol):
    """Callback receiving ``(method, url, status, duration_ms)`` after each HTTP call.

    *status* is the HTTP response status code, or ``0`` when a transport error
    occurred before an HTTP status line arrived.
    """

    def __call__(
        self, method: str, url: str, status: int, duration_ms: float, /
    ) -> None:
        """Observe one completed or failed HTTP request."""
        ...


_DRY_RUN: ContextVar[bool] = ContextVar("livery_forge_dry_run", default=False)
_REQUEST_OBSERVER: ContextVar[RequestObserver | None] = ContextVar(
    "livery_forge_request_observer", default=None
)
_DEFAULT_REQUEST_OBSERVER: RequestObserver | None = None
_READ_ONLY_HTTP_METHODS = frozenset({"GET", "HEAD"})
_IDEMPOTENT_HTTP_METHODS = frozenset({"GET", "HEAD", "PUT", "DELETE", "OPTIONS"})


def get_request_observer() -> RequestObserver | None:
    """Return the active context-scoped or process-default request observer."""
    scoped = _REQUEST_OBSERVER.get()
    return scoped if scoped is not None else _DEFAULT_REQUEST_OBSERVER


def set_request_observer(
    observer: RequestObserver | None,
) -> RequestObserver | None:
    """Install *observer* as the default HTTP timing observer; return the prior one."""
    global _DEFAULT_REQUEST_OBSERVER
    previous = _DEFAULT_REQUEST_OBSERVER
    _DEFAULT_REQUEST_OBSERVER = observer
    return previous


@contextmanager
def observe_requests(observer: RequestObserver | None) -> Generator[None]:
    """Scope *observer* as the active HTTP timing observer for the enclosed block."""
    token = _REQUEST_OBSERVER.set(observer)
    try:
        yield
    finally:
        _REQUEST_OBSERVER.reset(token)


def _emit_request_timing(
    local_observer: RequestObserver | None,
    method: str,
    url: str,
    status: int,
    duration_ms: float,
) -> None:
    """Notify any opener-local and active context/default request observers."""
    active = get_request_observer()
    if local_observer is not None:
        local_observer(method, url, status, duration_ms)
    if active is not None and active is not local_observer:
        active(method, url, status, duration_ms)


def is_dry_run() -> bool:
    """Whether the forge dry-run HTTP write fence is armed in this context."""
    return _DRY_RUN.get()


@contextmanager
def dry_run_guard(active: bool = True) -> Generator[None]:
    """Arm or disarm the forge dry-run HTTP write fence for the enclosed block."""
    token = _DRY_RUN.set(active)
    try:
        yield
    finally:
        _DRY_RUN.reset(token)


def _assert_read_only_if_dry_run(method: str, endpoint: str) -> None:
    """Refuse non-GET/HEAD HTTP requests whenever the dry-run fence is armed."""
    verb = method.upper()
    if is_dry_run() and verb not in _READ_ONLY_HTTP_METHODS:
        raise ForgeError(
            f"forge HTTP write refused under --dry-run: {verb} {endpoint}",
            method=verb,
            endpoint=endpoint,
        )


class Opener(Protocol):
    """The network seam: urllib's opener shape, replayable in tests."""

    def open(self, request: urllib.request.Request, /, *, timeout: float = 30.0) -> Any:
        """Open *request* and return a urllib response object."""
        ...


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """Report a redirect instead of replaying the request elsewhere.

    urllib's default handler copies every non-Content header onto the
    redirected request, the Authorization token included, with no
    same-host check, and 301/302 turn a POST into a GET. A
    misconfigured or hostile server could collect the token, and a
    write could silently become a read. Returning None makes urllib
    raise the 3xx as an HTTPError, which the client renders as a
    livery.forge.ForgeError naming the location.
    """

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        """Refuse every redirect: None means "do not follow this"."""
        return None


class _PooledResponse:
    """Drained HTTP response compatible with ``urllib`` response consumers."""

    def __init__(
        self,
        body: bytes,
        *,
        status: int,
        reason: str,
        headers: HTTPMessage,
        url: str,
    ) -> None:
        self._buf = io.BytesIO(body)
        self.status = status
        self.code = status
        self.reason = reason
        self.headers = headers
        self.url = url

    def read(self, amt: int | None = None) -> bytes:
        """Read up to *amt* bytes (or all remaining bytes when ``None``)."""
        return self._buf.read() if amt is None else self._buf.read(amt)

    def close(self) -> None:
        """Close the in-memory response buffer."""
        self._buf.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        del exc_type, exc, tb
        self.close()


def _uses_env_proxy(scheme: str, host: str) -> bool:
    """Return True when environment proxy variables apply to *(scheme, host)*."""
    has_proxy = any(
        os.environ.get(key, "").strip()
        for key in (
            f"{scheme.upper()}_PROXY",
            f"{scheme}_proxy",
            "ALL_PROXY",
            "all_proxy",
        )
    )
    if not has_proxy:
        return False
    no_proxy = (os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "").strip()
    target = host.lower()
    for raw in no_proxy.split(","):
        rule = raw.strip().lower().partition(":")[0]
        if not rule:
            continue
        bare = rule.lstrip(".")
        if rule == "*" or target == bare or target.endswith(f".{bare}"):
            return False
    return True


class KeepAliveOpener:
    """Thread-safe per-``(scheme, host, port)`` HTTP/1.1 keep-alive connection pool.

    Sends ``Connection: keep-alive``, drains response bodies completely before
    returning healthy sockets to the idle pool, evicts sockets on
    ``Connection: close`` or transport errors, falls back to a redirect-refusing
    ``urllib`` opener when environment proxies apply, and retries once on a
    fresh connection when a pooled idle socket closes before sending bytes on an
    idempotent or retryable request.
    """

    def __init__(
        self,
        *,
        ssl_context: ssl.SSLContext | None = None,
        max_idle_per_origin: int = DEFAULT_MAX_IDLE_PER_ORIGIN,
        observer: RequestObserver | None = None,
    ) -> None:
        self._ssl_context = ssl_context
        self._max_idle = max(1, max_idle_per_origin)
        self._observer = observer
        self._lock = threading.Lock()
        self._idle: dict[tuple[str, str, int], deque[http.client.HTTPConnection]] = {}
        self._generation = 0
        self._proxy_opener: urllib.request.OpenerDirector | None = None

    def _get_proxy_opener(self) -> urllib.request.OpenerDirector:
        """Lazily build the redirect-refusing ``urllib`` proxy fallback opener."""
        with self._lock:
            if self._proxy_opener is None:
                handlers: list[urllib.request.BaseHandler] = [_RefuseRedirect()]
                if self._ssl_context is not None:
                    handlers.append(
                        urllib.request.HTTPSHandler(context=self._ssl_context)
                    )
                self._proxy_opener = urllib.request.build_opener(*handlers)
            return self._proxy_opener

    def _make_connection(
        self, scheme: str, host: str, port: int, timeout: float
    ) -> http.client.HTTPConnection:
        """Construct a fresh HTTP or HTTPS connection for *(scheme, host, port)*."""
        if scheme == "https":
            return http.client.HTTPSConnection(
                host, port, timeout=timeout, context=self._ssl_context
            )
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def _checkout(
        self,
        key: tuple[str, str, int],
        host: str,
        timeout: float,
    ) -> tuple[http.client.HTTPConnection, bool, int]:
        """Pop a warm idle connection for *key* or build a fresh one."""
        stale: list[http.client.HTTPConnection] = []
        chosen: http.client.HTTPConnection | None = None
        with self._lock:
            gen = self._generation
            bucket = self._idle.get(key)
            while bucket:
                candidate = bucket.pop()
                if not bucket:
                    self._idle.pop(key, None)
                sock = candidate.sock
                if sock is not None:
                    candidate.timeout = timeout
                    sock.settimeout(timeout)
                    chosen = candidate
                    break
                stale.append(candidate)
        for dead in stale:
            dead.close()
        if chosen is not None:
            return chosen, True, gen
        scheme, _norm_host, port = key
        return self._make_connection(scheme, host, port, timeout), False, gen

    def _checkin(
        self,
        key: tuple[str, str, int],
        conn: http.client.HTTPConnection,
        gen: int,
    ) -> None:
        """Return healthy *conn* to *key*'s idle pool, closing excess or stale ones."""
        evicted: http.client.HTTPConnection | None = None
        with self._lock:
            if gen != self._generation or conn.sock is None:
                evicted = conn
            else:
                bucket = self._idle.get(key)
                if bucket is None:
                    bucket = deque()
                    self._idle[key] = bucket
                if len(bucket) >= self._max_idle:
                    evicted = bucket.popleft()
                bucket.append(conn)
        if evicted is not None:
            evicted.close()

    def _open_via_proxy(
        self,
        request: urllib.request.Request,
        *,
        method: str,
        url: str,
        timeout: float,
    ) -> Any:
        """Execute *request* via the ``urllib`` proxy fallback opener with timing."""
        t0 = time.perf_counter()
        opener = self._get_proxy_opener()
        try:
            response = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            _emit_request_timing(self._observer, method, url, exc.code, duration_ms)
            raise
        except BaseException:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            _emit_request_timing(self._observer, method, url, 0, duration_ms)
            raise
        status = int(
            getattr(response, "status", None) or getattr(response, "code", 200)
        )
        duration_ms = (time.perf_counter() - t0) * 1000.0
        _emit_request_timing(self._observer, method, url, status, duration_ms)
        return response

    def open(self, request: urllib.request.Request, /, *, timeout: float = 30.0) -> Any:
        """Send *request* over a pooled keep-alive connection and drain its body."""
        url = request.full_url
        method = request.get_method().upper()
        parts = urllib.parse.urlsplit(url)
        scheme = parts.scheme.lower()
        host = parts.hostname or ""
        if scheme not in ("http", "https") or not host:
            t0 = time.perf_counter()
            duration_ms = (time.perf_counter() - t0) * 1000.0
            _emit_request_timing(self._observer, method, url, 0, duration_ms)
            raise urllib.error.URLError(f"unsupported URL: {url}")

        if _uses_env_proxy(scheme, host):
            return self._open_via_proxy(
                request, method=method, url=url, timeout=timeout
            )

        port = (
            parts.port if parts.port is not None else (443 if scheme == "https" else 80)
        )
        key = (scheme, host.lower(), port)
        target = parts.path or "/"
        if parts.query:
            target = f"{target}?{parts.query}"

        hdrs: dict[str, str] = {}
        req_conn_hdr = ""
        has_user_agent = False
        for header_name, header_val in request.header_items():
            hdrs[header_name] = header_val
            lowered = header_name.lower()
            if lowered == "connection":
                req_conn_hdr = header_val.lower()
            elif lowered == "user-agent":
                has_user_agent = True
        if not req_conn_hdr:
            hdrs["Connection"] = "keep-alive"
            req_conn_hdr = "keep-alive"
        if not has_user_agent:
            hdrs["User-Agent"] = "livery-forge"

        can_retry = method in _IDEMPOTENT_HTTP_METHODS or bool(
            getattr(request, "retryable", False)
        )
        t0 = time.perf_counter()
        while True:
            conn, reused, gen = self._checkout(key, host, timeout)
            try:
                conn.request(method, target, body=request.data, headers=hdrs)
                raw_resp = conn.getresponse()
            except (
                http.client.RemoteDisconnected,
                http.client.BadStatusLine,
                ConnectionResetError,
                BrokenPipeError,
            ):
                conn.close()
                if reused and can_retry:
                    continue
                duration_ms = (time.perf_counter() - t0) * 1000.0
                _emit_request_timing(self._observer, method, url, 0, duration_ms)
                raise
            except BaseException:
                conn.close()
                duration_ms = (time.perf_counter() - t0) * 1000.0
                _emit_request_timing(self._observer, method, url, 0, duration_ms)
                raise
            break

        status = raw_resp.status
        reason = raw_resp.reason
        resp_headers = raw_resp.headers
        try:
            body = raw_resp.read()
        except BaseException:
            conn.close()
            duration_ms = (time.perf_counter() - t0) * 1000.0
            _emit_request_timing(self._observer, method, url, status, duration_ms)
            raise

        resp_conn_hdr = _header(resp_headers, "Connection").lower()
        keep_open = (
            not raw_resp.will_close
            and "close" not in resp_conn_hdr
            and "close" not in req_conn_hdr
            and conn.sock is not None
        )
        if keep_open:
            self._checkin(key, conn, gen)
        else:
            conn.close()

        duration_ms = (time.perf_counter() - t0) * 1000.0
        _emit_request_timing(self._observer, method, url, status, duration_ms)
        if status >= 300:
            raise urllib.error.HTTPError(
                url, status, reason, resp_headers, io.BytesIO(body)
            )
        return _PooledResponse(
            body,
            status=status,
            reason=reason,
            headers=resp_headers,
            url=url,
        )

    def close(self) -> None:
        """Deterministically close all idle pooled sockets and advance generation."""
        to_close: list[http.client.HTTPConnection] = []
        with self._lock:
            self._generation += 1
            for bucket in self._idle.values():
                to_close.extend(bucket)
            self._idle.clear()
        for conn in to_close:
            conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        del exc_type, exc, tb
        self.close()


def default_opener(
    *,
    ssl_context: ssl.SSLContext | None = None,
    observer: RequestObserver | None = None,
) -> KeepAliveOpener:
    """The thread-safe keep-alive opener a backend uses when none is injected."""
    return KeepAliveOpener(ssl_context=ssl_context, observer=observer)


def _header(headers: Message | None, *names: str) -> str:
    """The first of *names* the response carries, or empty."""
    if headers is None:
        return ""
    for name in names:
        value = headers.get(name)
        if value:
            return value.strip()
    return ""


def spent(status: int, headers: Message | None) -> bool:
    """Whether a refusal says the API budget is spent, not that access is denied.

    A 429 always is. A 403 is when the primary budget reads zero
    (GitHub's ``X-RateLimit-Remaining: 0``) or the server asks the
    caller to come back later (``Retry-After``, GitHub's secondary
    limit); any other 403 is a permission the token lacks.
    """
    if status == 429:
        return True
    if status != 403:
        return False
    remaining = _header(headers, "X-RateLimit-Remaining", "RateLimit-Remaining")
    return remaining == "0" or bool(_header(headers, "Retry-After"))


def reset_time(headers: Message | None, *, now: float) -> float | None:
    """When the budget returns, as seconds since the epoch; None when unsaid.

    ``Retry-After`` wins, in seconds or as an HTTP date; else the reset
    the budget headers name (GitHub's ``X-RateLimit-Reset``, GitLab's
    ``RateLimit-Reset``), which are epoch seconds.
    """
    retry = _header(headers, "Retry-After")
    if retry:
        if retry.isdigit():
            return now + int(retry)
        try:
            return email.utils.parsedate_to_datetime(retry).timestamp()
        except (TypeError, ValueError):
            pass
    reset = _header(headers, "X-RateLimit-Reset", "RateLimit-Reset")
    if reset.isdigit():
        return float(reset)
    return None


def read_budget(headers: Message | None) -> RateBudget | None:
    """The budget a response reports, or None when it reports none."""
    remaining = _header(headers, "X-RateLimit-Remaining", "RateLimit-Remaining")
    limit = _header(headers, "X-RateLimit-Limit", "RateLimit-Limit")
    if not (remaining.isdigit() and limit.isdigit()):
        return None
    return RateBudget(
        remaining=int(remaining),
        limit=int(limit),
        reset_at=reset_time(headers, now=time.time()),
    )


def limit_message(
    status: int, method: str, endpoint: str, reset_at: float | None, now: float
) -> str:
    """The refusal for a spent budget, naming when it returns."""
    if reset_at is None:
        when = "the forge did not say when it resets"
    else:
        clock = time.strftime("%H:%M", time.localtime(reset_at))
        minutes = max(0, math.ceil((reset_at - now) / 60))
        when = f"it resets at {clock}, in {minutes} min"
    return (
        f"HTTP {status} on {method} {endpoint}: the forge's API rate limit is"
        f" spent; {when}"
    )


def _origin(url: str) -> tuple[str, str]:
    """Return lowercase ``(scheme, host[:port])`` with default ports stripped."""
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = parts.port
    if (scheme == "https" and port == 443) or (scheme == "http" and port == 80):
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    return scheme, netloc


class JsonClient:
    """An authenticated JSON API client for one server.

    Args:
        api_base: The API root, no trailing slash.
        headers: The authentication headers (or a zero-arg callable returning
            fresh headers on each call for auto-refreshing tokens). An empty
            mapping reads anonymously.
        opener: The network seam; the redirect-refusing default when
            omitted.
    """

    def __init__(
        self,
        api_base: str,
        *,
        headers: Mapping[str, str] | Callable[[], Mapping[str, str]],
        opener: Opener | None = None,
        timeout: float = 30,
    ) -> None:
        """Bind the client to *api_base* with *headers*.

        *timeout* bounds each request unless a call overrides it: a
        heavyweight server (a single-node GitLab under load) needs
        more headroom than a light one, and the backend knows which
        it is talking to.
        """
        self.api_base = api_base.rstrip("/")
        self._headers_fn: Callable[[], Mapping[str, str]] | None
        self._static_headers: dict[str, str]
        if isinstance(headers, Mapping):
            self._headers_fn = None
            self._static_headers = dict(headers)
        else:
            self._headers_fn = headers
            self._static_headers = {}
        self._base_origin = _origin(self.api_base)
        self._opener = opener if opener is not None else default_opener()
        self._timeout = timeout
        #: The API budget the server reported on its last response; None
        #: before any, or from a server that reports none.
        self.budget: RateBudget | None = None

    def _resolve_headers(self) -> dict[str, str]:
        """Return fresh headers for one request."""
        if self._headers_fn is not None:
            return dict(self._headers_fn())
        return dict(self._static_headers)

    def _open_request(self, request: urllib.request.Request, *, timeout: float) -> Any:
        """Open *request* via ``self._opener``, timing non-KeepAliveOpener seams."""
        if isinstance(self._opener, KeepAliveOpener):
            return self._opener.open(request, timeout=timeout)
        if get_request_observer() is None:
            return self._opener.open(request, timeout=timeout)
        method = request.get_method().upper()
        url = request.full_url
        t0 = time.perf_counter()
        try:
            response = self._opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            _emit_request_timing(None, method, url, exc.code, duration_ms)
            raise
        except BaseException:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            _emit_request_timing(None, method, url, 0, duration_ms)
            raise
        status = int(
            getattr(response, "status", None) or getattr(response, "code", 200)
        )
        duration_ms = (time.perf_counter() - t0) * 1000.0
        _emit_request_timing(None, method, url, status, duration_ms)
        return response

    def close(self) -> None:
        """Close the underlying opener's pooled connections if supported."""
        close_fn = getattr(self._opener, "close", None)
        if callable(close_fn):
            close_fn()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        del exc_type, exc, tb
        self.close()

    def request(
        self,
        endpoint: str,
        *,
        method: str = "GET",
        data: dict[str, Any] | None = None,
        none_on: tuple[int, ...] = (),
        timeout: float | None = None,
    ) -> Any:
        """Make one request; the parsed JSON answer, or None per *none_on*.

        Returns the parsed JSON body ({} for an empty one). Statuses in
        *none_on* return None instead of raising; every other HTTP
        error raises livery.forge.ForgeError with the status as a
        number and the body verbatim in ``detail``. An unreachable
        server raises the same type with no status. A redirect is
        refused rather than followed and raises with the 3xx status.

        *data* is sent as a JSON body whenever it is not None, so an
        empty mapping means "an empty object", not "no body".
        """
        raw = self._raw(
            endpoint,
            method=method,
            data=data,
            none_on=none_on,
            timeout=self._timeout if timeout is None else timeout,
        )
        if raw is None:
            return None
        # strict=False: user-authored fields (PR bodies) have been
        # observed carrying literal control characters, which the
        # default strict decoder rejects mid-poll.
        return json.loads(raw, strict=False) if raw else {}

    def text(
        self,
        endpoint: str,
        *,
        none_on: tuple[int, ...] = (),
        timeout: float | None = None,
    ) -> str | None:
        """GET *endpoint* as plain text (a job log), or None per *none_on*."""
        raw = self._raw(
            endpoint,
            method="GET",
            data=None,
            none_on=none_on,
            timeout=self._timeout if timeout is None else timeout,
        )
        return None if raw is None else raw.decode("utf-8", errors="replace")

    def upload(
        self,
        endpoint: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        timeout: float | None = None,
    ) -> Any:
        """POST *data* as one raw body to *endpoint*; the parsed JSON answer.

        *endpoint* is relative to the API root, or absolute when it
        starts with ``http``: GitHub takes uploads on a host of its
        own. Every error raises as `request` does.
        """
        raw = self._raw(
            endpoint,
            method="POST",
            data=None,
            none_on=(),
            timeout=self._timeout if timeout is None else timeout,
            raw_body=data,
            content_type=content_type,
        )
        return json.loads(raw, strict=False) if raw else {}

    def multipart(
        self,
        endpoint: str,
        field: str,
        filename: str,
        data: bytes,
        *,
        timeout: float | None = None,
    ) -> Any:
        """POST *data* as the file part *field* of a multipart form; the JSON answer."""
        boundary = f"----livery-forge-{uuid.uuid4().hex}"
        body = b"".join(
            (
                f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="{field}";'
                f' filename="{filename}"\r\n'.encode(),
                b"Content-Type: application/octet-stream\r\n\r\n",
                data,
                f"\r\n--{boundary}--\r\n".encode(),
            )
        )
        raw = self._raw(
            endpoint,
            method="POST",
            data=None,
            none_on=(),
            timeout=self._timeout if timeout is None else timeout,
            raw_body=body,
            content_type=f"multipart/form-data; boundary={boundary}",
        )
        return json.loads(raw, strict=False) if raw else {}

    def download(self, endpoint: str, *, accept: str = "") -> bytes:
        """GET *endpoint* and return its bytes, redirects followed.

        The one read that must follow a redirect: a forge hands the
        bytes of a release asset to a signed URL on a store of its
        own. The credential rides the first hop alone. A hop to
        another host drops it, because the signed URL carries its own
        authorisation and a second one is rejected by the store.

        *accept* sets the Accept header, which is how GitHub is asked
        for the bytes of an asset rather than its JSON.

        Raises:
            ForgeError: for any HTTP error, an unreachable server, or
                a redirect chain longer than
                `livery.forge._http.REDIRECT_HOPS`.
        """
        url = endpoint if endpoint.startswith("http") else f"{self.api_base}{endpoint}"
        for _hop in range(REDIRECT_HOPS):
            # Attach credentials ONLY when the target scheme and host match
            # this client's configured API base (both on the initial hop and
            # across redirects) so foreign asset URLs never receive API tokens.
            if _origin(url) == self._base_origin:
                headers = self._resolve_headers()
            else:
                headers = {}
            if accept:
                headers["Accept"] = accept
            request = urllib.request.Request(url, method="GET", headers=headers)
            try:
                response = self._open_request(request, timeout=self._timeout)
            except urllib.error.HTTPError as exc:
                location = exc.headers.get("Location", "") if exc.headers else ""
                if 300 <= exc.code < 400 and location:
                    url = urllib.parse.urljoin(url, location)
                    continue
                detail = exc.read().decode(errors="replace")
                if spent(exc.code, exc.headers):
                    reset_at = reset_time(exc.headers, now=time.time())
                    raise RateLimited(
                        limit_message(exc.code, "GET", endpoint, reset_at, time.time()),
                        reset_at=reset_at,
                        status=exc.code,
                        method="GET",
                        endpoint=endpoint,
                        detail=detail,
                    ) from exc
                raise ForgeError(
                    f"HTTP {exc.code} on GET {endpoint}: {detail}",
                    status=exc.code,
                    method="GET",
                    endpoint=endpoint,
                    detail=detail,
                ) from exc
            except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
                raise ForgeError(
                    f"server unreachable on GET {endpoint}: {exc}",
                    method="GET",
                    endpoint=endpoint,
                ) from exc
            read: bytes = response.read()
            return read
        raise ForgeError(
            f"GET {endpoint} redirected more than {REDIRECT_HOPS} times",
            method="GET",
            endpoint=endpoint,
        )

    def _raw(
        self,
        endpoint: str,
        *,
        method: str,
        data: dict[str, Any] | None,
        none_on: tuple[int, ...],
        timeout: float,
        raw_body: bytes | None = None,
        content_type: str = "",
    ) -> bytes | None:
        _assert_read_only_if_dry_run(method, endpoint)
        url = endpoint if endpoint.startswith("http") else f"{self.api_base}{endpoint}"
        payload = json.dumps(data).encode() if data is not None else raw_body
        headers = self._resolve_headers()
        if data is not None:
            headers["Content-Type"] = "application/json"
        elif raw_body is not None:
            headers["Content-Type"] = content_type or "application/octet-stream"
        request = urllib.request.Request(
            url, data=payload, method=method, headers=headers
        )
        try:
            response = self._open_request(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if spent(exc.code, exc.headers):
                detail = exc.read().decode(errors="replace")
                reset_at = reset_time(exc.headers, now=time.time())
                raise RateLimited(
                    limit_message(exc.code, method, endpoint, reset_at, time.time()),
                    reset_at=reset_at,
                    status=exc.code,
                    method=method,
                    endpoint=endpoint,
                    detail=detail,
                ) from exc
            if exc.code in none_on:
                return None
            detail = exc.read().decode(errors="replace")
            if 300 <= exc.code < 400:
                location = exc.headers.get("Location", "") if exc.headers else ""
                raise ForgeError(
                    f"the server redirected {method} {endpoint}"
                    + (f" to {location}" if location else "")
                    + ", and following it would resend the token elsewhere."
                    + " Point the configured URL at the server that answers"
                    + " directly.",
                    status=exc.code,
                    method=method,
                    endpoint=endpoint,
                    detail=location,
                ) from exc
            raise ForgeError(
                f"HTTP {exc.code} on {method} {endpoint}: {detail}",
                status=exc.code,
                method=method,
                endpoint=endpoint,
                detail=detail,
            ) from exc
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            # No status: the server never answered, which is a different
            # decision for the caller than any code it could have sent.
            # urllib wraps most transport failures in URLError; a
            # connection the server closes without a response raises
            # http.client's own RemoteDisconnected, and a reset raises
            # the socket's OSError, so all three families fold here.
            raise ForgeError(
                f"server unreachable on {method} {endpoint}: {exc}",
                method=method,
                endpoint=endpoint,
            ) from exc
        self.budget = read_budget(getattr(response, "headers", None)) or self.budget
        try:
            body: bytes = response.read()
        except (OSError, http.client.HTTPException) as exc:
            # The body can drop after the status line arrived.
            raise ForgeError(
                f"server unreachable on {method} {endpoint}: {exc}",
                method=method,
                endpoint=endpoint,
            ) from exc
        return body

    def paginate(
        self,
        fetch: Callable[[int], list[Any]],
        *,
        subject: str,
        size: int = PAGE_SIZE,
    ) -> list[Any]:
        """Collect every page from *fetch*, or raise on an unfinished walk.

        *fetch* takes a 1-based page number and returns that page's
        items; a batch shorter than *size*, the page size *fetch* asks
        for, ends the walk. Hitting livery.forge._http.PAGE_CAP with a
        full last page raises livery.forge.ForgeError naming *subject*:
        the listing is not complete, and a prefix is never the answer.
        """
        return list(self.pages(fetch, subject=subject, size=size))

    def pages(
        self,
        fetch: Callable[[int], list[Any]],
        *,
        subject: str,
        size: int = PAGE_SIZE,
    ) -> Iterator[Any]:
        """Yield the items from *fetch* page by page, fetching as they are read.

        The walk [livery.forge._http.JsonClient.paginate][] collects,
        for a caller that stops at its first match: no page after the
        one holding it is fetched. *size* is the page size *fetch* asks
        for, and a shorter page is the last. The walk raises as
        ``paginate`` does, and only when a caller reads past
        [livery.forge._http.PAGE_CAP][] full pages.
        """
        page = 1
        while page <= PAGE_CAP:
            batch = fetch(page)
            yield from batch
            if len(batch) < size:
                return
            page += 1
        raise ForgeError(
            f"scanned {PAGE_CAP * size} entries of {subject} and the"
            " server has more: reporting a truncated listing would be a"
            " guess. Narrow the query."
        )


def _timestamp_key(stamp: str) -> tuple[int, float, str]:
    """Comparable sort key for an ISO-8601 timestamp string."""
    try:
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return (0, 0.0, stamp)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return (1, parsed.timestamp(), stamp)


def latest_timestamp(stamps: Iterable[str]) -> str:
    """Return the newest non-empty ISO-8601 timestamp in *stamps*, or ``""``."""
    non_empty = [stamp for stamp in stamps if stamp]
    if not non_empty:
        return ""
    return max(non_empty, key=_timestamp_key)
