"""Pure-stdlib Cloudflare REST API v4 client for ``livery-extensions-cloudflare``.

Uses only Python's standard library (``http.client`` / ``urllib.request`` /
``json`` / ``urllib.parse``) so Tier-1 isolated publish jobs require zero
third-party HTTP or SDK packages. Pools HTTP/1.1 keep-alive connections per
thread for concurrent uploads, retries transient ``429``/``5xx`` and keep-alive
reset errors, and never includes bearer token or upload JWT bytes in errors.
"""

from __future__ import annotations

import base64
import http.client
import json
import queue
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Self

from livery.extensions.cloudflare._contract import (
    API_BASE,
    DEFAULT_NOT_FOUND_HANDLING,
)

#: Type alias for a urllib-compatible HTTP opener callable.
HttpOpener = Callable[[urllib.request.Request, float], Any]

#: HTTP status codes treated as transient and retried with backoff.
_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})

#: Upper bound in seconds for honoring a server ``Retry-After`` header.
_MAX_RETRY_AFTER = 30.0

_DRY_RUN: ContextVar[bool] = ContextVar("livery_cloudflare_dry_run", default=False)
_READ_ONLY_HTTP_METHODS = frozenset({"GET", "HEAD"})


def is_dry_run() -> bool:
    """Whether Cloudflare API writes are currently refused for dry-run."""
    if _DRY_RUN.get():
        return True
    mod = sys.modules.get("livery.footman")
    return bool(mod is not None and mod.dry_run())


@contextmanager
def dry_run_guard(active: bool = True) -> Generator[None]:
    """Arm or disarm the Cloudflare API dry-run write fence."""
    token = _DRY_RUN.set(active)
    try:
        yield
    finally:
        _DRY_RUN.reset(token)


class CloudflareError(RuntimeError):
    """Raised when a Cloudflare API call or configuration precondition fails."""


@dataclass(frozen=True)
class R2Object:
    """Metadata for one object listed in a Cloudflare R2 bucket.

    Attributes:
        key: Object key inside the bucket (POSIX-style relative path).
        etag: Object entity tag returned by Cloudflare (empty string when absent).
        size: Object size in bytes (0 when absent).
    """

    key: str
    etag: str = ""
    size: int = 0


def _redact(text: str, *secrets: str) -> str:
    """Replace any occurrence of *secrets* in *text* with ``<redacted>``."""
    out = text
    for secret in secrets:
        if secret:
            out = out.replace(secret, "<redacted>")
    return out


def _format_api_errors(payload: object, *, secrets: tuple[str, ...]) -> str:
    """Extract a readable summary from a Cloudflare v4 JSON error payload."""
    if isinstance(payload, dict):
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            parts: list[str] = []
            for entry in errors:
                if isinstance(entry, dict):
                    code = entry.get("code")
                    msg = str(entry.get("message") or "").strip()
                    if code is not None and msg:
                        parts.append(f"[{code}] {msg}")
                    elif msg:
                        parts.append(msg)
                    else:
                        parts.append(str(entry))
                else:
                    parts.append(str(entry))
            return _redact("; ".join(parts), *secrets)
    return ""


def encode_multipart(
    parts: Sequence[tuple[str, bytes, str, str]],
    *,
    boundary: str = "livery-cf-boundary-7f3a9c1e",
) -> tuple[bytes, str]:
    """Encode *parts* into a deterministic ``multipart/form-data`` payload.

    Each part is a ``(name, body, content_type, filename)`` tuple. When
    *filename* is non-empty, ``filename="..."`` is included in
    ``Content-Disposition``. Returns ``(payload_bytes, content_type_header)``.
    """
    chunks: list[bytes] = []
    boundary_bytes = boundary.encode("ascii")
    for name, data, content_type, filename in parts:
        safe_name = name.replace('"', "")
        disp = f'form-data; name="{safe_name}"'
        if filename:
            safe_file = filename.replace('"', "")
            disp += f'; filename="{safe_file}"'
        chunks.append(b"--" + boundary_bytes + b"\r\n")
        chunks.append(f"Content-Disposition: {disp}\r\n".encode())
        if content_type:
            chunks.append(f"Content-Type: {content_type}\r\n".encode())
        chunks.append(b"\r\n")
        chunks.append(data)
        chunks.append(b"\r\n")
    chunks.append(b"--" + boundary_bytes + b"--\r\n")
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _retry_delay(retry_after: str | None, *, attempt: int, backoff: float) -> float:
    if retry_after:
        try:
            parsed = float(retry_after.strip())
        except ValueError:
            parsed = 0.0
        if parsed > 0:
            return min(parsed, _MAX_RETRY_AFTER)
    return backoff * float(1 << attempt)


def _format_http_error(
    method: str,
    path: str,
    status: int,
    reason: str,
    raw_err: bytes,
    *,
    secrets: tuple[str, ...],
) -> CloudflareError:
    detail = ""
    if raw_err:
        try:
            detail = _format_api_errors(
                json.loads(raw_err.decode("utf-8", errors="replace")),
                secrets=secrets,
            )
        except json.JSONDecodeError:
            detail = _redact(
                raw_err.decode("utf-8", errors="replace").strip(),
                *secrets,
            )
    clean_reason = _redact(reason, *secrets)
    suffix = f": {detail}" if detail else (f": {clean_reason}" if clean_reason else "")
    return CloudflareError(
        f"Cloudflare API {method} {path} failed (HTTP {status}){suffix}"
    )


class CloudflareClient:
    """Minimal pure-stdlib client for Cloudflare's REST API v4.

    Maintains per-thread HTTP/1.1 keep-alive connections when *opener* is not
    overridden so concurrent R2 uploads reuse TCP/TLS connections cleanly.

    Attributes:
        account_id: Cloudflare account identifier.
        base_url: API base URL (defaults to ``API_BASE``).
        timeout: Per-request socket timeout in seconds.
        max_retries: Maximum retry attempts on transient ``429``/``5xx`` or
            network reset errors.
        backoff: Base exponential backoff delay in seconds.
    """

    def __init__(
        self,
        account_id: str,
        token: str,
        *,
        base_url: str = API_BASE,
        timeout: float = 60.0,
        opener: HttpOpener | None = None,
        max_retries: int = 3,
        backoff: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        cleaned_account = account_id.strip()
        cleaned_token = token.strip()
        if not cleaned_account:
            raise CloudflareError(
                "Cloudflare account_id is required (set [cloudflare] account-id"
                " or CLOUDFLARE_ACCOUNT_ID)"
            )
        if not cleaned_token:
            raise CloudflareError(
                "Cloudflare API token is required (set CLOUDFLARE_API_TOKEN)"
            )
        if max_retries < 0:
            raise CloudflareError("max_retries must be >= 0")
        self.account_id: str = cleaned_account
        self._token: str = cleaned_token
        self.base_url: str = base_url.rstrip("/")
        self.timeout: float = timeout
        self._opener: HttpOpener | None = opener
        self.max_retries: int = max_retries
        self.backoff: float = backoff
        self._sleep: Callable[[float], None] = sleep
        parsed = urllib.parse.urlparse(self.base_url)
        self._scheme: str = parsed.scheme
        self._host: str = parsed.hostname or ""
        self._port: int | None = parsed.port
        self._base_path: str = parsed.path.rstrip("/")
        self._pool: queue.LifoQueue[http.client.HTTPConnection] = queue.LifoQueue()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        """Close all idle pooled HTTP/1.1 connections held by this client."""
        while True:
            try:
                conn = self._pool.get_nowait()
            except queue.Empty:
                break
            conn.close()

    def _acquire_connection(self) -> http.client.HTTPConnection:
        try:
            return self._pool.get_nowait()
        except queue.Empty:
            pass
        if self._scheme == "https" and self._host:
            return http.client.HTTPSConnection(
                self._host,
                port=self._port,
                timeout=self.timeout,
                context=ssl.create_default_context(),
            )
        if self._scheme == "http" and self._host:
            return http.client.HTTPConnection(
                self._host,
                port=self._port,
                timeout=self.timeout,
            )
        raise CloudflareError(
            f"Cloudflare API base_url must be http:// or https://: {self.base_url!r}"
        )

    def _send_once(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None,
        req_headers: dict[str, str],
    ) -> tuple[int, str, bytes, str | None]:
        if self._opener is not None:
            url = f"{self.base_url}{path}"
            request = urllib.request.Request(
                url,
                data=body,
                headers=req_headers,
                method=method,
            )
            try:
                with self._opener(request, self.timeout) as response:
                    status = int(getattr(response, "status", 200))
                    raw = bytes(response.read())
                    return status, "", raw, None
            except urllib.error.HTTPError as error:
                raw_err = error.read() if hasattr(error, "read") else b""
                retry_after = (
                    error.headers.get("Retry-After")
                    if error.headers is not None
                    else None
                )
                return error.code, error.reason, raw_err, retry_after

        conn = self._acquire_connection()
        try:
            conn.request(
                method,
                f"{self._base_path}{path}",
                body=body,
                headers=req_headers,
            )
            response = conn.getresponse()
            raw = response.read()
            status = response.status
            reason = response.reason
            retry_after = response.getheader("Retry-After")
            will_close = response.will_close
        except BaseException:
            conn.close()
            raise
        if will_close:
            conn.close()
        else:
            self._pool.put(conn)
        return status, reason, raw, retry_after

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        bearer: str | None = None,
        read_only_probe: bool = False,
    ) -> tuple[int, bytes]:
        verb = method.upper()
        if is_dry_run() and not read_only_probe and verb not in _READ_ONLY_HTTP_METHODS:
            raise CloudflareError(
                f"Cloudflare API write refused under --dry-run: {verb} {path}"
            )
        auth_token = self._token if bearer is None else bearer
        secrets = (self._token, auth_token)
        req_headers = {
            "Authorization": f"Bearer {auth_token}",
            "User-Agent": "livery-extensions-cloudflare/0.0.1",
            "Connection": "keep-alive",
        }
        if headers:
            req_headers.update(headers)
        for attempt in range(self.max_retries + 1):
            try:
                status, reason, raw, retry_after = self._send_once(
                    method, path, body=body, req_headers=req_headers
                )
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                OSError,
            ) as error:
                if attempt < self.max_retries:
                    delay = (
                        0.0
                        if isinstance(error, http.client.RemoteDisconnected)
                        and attempt == 0
                        else self.backoff * (2**attempt)
                    )
                    self._sleep(delay)
                    continue
                reason_text = _redact(str(error), *secrets)
                raise CloudflareError(
                    f"Cloudflare API {method} {path} network error: {reason_text}"
                ) from None
            if status < 400:
                return status, raw
            if status in _RETRYABLE_STATUSES and attempt < self.max_retries:
                self._sleep(
                    _retry_delay(retry_after, attempt=attempt, backoff=self.backoff)
                )
                continue
            raise _format_http_error(method, path, status, reason, raw, secrets=secrets)
        raise AssertionError("unreachable")  # pragma: no cover

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        bearer: str | None = None,
        read_only_probe: bool = False,
    ) -> dict[str, Any]:
        secrets = (self._token, bearer or "")
        _status, raw = self._request(
            method,
            path,
            body=body,
            headers=headers,
            bearer=bearer,
            read_only_probe=read_only_probe,
        )
        if not raw:
            return {"success": True, "result": None}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise CloudflareError(
                f"Cloudflare API {method} {path} returned invalid JSON: {error}"
            ) from None
        if not isinstance(parsed, dict):
            raise CloudflareError(
                f"Cloudflare API {method} {path} returned unexpected JSON payload"
            )
        if parsed.get("success") is False:
            detail = _format_api_errors(parsed, secrets=secrets) or "unknown error"
            raise CloudflareError(
                f"Cloudflare API {method} {path} reported failure: {detail}"
            )
        return parsed

    # --- R2 Objects API -----------------------------------------------------

    def list_r2_objects(
        self, bucket: str, *, prefix: str = "", per_page: int = 1000
    ) -> tuple[R2Object, ...]:
        """List all objects in R2 *bucket* matching *prefix* across all pages."""
        encoded_bucket = urllib.parse.quote(bucket, safe="")
        base_path = (
            f"/accounts/{urllib.parse.quote(self.account_id, safe='')}"
            f"/r2/buckets/{encoded_bucket}/objects"
        )
        found: list[R2Object] = []
        cursor = ""
        while True:
            query: dict[str, str] = {"per_page": str(per_page)}
            if prefix:
                query["prefix"] = prefix
            if cursor:
                query["cursor"] = cursor
            path = f"{base_path}?{urllib.parse.urlencode(query)}"
            payload = self._request_json("GET", path)
            result = payload.get("result")
            entries: list[Any]
            if isinstance(result, list):
                entries = result
            elif isinstance(result, dict) and isinstance(result.get("objects"), list):
                entries = result["objects"]
            else:
                entries = []
            for item in entries:
                if isinstance(item, dict) and isinstance(item.get("key"), str):
                    found.append(
                        R2Object(
                            key=item["key"],
                            etag=str(item.get("etag") or ""),
                            size=int(item.get("size") or 0),
                        )
                    )
            info = payload.get("result_info")
            if isinstance(info, dict) and info.get("is_truncated"):
                next_cursor = str(info.get("cursor") or "")
                if not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor
            else:
                break
        return tuple(found)

    def put_r2_object(
        self,
        bucket: str,
        key: str,
        body: bytes,
        *,
        content_type: str = "application/octet-stream",
        cache_control: str = "",
    ) -> None:
        """Upload *body* to R2 *bucket* at *key* with explicit headers."""
        encoded_bucket = urllib.parse.quote(bucket, safe="")
        encoded_key = urllib.parse.quote(key, safe="/")
        path = (
            f"/accounts/{urllib.parse.quote(self.account_id, safe='')}"
            f"/r2/buckets/{encoded_bucket}/objects/{encoded_key}"
        )
        headers = {"Content-Type": content_type}
        if cache_control:
            headers["Cache-Control"] = cache_control
        self._request_json("PUT", path, body=body, headers=headers)

    def delete_r2_object(self, bucket: str, key: str) -> None:
        """Delete *key* from R2 *bucket*."""
        encoded_bucket = urllib.parse.quote(bucket, safe="")
        encoded_key = urllib.parse.quote(key, safe="/")
        path = (
            f"/accounts/{urllib.parse.quote(self.account_id, safe='')}"
            f"/r2/buckets/{encoded_bucket}/objects/{encoded_key}"
        )
        self._request_json("DELETE", path)

    # --- Workers Static Assets API ------------------------------------------

    def create_workers_assets_session(
        self,
        script: str,
        manifest: Mapping[str, Mapping[str, object]],
    ) -> tuple[str, tuple[tuple[str, ...], ...]]:
        """Start a Workers Static Assets upload session for *script*.

        Returns ``(jwt, buckets)`` where *buckets* contains batches of missing
        file hashes Cloudflare asks to upload (empty when every file is cached).
        """
        encoded_script = urllib.parse.quote(script, safe="")
        path = (
            f"/accounts/{urllib.parse.quote(self.account_id, safe='')}"
            f"/workers/scripts/{encoded_script}/assets-upload-session"
        )
        body = json.dumps({"manifest": manifest}).encode("utf-8")
        payload = self._request_json(
            "POST",
            path,
            body=body,
            headers={"Content-Type": "application/json"},
            read_only_probe=True,
        )
        result = payload.get("result")
        if not isinstance(result, dict):
            raise CloudflareError(
                f"Workers assets-upload-session for {script!r} returned no result"
            )
        jwt = str(result.get("jwt") or "").strip()
        if not jwt:
            raise CloudflareError(
                f"Workers assets-upload-session for {script!r} returned no jwt"
            )
        raw_buckets = result.get("buckets") or []
        buckets: list[tuple[str, ...]] = []
        if isinstance(raw_buckets, list):
            for bucket in raw_buckets:
                if isinstance(bucket, list):
                    hashes = tuple(h for h in bucket if isinstance(h, str) and h)
                    if hashes:
                        buckets.append(hashes)
        return jwt, tuple(buckets)

    def upload_workers_assets_batch(
        self,
        upload_jwt: str,
        batch: Mapping[str, tuple[bytes, str]],
    ) -> str:
        """Upload one batch of base64-encoded static assets using *upload_jwt*.

        *batch* maps each file hash to ``(raw_bytes, content_type)``. Returns
        the completion JWT when returned by Cloudflare (empty string otherwise).
        """
        path = (
            f"/accounts/{urllib.parse.quote(self.account_id, safe='')}"
            "/workers/assets/upload?base64=true"
        )
        parts: list[tuple[str, bytes, str, str]] = [
            (
                file_hash,
                base64.b64encode(raw),
                content_type,
                file_hash,
            )
            for file_hash, (raw, content_type) in batch.items()
        ]
        body, content_type_hdr = encode_multipart(parts)
        payload = self._request_json(
            "POST",
            path,
            body=body,
            headers={"Content-Type": content_type_hdr},
            bearer=upload_jwt,
        )
        result = payload.get("result")
        if isinstance(result, dict):
            return str(result.get("jwt") or "").strip()
        return ""

    def deploy_workers_script_assets(
        self,
        script: str,
        *,
        completion_jwt: str,
        compatibility_date: str,
        not_found_handling: str = DEFAULT_NOT_FOUND_HANDLING,
        worker_js: bytes | None = None,
        run_worker_first: Sequence[str] = ("/api/*",),
    ) -> dict[str, Any]:
        """Finalize a Worker script deployment (assets-only or ES module)."""
        encoded_script = urllib.parse.quote(script, safe="")
        path = (
            f"/accounts/{urllib.parse.quote(self.account_id, safe='')}"
            f"/workers/scripts/{encoded_script}"
        )
        assets_config: dict[str, Any] = {"not_found_handling": not_found_handling}
        metadata: dict[str, Any] = {
            "compatibility_date": compatibility_date,
            "assets": {
                "jwt": completion_jwt,
                "config": assets_config,
            },
        }
        extra_parts: list[tuple[str, bytes, str, str]] = []
        if worker_js is not None:
            assets_config["run_worker_first"] = list(run_worker_first)
            metadata["main_module"] = "_worker.js"
            metadata["keep_bindings"] = ["secret_text", "plain_text"]
            metadata["bindings"] = [{"type": "assets", "name": "ASSETS"}]
            metadata["observability"] = {
                "enabled": True,
                "traces": {"enabled": True},
            }
            extra_parts.append(
                ("_worker.js", worker_js, "application/javascript+module", "_worker.js")
            )
        body, content_type_hdr = encode_multipart(
            [
                (
                    "metadata",
                    json.dumps(metadata).encode("utf-8"),
                    "application/json",
                    "",
                ),
                *extra_parts,
            ]
        )
        payload = self._request_json(
            "PUT",
            path,
            body=body,
            headers={"Content-Type": content_type_hdr},
        )
        result = payload.get("result")
        return result if isinstance(result, dict) else {}

    # --- Pages Direct Upload API --------------------------------------------

    def get_pages_upload_token(self, project: str) -> str:
        """Fetch a short-lived Pages Direct Upload JWT for *project*."""
        encoded_project = urllib.parse.quote(project, safe="")
        path = (
            f"/accounts/{urllib.parse.quote(self.account_id, safe='')}"
            f"/pages/projects/{encoded_project}/upload-token"
        )
        payload = self._request_json("GET", path)
        result = payload.get("result")
        if not isinstance(result, dict) or not str(result.get("jwt") or "").strip():
            raise CloudflareError(f"Pages upload-token for {project!r} returned no jwt")
        return str(result["jwt"]).strip()

    def check_pages_missing_assets(
        self, upload_jwt: str, hashes: Sequence[str]
    ) -> tuple[str, ...]:
        """Return the subset of *hashes* not yet cached in Cloudflare Pages."""
        body = json.dumps({"hashes": list(hashes)}).encode("utf-8")
        payload = self._request_json(
            "POST",
            "/pages/assets/check-missing",
            body=body,
            headers={"Content-Type": "application/json"},
            bearer=upload_jwt,
            read_only_probe=True,
        )
        result = payload.get("result")
        if isinstance(result, list):
            return tuple(h for h in result if isinstance(h, str) and h)
        return ()

    def upload_pages_assets(
        self,
        upload_jwt: str,
        items: Sequence[tuple[str, bytes, str]],
    ) -> None:
        """Upload missing Pages assets as base64 JSON payloads."""
        records = [
            {
                "key": file_hash,
                "value": base64.b64encode(raw).decode("ascii"),
                "metadata": {"contentType": content_type},
                "base64": True,
            }
            for file_hash, raw, content_type in items
        ]
        body = json.dumps(records).encode("utf-8")
        self._request_json(
            "POST",
            "/pages/assets/upload",
            body=body,
            headers={"Content-Type": "application/json"},
            bearer=upload_jwt,
        )

    def upsert_pages_hashes(self, upload_jwt: str, hashes: Sequence[str]) -> None:
        """Register all deployment *hashes* in the Cloudflare Pages asset store."""
        body = json.dumps({"hashes": list(hashes)}).encode("utf-8")
        self._request_json(
            "POST",
            "/pages/assets/upsert-hashes",
            body=body,
            headers={"Content-Type": "application/json"},
            bearer=upload_jwt,
        )

    def create_pages_deployment(
        self,
        project: str,
        manifest: Mapping[str, str],
        *,
        branch: str = "",
        extra_files: Mapping[str, bytes] | None = None,
    ) -> dict[str, Any]:
        """Create a Cloudflare Pages deployment from *manifest* and metadata."""
        encoded_project = urllib.parse.quote(project, safe="")
        path = (
            f"/accounts/{urllib.parse.quote(self.account_id, safe='')}"
            f"/pages/projects/{encoded_project}/deployments"
        )
        parts: list[tuple[str, bytes, str, str]] = [
            (
                "manifest",
                json.dumps(manifest).encode("utf-8"),
                "application/json",
                "",
            )
        ]
        if branch:
            parts.append(("branch", branch.encode("utf-8"), "text/plain", ""))
        if extra_files:
            for name in sorted(extra_files):
                parts.append(
                    (name, extra_files[name], "application/octet-stream", name)
                )
        body, content_type_hdr = encode_multipart(parts)
        payload = self._request_json(
            "POST",
            path,
            body=body,
            headers={"Content-Type": content_type_hdr},
        )
        result = payload.get("result")
        return result if isinstance(result, dict) else {}
