"""Pure-stdlib Cloudflare REST API v4 client for ``livery-extensions-cloudflare``.

Uses only Python's standard library (``urllib.request`` / ``json`` /
``urllib.parse``) so Tier-1 isolated publish jobs require zero third-party
HTTP or SDK packages. Never includes bearer token bytes in error messages.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from livery.extensions.cloudflare._contract import API_BASE

#: Type alias for a urllib-compatible HTTP opener callable.
HttpOpener = Callable[[urllib.request.Request, float], Any]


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


def _redact(text: str, token: str) -> str:
    """Replace any occurrence of *token* in *text* with ``<redacted>``."""
    if not token:
        return text
    return text.replace(token, "<redacted>")


def _format_api_errors(payload: object, *, token: str) -> str:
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
            return _redact("; ".join(parts), token)
    return ""


def _default_opener(request: urllib.request.Request, timeout: float) -> Any:
    return urllib.request.urlopen(request, timeout=timeout)


class CloudflareClient:
    """Minimal pure-stdlib client for Cloudflare's REST API v4.

    Attributes:
        account_id: Cloudflare account identifier.
        base_url: API base URL (defaults to ``API_BASE``).
        timeout: Per-request socket timeout in seconds.
    """

    def __init__(
        self,
        account_id: str,
        token: str,
        *,
        base_url: str = API_BASE,
        timeout: float = 60.0,
        opener: HttpOpener | None = None,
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
        self.account_id: str = cleaned_account
        self._token: str = cleaned_token
        self.base_url: str = base_url.rstrip("/")
        self.timeout: float = timeout
        self._opener: HttpOpener = _default_opener if opener is None else opener

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        url = f"{self.base_url}{path}"
        req_headers = {
            "Authorization": f"Bearer {self._token}",
            "User-Agent": "livery-extensions-cloudflare/0.0.1",
        }
        if headers:
            req_headers.update(headers)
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
                return status, raw
        except urllib.error.HTTPError as error:
            raw_err = error.read() if hasattr(error, "read") else b""
            detail = ""
            if raw_err:
                try:
                    detail = _format_api_errors(
                        json.loads(raw_err.decode("utf-8", errors="replace")),
                        token=self._token,
                    )
                except json.JSONDecodeError:
                    detail = _redact(
                        raw_err.decode("utf-8", errors="replace").strip(),
                        self._token,
                    )
            reason = _redact(error.reason, self._token)
            suffix = f": {detail}" if detail else (f": {reason}" if reason else "")
            raise CloudflareError(
                f"Cloudflare API {method} {path} failed (HTTP {error.code}){suffix}"
            ) from None
        except (urllib.error.URLError, OSError) as error:
            reason_text = _redact(str(error), self._token)
            raise CloudflareError(
                f"Cloudflare API {method} {path} network error: {reason_text}"
            ) from None

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        _status, raw = self._request(method, path, body=body, headers=headers)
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
            detail = _format_api_errors(parsed, token=self._token) or "unknown error"
            raise CloudflareError(
                f"Cloudflare API {method} {path} reported failure: {detail}"
            )
        return parsed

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
