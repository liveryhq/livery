"""Thread-safe keep-alive HTTP/HTTPS tier backend with strict redirect isolation."""

from __future__ import annotations

import builtins
import http.client
import threading
import urllib.parse
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final

from livery.strongroom._errors import IntegrityError, MissingObject, Unreachable
from livery.strongroom._formats._manifest import MANIFEST_NAME, Manifest
from livery.strongroom._formats._pack import PackIndex, decode_idx
from livery.strongroom._formats._records import TierListing
from livery.strongroom._tier import (
    Grant,
    ObjectMeta,
    PolicyDenied,
    TierCapabilities,
    validate_tier_key,
)

_REDIRECT_STATUSES: Final[frozenset[int]] = frozenset({301, 302, 303, 307, 308})
_POLICY_STATUSES: Final[frozenset[int]] = frozenset({401, 403, 451})
_SENSITIVE_HEADERS: Final[frozenset[str]] = frozenset(
    {"authorization", "cookie", "proxy-authorization"}
)
REDIRECT_STATUSES: Final[frozenset[int]] = _REDIRECT_STATUSES
POLICY_STATUSES: Final[frozenset[int]] = _POLICY_STATUSES


def _origin(parsed: urllib.parse.SplitResult) -> tuple[str, str, int]:
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = (
        parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    )
    return (scheme, host, port)


http_origin = _origin


def open_http_connection(
    origin: tuple[str, str, int], *, timeout: float
) -> http.client.HTTPConnection:
    """Open an HTTP or HTTPS connection for *origin* `(scheme, host, port)`."""
    scheme, host, port = origin
    if scheme == "https":
        return http.client.HTTPSConnection(host, port, timeout=timeout)
    return http.client.HTTPConnection(host, port, timeout=timeout)


def coalesce_ranges(
    ranges: Sequence[tuple[int, int]], *, max_gap: int = 4096
) -> list[tuple[int, int]]:
    """Merge sorted byte ranges separated by at most *max_gap* bytes."""
    if not ranges:
        return []
    ordered = sorted((off, off + length) for off, length in ranges if length > 0)
    if not ordered:
        return []
    merged: list[tuple[int, int]] = []
    cur_start, cur_end = ordered[0]
    for start, end in ordered[1:]:
        if start <= cur_end + max_gap:
            cur_end = max(cur_end, end)
        else:
            merged.append((cur_start, cur_end - cur_start))
            cur_start, cur_end = start, end
    merged.append((cur_start, cur_end - cur_start))
    return merged


class HttpTierBackend:
    """Pooled keep-alive HTTP/HTTPS `TierBackend` with redirect credential stripping."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 10.0,
        default_grant: Grant | None = None,
        max_redirects: int = 5,
        coalesce_gap: int = 4096,
        algorithm: str = "sha256",
    ) -> None:
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"unsupported base URL {base_url!r}")
        self.base_url: str = base_url.rstrip("/")
        self.timeout = timeout
        self.default_grant = default_grant
        self.max_redirects = max_redirects
        self.coalesce_gap = coalesce_gap
        self.algorithm = algorithm
        self.capabilities: TierCapabilities = TierCapabilities(
            random_read=True,
            conditional_put=False,
            list_prefix=False,
            local_path=False,
            network_fs=True,
        )
        self._local = threading.local()
        self._cache_lock = threading.Lock()
        self._idx_cache: dict[str, PackIndex] = {}
        self._listing_cache: TierListing | None = None
        self._manifest_cache: Manifest | None = None

    def _pool(self) -> dict[tuple[str, str, int], http.client.HTTPConnection]:
        pool: dict[tuple[str, str, int], http.client.HTTPConnection] | None = getattr(
            self._local, "conns", None
        )
        if pool is None:
            pool = {}
            self._local.conns = pool
        return pool

    def _get_conn(self, origin: tuple[str, str, int]) -> http.client.HTTPConnection:
        pool = self._pool()
        conn = pool.get(origin)
        if conn is not None:
            return conn
        conn = open_http_connection(origin, timeout=self.timeout)
        pool[origin] = conn
        return conn

    def _drop_conn(self, origin: tuple[str, str, int]) -> None:
        conn = self._pool().pop(origin, None)
        if conn is not None:
            conn.close()

    def _request_once(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
    ) -> tuple[int, dict[str, str], bytes]:
        parsed = urllib.parse.urlsplit(url)
        origin = _origin(parsed)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"
        for attempt in range(2):
            conn = self._get_conn(origin)
            try:
                conn.request(method, target, headers=headers)
                resp = conn.getresponse()
                body = resp.read()
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                status = resp.status
                return (status, resp_headers, body)
            except (
                http.client.RemoteDisconnected,
                BrokenPipeError,
                ConnectionResetError,
            ):
                self._drop_conn(origin)
                if attempt == 1:
                    raise Unreachable(f"connection reset reaching {url}") from None
            except (OSError, http.client.HTTPException) as error:
                self._drop_conn(origin)
                raise Unreachable(f"network error reaching {url}: {error}") from None
        raise Unreachable(f"request failed for {url}")  # pragma: no cover

    def _send(
        self,
        method: str,
        key: str,
        *,
        grant: Grant | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        validate_tier_key(key)
        url = f"{self.base_url}/{key}"
        initial_origin = _origin(urllib.parse.urlsplit(url))
        active_grant = grant if grant is not None else self.default_grant
        grant_headers = (
            active_grant.to_header_dict() if active_grant is not None else {}
        )
        headers: dict[str, str] = dict(grant_headers)
        if extra_headers:
            headers.update(extra_headers)
        grant_header_names = {name.lower() for name in grant_headers}

        current_url = url
        for _ in range(self.max_redirects + 1):
            status, resp_headers, body = self._request_once(
                method, current_url, headers
            )
            if status in _REDIRECT_STATUSES:
                location = resp_headers.get("location")
                if not location:
                    raise Unreachable(f"redirect without Location for {current_url}")
                next_url = urllib.parse.urljoin(current_url, location)
                next_parsed = urllib.parse.urlsplit(next_url)
                if (
                    next_parsed.scheme.lower() not in ("http", "https")
                    or not next_parsed.hostname
                ):
                    raise Unreachable(f"invalid redirect target {next_url!r}")
                if _origin(next_parsed) != initial_origin:
                    headers = {
                        k: v
                        for k, v in headers.items()
                        if k.lower() not in _SENSITIVE_HEADERS
                        and k.lower() not in grant_header_names
                    }
                current_url = next_url
                continue
            if status in _POLICY_STATUSES:
                raise PolicyDenied(f"HTTP {status} denied access to {key!r}")
            if status == 404:
                raise MissingObject(f"object {key!r} is absent")
            if status not in (200, 206):
                raise Unreachable(f"HTTP {status} fetching {key!r}")
            return (status, resp_headers, body)
        raise Unreachable(f"too many redirects fetching {key!r}")

    def get(self, key: str, *, grant: Grant | None = None) -> bytes:
        _, _, body = self._send("GET", key, grant=grant)
        return body

    def stream_get(
        self,
        key: str,
        consumer: Callable[[bytes], None],
        *,
        grant: Grant | None = None,
    ) -> None:
        """Fetch *key* and pass bytes to *consumer* outside transport error handling."""
        data = self.get(key, grant=grant)
        consumer(data)

    def get_range(
        self,
        key: str,
        offset: int,
        length: int,
        *,
        grant: Grant | None = None,
    ) -> bytes:
        if offset < 0 or length < 0:
            raise ValueError("offset and length must be non-negative")
        if length == 0:
            return b""
        end = offset + length - 1
        status, _, body = self._send(
            "GET",
            key,
            grant=grant,
            extra_headers={"Range": f"bytes={offset}-{end}"},
        )
        if status == 200:
            body = body[offset : offset + length]
        if len(body) != length:
            raise IntegrityError(
                f"short range response for {key!r} at {offset}: {len(body)} != {length}"
            )
        return body

    def get_ranges(
        self,
        key: str,
        ranges: Sequence[tuple[int, int]],
        *,
        grant: Grant | None = None,
    ) -> builtins.list[bytes]:
        if not ranges:
            return []
        merged = coalesce_ranges(ranges, max_gap=self.coalesce_gap)
        fetched: list[tuple[int, bytes]] = [
            (off, self.get_range(key, off, length, grant=grant))
            for off, length in merged
        ]
        results: list[bytes] = []
        for off, length in ranges:
            if length == 0:
                results.append(b"")
                continue
            for m_off, m_data in fetched:
                if m_off <= off and off + length <= m_off + len(m_data):
                    rel = off - m_off
                    results.append(m_data[rel : rel + length])
                    break
        return results

    def head(self, key: str, *, grant: Grant | None = None) -> ObjectMeta:
        _, resp_headers, _ = self._send("HEAD", key, grant=grant)
        raw_len = resp_headers.get("content-length")
        if raw_len is None or not raw_len.isdigit():
            raise Unreachable(f"HEAD response for {key!r} missing Content-Length")
        return ObjectMeta(key=key, size=int(raw_len))

    def list(
        self, prefix: str = "", *, grant: Grant | None = None
    ) -> builtins.list[ObjectMeta]:
        del prefix, grant
        raise PolicyDenied("HTTP tier backend does not support prefix listing")

    def put(
        self,
        key: str,
        data: bytes,
        *,
        if_none_match: bool = False,
        grant: Grant | None = None,
    ) -> bool:
        del key, data, if_none_match, grant
        raise PolicyDenied("HTTP tier backend is read-only")

    def delete(self, key: str, *, grant: Grant | None = None) -> None:
        del key, grant
        raise PolicyDenied("HTTP tier backend is read-only")

    def path(self, key: str) -> Path | None:
        del key
        return None

    def read_manifest(self, *, grant: Grant | None = None) -> Manifest:
        with self._cache_lock:
            if self._manifest_cache is not None:
                return self._manifest_cache
        manifest = Manifest.decode(self.get(MANIFEST_NAME, grant=grant))
        with self._cache_lock:
            self._manifest_cache = manifest
        return manifest

    def read_listing(
        self, key: str = "listing.cbor", *, grant: Grant | None = None
    ) -> TierListing:
        with self._cache_lock:
            if self._listing_cache is not None:
                return self._listing_cache
        listing = TierListing.decode(self.get(key, grant=grant))
        with self._cache_lock:
            self._listing_cache = listing
        return listing

    def read_pack_index(self, idx_key: str, *, grant: Grant | None = None) -> PackIndex:
        with self._cache_lock:
            cached = self._idx_cache.get(idx_key)
            if cached is not None:
                return cached
        idx = decode_idx(self.get(idx_key, grant=grant), algorithm=self.algorithm)
        with self._cache_lock:
            self._idx_cache[idx_key] = idx
        return idx

    def close(self) -> None:
        """Close all pooled connections held by the calling thread."""
        pool = self._pool()
        for conn in list(pool.values()):
            conn.close()
        pool.clear()
