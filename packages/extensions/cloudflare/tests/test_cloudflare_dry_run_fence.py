"""Phase D4 tests for Cloudflare API dry-run write fence."""

from __future__ import annotations

import json
import sys
import urllib.request
from typing import Any

import pytest

from livery.extensions.cloudflare._api import (
    CloudflareClient,
    CloudflareError,
    dry_run_guard,
    is_dry_run,
)
from livery.footman import Context, use_context


class _FakeResp:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.status = 200
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *_exc: object) -> None:
        pass


def test_cloudflare_dry_run_fence_blocks_writes_and_allows_reads_and_probes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str]] = []

    def _opener(req: urllib.request.Request, _timeout: float) -> _FakeResp:
        seen.append((req.get_method(), req.full_url))
        if req.full_url.endswith("/assets-upload-session"):
            return _FakeResp({"success": True, "result": {"jwt": "j1", "buckets": []}})
        if req.full_url.endswith("/upload-token"):
            return _FakeResp({"success": True, "result": {"jwt": "p1"}})
        if req.full_url.endswith("/check-missing"):
            return _FakeResp({"success": True, "result": []})
        return _FakeResp({"success": True, "result": []})

    client = CloudflareClient("acct-1", "tok-1", opener=_opener)

    assert not is_dry_run()
    with dry_run_guard():
        assert is_dry_run()

        # Read-only GETs and read-only dry-run probes succeed.
        assert client.list_r2_objects("bkt") == ()
        assert client.get_pages_upload_token("proj") == "p1"
        assert client.create_workers_assets_session("scr", {}) == ("j1", ())
        assert client.check_pages_missing_assets("p1", ["abc"]) == ()
        assert len(seen) == 4

        # All mutating API operations refuse before touching the opener.
        with pytest.raises(CloudflareError, match="refused under --dry-run"):
            client.put_r2_object("bkt", "index.html", b"<html/>")
        with pytest.raises(CloudflareError, match="refused under --dry-run"):
            client.delete_r2_object("bkt", "index.html")
        with pytest.raises(CloudflareError, match="refused under --dry-run"):
            client.upload_workers_assets_batch("j1", {"h": (b"x", "text/plain")})
        with pytest.raises(CloudflareError, match="refused under --dry-run"):
            client.deploy_workers_script_assets(
                "scr", completion_jwt="j1", compatibility_date="2025-01-01"
            )
        with pytest.raises(CloudflareError, match="refused under --dry-run"):
            client.upload_pages_assets("p1", [("h", b"x", "text/plain")])
        with pytest.raises(CloudflareError, match="refused under --dry-run"):
            client.upsert_pages_hashes("p1", ["h"])
        with pytest.raises(CloudflareError, match="refused under --dry-run"):
            client.create_pages_deployment("proj", {"/index.html": "h"})
        with pytest.raises(CloudflareError, match="refused under --dry-run"):
            client._request("PATCH", "/accounts/acct-1/other")
        assert len(seen) == 4

    assert not is_dry_run()

    # Footman dry_run context also engages the fence automatically.
    with use_context(Context(dry_run=True)):
        assert is_dry_run()
        with pytest.raises(CloudflareError, match="refused under --dry-run"):
            client.put_r2_object("bkt", "x.txt", b"data")

    # Works cleanly when livery.footman is absent from sys.modules (Tier-1 isolated).
    monkeypatch.delitem(sys.modules, "livery.footman", raising=False)
    assert not is_dry_run()
