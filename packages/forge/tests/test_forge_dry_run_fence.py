"""Phase D4 tests for livery.forge stdlib dry-run HTTP write fence."""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.request
from typing import Any

import pytest

from livery.forge import ForgeError, GithubForge, SimpleRegistry, dry_run_guard
from livery.forge import is_dry_run as forge_is_dry_run
from livery.forge._http import JsonClient, _assert_read_only_if_dry_run


class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self.status = status
        self._body = body
        self.headers: dict[str, str] = {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_exc: object) -> None:
        pass


class _RecordingOpener:
    def __init__(self, body: bytes = b"{}") -> None:
        self.requests: list[tuple[str, str]] = []
        self._body = body

    def open(self, request: urllib.request.Request, /, *, timeout: float = 30.0) -> Any:
        del timeout
        self.requests.append((request.get_method(), request.full_url))
        return _FakeResponse(self._body)


def test_json_client_and_graphql_refuse_writes_under_dry_run() -> None:
    opener = _RecordingOpener(json.dumps({"ok": True}).encode())
    client = JsonClient("https://api.example.test", headers={}, opener=opener)
    forge = GithubForge(token="tok", api_base="https://api.example.test", opener=opener)

    assert not forge_is_dry_run()
    with dry_run_guard():
        assert forge_is_dry_run()

        # GET and HEAD are permitted.
        assert client.request("/repos/o/r", method="GET") == {"ok": True}
        assert client.request("/repos/o/r", method="HEAD") == {"ok": True}
        assert len(opener.requests) == 2

        # All mutating HTTP verbs and GraphQL mutations refuse before the opener.
        for verb in ("POST", "PUT", "PATCH", "DELETE"):
            with pytest.raises(ForgeError, match="refused under --dry-run"):
                client.request("/repos/o/r/items", method=verb, data={"k": "v"})

        with pytest.raises(ForgeError, match="refused under --dry-run"):
            client.upload("/uploads/asset", b"bytes")

        with pytest.raises(ForgeError, match="refused under --dry-run"):
            client.multipart("/uploads/file", "file", "a.txt", b"bytes")

        with pytest.raises(ForgeError, match="refused under --dry-run"):
            forge.graphql(
                "mutation($id: ID!) {"
                " enablePullRequestAutoMerge(input: {pullRequestId: $id})"
                " { pullRequest { id } } }",
                {"id": "PR_1"},
            )

        # Opener never received any mutating request.
        assert len(opener.requests) == 2

        # Nested disarm works.
        with dry_run_guard(False):
            assert not forge_is_dry_run()
            assert client.request("/repos/o/r/items", method="POST", data={}) == {
                "ok": True
            }
        assert forge_is_dry_run()

    assert not forge_is_dry_run()


def test_simple_registry_allows_get_and_fence_blocks_non_get() -> None:
    payload = json.dumps({"versions": ["1.0.0"]}).encode()
    opener = _RecordingOpener(payload)
    reg = SimpleRegistry("https://pypi.example.test/simple", opener=opener)

    with dry_run_guard():
        assert reg.versions("demo") == ("1.0.0",)
        with pytest.raises(ForgeError, match="refused under --dry-run"):
            _assert_read_only_if_dry_run("POST", "https://pypi.example.test/simple")


def test_forge_remains_stdlib_only_on_import() -> None:
    code = (
        "import sys, livery.forge\n"
        "assert 'livery.footman' not in sys.modules\n"
        "assert not livery.forge.is_dry_run()\n"
        "with livery.forge.dry_run_guard():\n"
        "    assert livery.forge.is_dry_run()\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)
