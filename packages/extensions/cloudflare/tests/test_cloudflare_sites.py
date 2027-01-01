"""Tests for Workers Static Assets and Pages Direct Upload destinations."""

from __future__ import annotations

import base64
import http.server
import json
import threading
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from livery.extensions.cloudflare import (
    DEFAULT_COMPATIBILITY_DATE,
    DEFAULT_NOT_FOUND_HANDLING,
    CloudflareClient,
    CloudflareError,
    PagesTarget,
    WorkersTarget,
    cloudflare_enabled,
    collect_static_assets,
    deploy_pages_directory,
    deploy_workers_assets,
    encode_multipart,
    hash_asset,
    parse_cloudflare_config,
)
from livery.extensions.cloudflare import _entry as entry_mod
from livery.footman import Failed


def _write_ws(tmp_path: Path, extra_toml: str = "") -> Path:
    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["cloudflare"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.13"]\n'
        f"{extra_toml}",
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    return root


@dataclass
class _FakeSitesState:
    """In-memory fake Cloudflare Workers Static Assets + Pages Direct Upload API."""

    account_id: str = "acct-123"
    token: str = "cf-secret-token"
    workers_upload_jwt: str = "workers-upload-jwt-1"
    workers_completion_jwt: str = "workers-complete-jwt-2"
    pages_upload_jwt: str = "pages-upload-jwt-3"
    cached_workers_hashes: set[str] = field(default_factory=set)
    cached_pages_hashes: set[str] = field(default_factory=set)
    workers_uploaded_batches: list[bytes] = field(default_factory=list)
    workers_deployed_payloads: list[bytes] = field(default_factory=list)
    pages_uploaded_items: list[dict[str, Any]] = field(default_factory=list)
    pages_upserted_hashes: list[list[str]] = field(default_factory=list)
    pages_deployments: list[bytes] = field(default_factory=list)
    inject_unknown_hash: str = ""
    omit_completion_jwt: bool = False


@contextmanager
def _fake_sites_server(state: _FakeSitesState) -> Iterator[str]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0"))
            return self.rfile.read(length)

        def _require_bearer(self, expected: str) -> bool:
            if self.headers.get("Authorization") != f"Bearer {expected}":
                self._send_json(
                    401,
                    {
                        "success": False,
                        "errors": [{"code": 10000, "message": "Invalid bearer"}],
                    },
                )
                return False
            return True

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path.endswith("/upload-token"):
                if not self._require_bearer(state.token):
                    return
                self._send_json(
                    200,
                    {
                        "success": True,
                        "result": {"jwt": state.pages_upload_jwt},
                    },
                )
                return
            self._send_json(404, {"success": False, "errors": [{"message": "404"}]})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            body = self._read_body()
            if parsed.path.endswith("/assets-upload-session"):
                if not self._require_bearer(state.token):
                    return
                data = json.loads(body.decode("utf-8"))
                manifest = data["manifest"]
                missing = sorted(
                    {
                        entry["hash"]
                        for entry in manifest.values()
                        if entry["hash"] not in state.cached_workers_hashes
                    }
                )
                if state.inject_unknown_hash:
                    missing = [state.inject_unknown_hash]
                buckets = [[h] for h in missing]
                self._send_json(
                    200,
                    {
                        "success": True,
                        "result": {
                            "jwt": state.workers_upload_jwt,
                            "buckets": buckets,
                        },
                    },
                )
                return

            if parsed.path.endswith("/workers/assets/upload"):
                if not self._require_bearer(state.workers_upload_jwt):
                    return
                state.workers_uploaded_batches.append(body)
                result = (
                    {}
                    if state.omit_completion_jwt
                    else {"jwt": state.workers_completion_jwt}
                )
                self._send_json(200, {"success": True, "result": result})
                return

            if parsed.path == "/pages/assets/check-missing":
                if not self._require_bearer(state.pages_upload_jwt):
                    return
                hashes = json.loads(body.decode("utf-8"))["hashes"]
                missing = [h for h in hashes if h not in state.cached_pages_hashes]
                self._send_json(200, {"success": True, "result": missing})
                return

            if parsed.path == "/pages/assets/upload":
                if not self._require_bearer(state.pages_upload_jwt):
                    return
                items = json.loads(body.decode("utf-8"))
                state.pages_uploaded_items.extend(items)
                for item in items:
                    state.cached_pages_hashes.add(item["key"])
                self._send_json(200, {"success": True, "result": None})
                return

            if parsed.path == "/pages/assets/upsert-hashes":
                if not self._require_bearer(state.pages_upload_jwt):
                    return
                hashes = json.loads(body.decode("utf-8"))["hashes"]
                state.pages_upserted_hashes.append(hashes)
                self._send_json(200, {"success": True, "result": True})
                return

            if parsed.path.endswith("/deployments"):
                if not self._require_bearer(state.token):
                    return
                state.pages_deployments.append(body)
                self._send_json(
                    200,
                    {
                        "success": True,
                        "result": {
                            "id": "dep-999",
                            "url": "https://dep-999.demo.pages.dev",
                        },
                    },
                )
                return

            self._send_json(404, {"success": False, "errors": [{"message": "404"}]})

        def do_PUT(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if "/workers/scripts/" in parsed.path:
                if not self._require_bearer(state.token):
                    return
                state.workers_deployed_payloads.append(self._read_body())
                self._send_json(200, {"success": True, "result": {"id": "livery-sh"}})
                return
            self._send_json(404, {"success": False, "errors": [{"message": "404"}]})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_workers_and_pages_contract_refusals_and_parsing(tmp_path: Path) -> None:
    # Site destination refusals.
    with pytest.raises(Failed, match="expected an array of tables"):
        parse_cloudflare_config({"destinations": {"site": "bad"}})
    with pytest.raises(Failed, match="expected a table"):
        parse_cloudflare_config({"destinations": {"site": ["bad"]}})
    with pytest.raises(Failed, match="missing required 'script'"):
        parse_cloudflare_config(
            {
                "destinations": {
                    "site": [{"provider": "cloudflare-workers", "path": "dist"}]
                }
            }
        )
    with pytest.raises(Failed, match="missing required 'path'"):
        parse_cloudflare_config(
            {
                "destinations": {
                    "site": [
                        {
                            "provider": "cloudflare-workers",
                            "options": {"script": "s"},
                        }
                    ]
                }
            }
        )
    with pytest.raises(Failed, match="duplicate Cloudflare Workers target name"):
        parse_cloudflare_config(
            {
                "destinations": {
                    "site": [
                        {
                            "provider": "cloudflare-workers",
                            "path": "d1",
                            "options": {"script": "s"},
                        },
                        {
                            "provider": "cloudflare-workers",
                            "path": "d2",
                            "options": {"script": "s"},
                        },
                    ]
                }
            }
        )
    with pytest.raises(Failed, match="expected a boolean"):
        parse_cloudflare_config(
            {
                "destinations": {
                    "site": [
                        {
                            "provider": "cloudflare-workers",
                            "path": "d",
                            "options": {"script": "s", "assets-only": "yes"},
                        }
                    ]
                }
            }
        )
    with pytest.raises(Failed, match="must be one of"):
        parse_cloudflare_config(
            {
                "destinations": {
                    "site": [
                        {
                            "provider": "cloudflare-workers",
                            "path": "d",
                            "options": {"script": "s", "not-found-handling": "bogus"},
                        }
                    ]
                }
            }
        )

    # Pages refusals.
    with pytest.raises(Failed, match="missing required 'project'"):
        parse_cloudflare_config(
            {
                "destinations": {
                    "site": [{"provider": "cloudflare-pages", "path": "site"}]
                }
            }
        )
    with pytest.raises(Failed, match="missing required 'path'"):
        parse_cloudflare_config(
            {
                "destinations": {
                    "site": [
                        {
                            "provider": "cloudflare-pages",
                            "options": {"project": "p"},
                        }
                    ]
                }
            }
        )
    with pytest.raises(Failed, match="duplicate Cloudflare Pages target name"):
        parse_cloudflare_config(
            {
                "destinations": {
                    "site": [
                        {
                            "provider": "cloudflare-pages",
                            "path": "s1",
                            "options": {"project": "p"},
                        },
                        {
                            "provider": "cloudflare-pages",
                            "path": "s2",
                            "options": {"project": "p"},
                        },
                    ]
                }
            }
        )

    # Disabled and foreign site targets are ignored cleanly.
    ignored = parse_cloudflare_config(
        {
            "destinations": {
                "site": [
                    {
                        "name": "off",
                        "provider": "cloudflare-workers",
                        "path": "d",
                        "enabled": False,
                        "options": {"script": "s"},
                    },
                    {"name": "gh", "provider": "pages", "path": "site"},
                ]
            }
        }
    )
    assert ignored.workers == () and ignored.pages == ()

    # Valid parsing of both workers and pages targets.
    root = _write_ws(
        tmp_path,
        extra_toml=(
            '\n[cloudflare]\naccount-id = "acct-1"\n\n'
            '[[destinations.site]]\nname = "livery-sh"\npath = "dist"\n'
            'provider = "cloudflare-workers"\n'
            '[destinations.site.options]\nscript = "livery-sh"\n\n'
            '[[destinations.site]]\nname = "livery-docs"\npath = "site"\n'
            'provider = "cloudflare-pages"\n'
            '[destinations.site.options]\nproject = "livery-docs"\nbranch = "main"\n'
        ),
    )
    cfg = parse_cloudflare_config(
        {
            "cloudflare": {"account-id": "acct-1"},
            "destinations": {
                "site": [
                    {
                        "provider": "cloudflare-workers",
                        "path": "dist",
                        "options": {"script": "livery-sh"},
                    },
                    {
                        "provider": "cloudflare-pages",
                        "path": "site",
                        "options": {"project": "livery-docs", "branch": "main"},
                    },
                ]
            },
        }
    )
    assert cfg.enabled is True
    assert cfg.workers == (
        WorkersTarget(
            name="livery-sh",
            script="livery-sh",
            path="dist",
            compatibility_date=DEFAULT_COMPATIBILITY_DATE,
            assets_only=True,
            not_found_handling=DEFAULT_NOT_FOUND_HANDLING,
        ),
    )
    assert cfg.pages == (
        PagesTarget(
            name="livery-docs",
            project="livery-docs",
            path="site",
            branch="main",
        ),
    )
    assert cloudflare_enabled(root) is True


def test_encode_multipart_and_api_malformed_responses() -> None:
    payload, ctype = encode_multipart(
        [("a", b"hello", "", ""), ("b", b"world", "text/plain", "b.txt")]
    )
    assert ctype.startswith("multipart/form-data; boundary=")
    assert b'name="a"' in payload
    assert b'filename="b.txt"' in payload
    assert b"Content-Type: text/plain" in payload

    class _Resp:
        def __init__(self, body: bytes) -> None:
            self.status = 200
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *args: object) -> None:
            del args

    def _client_returning(data: dict[str, Any]) -> CloudflareClient:
        raw = json.dumps(data).encode("utf-8")
        return CloudflareClient("acct", "tok", opener=lambda _r, _t: _Resp(raw))

    with pytest.raises(CloudflareError, match="returned no result"):
        _client_returning(
            {"success": True, "result": None}
        ).create_workers_assets_session("s", {})
    with pytest.raises(CloudflareError, match="returned no jwt"):
        _client_returning(
            {"success": True, "result": {}}
        ).create_workers_assets_session("s", {})
    # Non-list / empty buckets are ignored cleanly.
    jwt, buckets = _client_returning(
        {"success": True, "result": {"jwt": "j1", "buckets": ["skip", []]}}
    ).create_workers_assets_session("s", {})
    assert (jwt, buckets) == ("j1", ())
    jwt2, buckets2 = _client_returning(
        {"success": True, "result": {"jwt": "j2", "buckets": "not-a-list"}}
    ).create_workers_assets_session("s", {})
    assert (jwt2, buckets2) == ("j2", ())

    # Non-dict result on upload / deploy / check-missing returns empty cleanly.
    assert (
        _client_returning(
            {"success": True, "result": None}
        ).upload_workers_assets_batch("jwt", {})
        == ""
    )
    assert (
        _client_returning(
            {"success": True, "result": None}
        ).deploy_workers_script_assets(
            "s", completion_jwt="jwt", compatibility_date="2025-01-01"
        )
        == {}
    )
    with pytest.raises(CloudflareError, match="returned no jwt"):
        _client_returning({"success": True, "result": {}}).get_pages_upload_token("p")
    assert (
        _client_returning({"success": True, "result": None}).check_pages_missing_assets(
            "jwt", ["a"]
        )
        == ()
    )
    assert (
        _client_returning({"success": True, "result": None}).create_pages_deployment(
            "p", {}
        )
        == {}
    )


def test_workers_static_assets_deploy_skips_cached_and_handles_refusals(
    tmp_path: Path,
) -> None:
    target = WorkersTarget(name="web", script="livery-sh", path="dist")
    with pytest.raises(CloudflareError, match="source directory does not exist"):
        collect_static_assets(tmp_path / "missing", target_label="Workers target 'web'")

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    (empty_dir / "subdir").mkdir()
    with pytest.raises(CloudflareError, match="contains no static files"):
        collect_static_assets(empty_dir, target_label="Workers target 'web'")

    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    index_bytes = b"<h1>Hello</h1>"
    css_bytes = b"body { color: black; }"
    (dist / "index.html").write_bytes(index_bytes)
    (dist / "assets" / "app.css").write_bytes(css_bytes)
    cached_hash = hash_asset(css_bytes, ".css")
    new_hash = hash_asset(index_bytes, ".html")

    state = _FakeSitesState(cached_workers_hashes={cached_hash})
    with _fake_sites_server(state) as base_url:
        client = CloudflareClient(state.account_id, state.token, base_url=base_url)

        # Refusal: assets-only = false is refused.
        non_assets = WorkersTarget(
            name="web", script="livery-sh", path="dist", assets_only=False
        )
        with pytest.raises(CloudflareError, match="assets-only = false"):
            deploy_workers_assets(client, dist, non_assets)

        # Dry run skips upload and script PUT.
        dry = deploy_workers_assets(client, dist, target, dry_run=True)
        assert dry.dry_run is True
        assert dry.total_files == 2
        assert dry.planned_uploads == 1
        assert dry.skipped_files == 1
        assert dry.uploaded_files == 0
        assert not state.workers_uploaded_batches
        assert not state.workers_deployed_payloads

        # Server returning an unknown hash refuses cleanly.
        state.inject_unknown_hash = "deadbeef" * 4
        with pytest.raises(CloudflareError, match="unknown asset hash"):
            deploy_workers_assets(client, dist, target)
        state.inject_unknown_hash = ""

        # Real deploy skips cached app.css, uploads only index.html (base64),
        # and activates script with completion JWT.
        res = deploy_workers_assets(client, dist, target)
        assert res.dry_run is False
        assert res.total_files == 2
        assert res.uploaded_files == 1
        assert res.skipped_files == 1
        assert res.batches == 1
        assert len(state.workers_uploaded_batches) == 1
        assert base64.b64encode(index_bytes) in state.workers_uploaded_batches[0]
        assert new_hash.encode("ascii") in state.workers_uploaded_batches[0]
        assert cached_hash.encode("ascii") not in state.workers_uploaded_batches[0]
        assert len(state.workers_deployed_payloads) == 1
        assert (
            state.workers_completion_jwt.encode("ascii")
            in state.workers_deployed_payloads[0]
        )

        # Intermediate batch with empty jwt keeps prior jwt cleanly.
        state.omit_completion_jwt = True
        res2 = deploy_workers_assets(client, dist, target)
        assert res2.uploaded_files == 1
        assert (
            state.workers_upload_jwt.encode("ascii")
            in state.workers_deployed_payloads[-1]
        )

        # ES module _worker.js + static assets (assets-only = false): excludes
        # _worker.js from public static assets manifest, preserves secret_text
        # bindings, binds ASSETS, and uploads _worker.js as main_module.
        state.omit_completion_jwt = False
        worker_src = (
            b"export default { fetch(req, env) { return env.ASSETS.fetch(req); } };\n"
        )
        (dist / "_worker.js").write_bytes(worker_src)
        res3 = deploy_workers_assets(client, dist, non_assets)
        assert res3.total_files == 2
        deployed_body = state.workers_deployed_payloads[-1]
        assert b'"main_module": "_worker.js"' in deployed_body
        assert b'"keep_bindings": ["secret_text", "plain_text"]' in deployed_body
        assert b'"run_worker_first": ["/api/*"]' in deployed_body
        assert b'filename="_worker.js"' in deployed_body
        assert worker_src in deployed_body


def test_pages_direct_upload_skips_cached_and_sends_special_files(
    tmp_path: Path,
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    index_bytes = b"<html>Docs</html>"
    logo_bytes = b"<svg/>"
    (site / "index.html").write_bytes(index_bytes)
    (site / "logo.svg").write_bytes(logo_bytes)
    (site / "_headers").write_text("/*\n  X-Frame-Options: DENY\n", "utf-8")
    (site / "_redirects").write_text("/old /new 301\n", "utf-8")

    cached_hash = hash_asset(logo_bytes, ".svg")
    new_hash = hash_asset(index_bytes, ".html")
    target = PagesTarget(name="docs", project="livery-docs", path="site", branch="main")
    state = _FakeSitesState(cached_pages_hashes={cached_hash})
    with _fake_sites_server(state) as base_url:
        client = CloudflareClient(state.account_id, state.token, base_url=base_url)

        # Dry run checks missing hashes without uploading or creating deployment.
        dry = deploy_pages_directory(client, site, target, dry_run=True)
        assert dry.dry_run is True
        assert dry.total_files == 2
        assert dry.planned_uploads == 1
        assert dry.skipped_files == 1
        assert not state.pages_uploaded_items
        assert not state.pages_deployments

        # Real deploy uploads only index.html, upserts all hashes, and sends
        # manifest + branch + _headers + _redirects in multipart deployment.
        res = deploy_pages_directory(client, site, target)
        assert res.dry_run is False
        assert res.total_files == 2
        assert res.uploaded_files == 1
        assert res.skipped_files == 1
        assert res.deployment_id == "dep-999"
        assert res.deployment_url == "https://dep-999.demo.pages.dev"
        assert len(state.pages_uploaded_items) == 1
        assert state.pages_uploaded_items[0]["key"] == new_hash
        assert state.pages_uploaded_items[0]["base64"] is True
        assert set(state.pages_upserted_hashes[0]) == {cached_hash, new_hash}
        dep_body = state.pages_deployments[0]
        assert b'name="manifest"' in dep_body
        assert b'name="branch"' in dep_body
        assert b"main" in dep_body
        assert b'name="_headers"' in dep_body
        assert b'name="_redirects"' in dep_body


def test_entry_dispatch_and_tasks_for_workers_and_pages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.footman import _registry as registry

    empty_root = _write_ws(tmp_path / "empty")
    assert entry_mod.deploy_workers_targets(empty_root, environ={}) == ()
    assert "no cloudflare-workers targets" in capsys.readouterr().out
    assert entry_mod.deploy_pages_targets(empty_root, environ={}) == ()
    assert "no cloudflare-pages targets" in capsys.readouterr().out
    assert entry_mod.deploy_all_targets(empty_root, environ={}) == ((), (), ())
    assert "no targets configured" in capsys.readouterr().out
    with pytest.raises(Failed, match="unknown Cloudflare destination kind"):
        entry_mod.deploy_all_targets(empty_root, kind="bogus", environ={})

    root = _write_ws(
        tmp_path / "full",
        extra_toml=(
            '\n[cloudflare]\naccount-id = "acct-123"\n\n'
            '[[destinations.site]]\nname = "web"\npath = "web-dist"\n'
            'provider = "cloudflare-workers"\n'
            '[destinations.site.options]\nscript = "livery-sh"\n\n'
            '[[destinations.site]]\nname = "docs"\npath = "docs-dist"\n'
            'provider = "cloudflare-pages"\n'
            '[destinations.site.options]\nproject = "livery-docs"\nbranch = "main"\n'
        ),
    )
    (root / "web-dist").mkdir()
    (root / "web-dist" / "index.html").write_text("<h1>Web</h1>", "utf-8")
    (root / "docs-dist").mkdir()
    (root / "docs-dist" / "index.html").write_text("<h1>Docs</h1>", "utf-8")

    state = _FakeSitesState()
    with _fake_sites_server(state) as base_url:
        monkeypatch.setenv("CLOUDFLARE_API_TOKEN", state.token)

        # Dry run across all configured targets via CLI.
        assert (
            entry_mod.main(["--root", str(root), "--dry-run", "--api-base", base_url])
            == 0
        )
        out = capsys.readouterr().out
        assert "workers web (livery-sh): dry-run" in out
        assert "pages docs (livery-docs@main): dry-run" in out

        # Kind-filtered CLI invocations + single-target selection + unknown target.
        assert (
            entry_mod.main(
                [
                    "--root",
                    str(root),
                    "--kind",
                    "workers",
                    "--target",
                    "web",
                    "--api-base",
                    base_url,
                ]
            )
            == 0
        )
        assert "workers web (livery-sh): uploaded 1" in capsys.readouterr().out

        assert (
            entry_mod.main(
                [
                    "--root",
                    str(root),
                    "--kind",
                    "pages",
                    "--target",
                    "docs",
                    "--api-base",
                    base_url,
                ]
            )
            == 0
        )
        assert "https://dep-999.demo.pages.dev" in capsys.readouterr().out

        assert (
            entry_mod.main(
                ["--root", str(root), "--target", "nope", "--api-base", base_url]
            )
            == 1
        )
        assert "unknown Cloudflare target 'nope'" in capsys.readouterr().err

        # Error paths inside deploy_workers_targets & deploy_pages_targets.
        bad_root = _write_ws(
            tmp_path / "bad-dirs",
            extra_toml=(
                '\n[cloudflare]\naccount-id = "acct-123"\n\n'
                '[[destinations.site]]\nname = "s"\npath = "nope"\n'
                'provider = "cloudflare-workers"\n'
                '[destinations.site.options]\nscript = "s"\n\n'
                '[[destinations.site]]\nname = "p"\npath = "nope"\n'
                'provider = "cloudflare-pages"\n'
                '[destinations.site.options]\nproject = "p"\n'
            ),
        )
        assert (
            entry_mod.main(
                ["--root", str(bad_root), "--kind", "workers", "--api-base", base_url]
            )
            == 1
        )
        assert "does not exist" in capsys.readouterr().err
        assert (
            entry_mod.main(
                ["--root", str(bad_root), "--kind", "pages", "--api-base", base_url]
            )
            == 1
        )
        assert "does not exist" in capsys.readouterr().err

        # Also exercise --kind r2 branch directly (empty r2 list).
        assert (
            entry_mod.main(
                ["--root", str(root), "--kind", "r2", "--api-base", base_url]
            )
            == 0
        )
        assert "no cloudflare-r2 targets" in capsys.readouterr().out

        # Full all-target real deploy via CLI + deploy_destination for workers/pages.
        assert entry_mod.main(["--root", str(root), "--api-base", base_url]) == 0
        out = capsys.readouterr().out
        assert "workers web (livery-sh):" in out
        assert "pages docs (livery-docs@main):" in out

        from livery.workshop._destinations import resolve_destinations
        from livery.workshop_sdk import DeployTarget

        by_name = {item.name: item for item in resolve_destinations(root)}
        dw = entry_mod.deploy_destination(
            DeployTarget(
                name=by_name["web"].name,
                provider=by_name["web"].effective_provider,
                path=by_name["web"].path,
            ),
            root=root,
            api_base=base_url,
            dry_run=True,
        )
        assert dw.url == "worker:livery-sh"
        dp = entry_mod.deploy_destination(
            DeployTarget(
                name=by_name["docs"].name,
                provider=by_name["docs"].effective_provider,
                path=by_name["docs"].path,
            ),
            root=root,
            api_base=base_url,
            dry_run=True,
        )
        assert dp.message == "destination=pages:livery-docs"

    # Tasks: status prints workers & pages; workers.deploy & pages.deploy delegate.
    with registry.capture():
        from livery.extensions.cloudflare import _tasks as tasks_mod

        monkeypatch.setattr(tasks_mod, "workspace_root", lambda: None)
        with pytest.raises(Failed, match="no workspace"):
            tasks_mod.cloudflare_workers_deploy()
        with pytest.raises(Failed, match="no workspace"):
            tasks_mod.cloudflare_pages_deploy()

        monkeypatch.setattr(tasks_mod, "workspace_root", lambda: root)
        tasks_mod.cloudflare_status()
        out = capsys.readouterr().out
        assert "workers targets: 1" in out
        assert "web: web-dist -> worker:livery-sh" in out
        assert "pages targets:   1" in out
        assert "docs: docs-dist -> pages:livery-docs@main" in out

        w_calls: list[tuple[Path, str, bool]] = []
        p_calls: list[tuple[Path, str, bool]] = []

        def _fake_w(
            r: Path, *, target_name: str = "", dry_run: bool = False
        ) -> tuple[()]:
            w_calls.append((r, target_name, dry_run))
            return ()

        def _fake_p(
            r: Path, *, target_name: str = "", dry_run: bool = False
        ) -> tuple[()]:
            p_calls.append((r, target_name, dry_run))
            return ()

        from livery.footman import Context, use_context

        monkeypatch.setattr(tasks_mod, "deploy_workers_targets", _fake_w)
        monkeypatch.setattr(tasks_mod, "deploy_pages_targets", _fake_p)
        with use_context(Context(dry_run=True)):
            tasks_mod.cloudflare_workers_deploy(target="web")
        tasks_mod.cloudflare_pages_deploy(target="docs")
        assert w_calls == [(root, "web", True)]
        assert p_calls == [(root, "docs", False)]


def test_per_service_token_fallback_ladder_and_ci_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Service-scoped tokens take precedence over CLOUDFLARE_API_TOKEN fallback."""
    import yaml

    from livery.extensions.cloudflare import (
        PAGES_TOKEN_ENV,
        R2_TOKEN_ENV,
        TOKEN_ENV,
        WORKERS_TOKEN_ENV,
        resolve_token,
        token_env_candidates,
    )
    from livery.footman import _registry as registry
    from livery.workshop._ci_generate import generate
    from livery.workshop._credentials import all_credentials
    from livery.workshop._extensions import mount_extensions

    # Candidate ordering and deduplication.
    assert token_env_candidates("r2") == (R2_TOKEN_ENV, TOKEN_ENV)
    assert token_env_candidates("workers") == (WORKERS_TOKEN_ENV, TOKEN_ENV)
    assert token_env_candidates("pages") == (PAGES_TOKEN_ENV, TOKEN_ENV)
    assert token_env_candidates("r2", token_env="TOOLS_R2_TOKEN") == (
        "TOOLS_R2_TOKEN",
        R2_TOKEN_ENV,
        TOKEN_ENV,
    )
    assert token_env_candidates("r2", token_env=R2_TOKEN_ENV) == (
        R2_TOKEN_ENV,
        TOKEN_ENV,
    )

    # Precedence: custom token-env > service token > umbrella fallback > empty.
    env_all = {
        "TOOLS_R2_TOKEN": "tok-custom",
        R2_TOKEN_ENV: "tok-r2",
        TOKEN_ENV: "tok-umbrella",
    }
    assert resolve_token("r2", environ=env_all, token_env="TOOLS_R2_TOKEN") == (
        "tok-custom",
        "TOOLS_R2_TOKEN",
    )
    assert resolve_token("r2", environ=env_all) == ("tok-r2", R2_TOKEN_ENV)
    assert resolve_token("pages", environ=env_all) == ("tok-umbrella", TOKEN_ENV)
    assert resolve_token("pages", environ={}) == ("", "")

    # Missing account_id still fails cleanly when a scoped token IS set.
    no_acct_root = _write_ws(
        tmp_path / "no-acct",
        extra_toml=(
            '\n[[destinations.site]]\nname = "s"\npath = "dist"\n'
            'provider = "cloudflare-workers"\n'
            '[destinations.site.options]\nscript = "s"\n'
        ),
    )
    (no_acct_root / "dist").mkdir()
    (no_acct_root / "dist" / "index.html").write_text("hi", "utf-8")
    with pytest.raises(Failed, match="account_id is required"):
        entry_mod.deploy_workers_targets(
            no_acct_root, environ={WORKERS_TOKEN_ENV: "tok-w"}
        )

    # Scoped token works in live fake deploy WITHOUT CLOUDFLARE_API_TOKEN set!
    root = _write_ws(
        tmp_path / "scoped",
        extra_toml=(
            '\n[cloudflare]\naccount-id = "acct-123"\n\n'
            '[[destinations.site]]\nname = "web"\npath = "web"\n'
            'provider = "cloudflare-workers"\n'
            '[destinations.site.options]\nscript = "livery-sh"\n\n'
            '[[destinations.site]]\nname = "docs"\npath = "docs"\n'
            'provider = "cloudflare-pages"\n'
            '[destinations.site.options]\nproject = "livery-docs"\n'
            'token-env = "CUSTOM_PAGES_TOKEN"\n'
        ),
    )
    (root / "web").mkdir()
    (root / "web" / "index.html").write_text("<h1>W</h1>", "utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "index.html").write_text("<h1>D</h1>", "utf-8")

    state = _FakeSitesState(token="tok-scoped-only")
    with _fake_sites_server(state) as base_url:
        monkeypatch.delenv(TOKEN_ENV, raising=False)
        monkeypatch.delenv(R2_TOKEN_ENV, raising=False)
        monkeypatch.delenv(WORKERS_TOKEN_ENV, raising=False)
        monkeypatch.delenv(PAGES_TOKEN_ENV, raising=False)

        # Missing scoped & umbrella token names full ladder in refusal.
        with pytest.raises(
            Failed,
            match=(
                r"set CUSTOM_PAGES_TOKEN or CLOUDFLARE_PAGES_TOKEN"
                r" or CLOUDFLARE_API_TOKEN"
            ),
        ):
            entry_mod.deploy_pages_targets(root, api_base=base_url)

        # Workers uses CLOUDFLARE_WORKERS_TOKEN; Pages uses CUSTOM_PAGES_TOKEN.
        res_w = entry_mod.deploy_workers_targets(
            root,
            environ={WORKERS_TOKEN_ENV: state.token},
            api_base=base_url,
        )
        assert len(res_w) == 1 and res_w[0].uploaded_files == 1
        res_p = entry_mod.deploy_pages_targets(
            root,
            environ={"CUSTOM_PAGES_TOKEN": state.token},
            api_base=base_url,
        )
        assert len(res_p) == 1 and res_p[0].uploaded_files == 1

    # CI generation wires all 4 scoped + umbrella credentials into the isolated job.
    with registry.capture():
        mount_extensions(root)
    creds = {c.name: c for c in all_credentials(root)}
    assert {
        "cloudflare",
        "cloudflare-r2",
        "cloudflare-workers",
        "cloudflare-pages",
    } <= set(creds)
    assert creds["cloudflare-r2"].optional is True
    assert creds["cloudflare-workers"].optional is True
    assert creds["cloudflare-pages"].optional is True
    rendered = generate(root)
    web_wf = yaml.safe_load(rendered[".github/workflows/deploy-web.yml"])
    web_job = web_wf["jobs"]["publish"]
    w_step = next(
        step
        for step in web_job["steps"]
        if "livery.extensions.cloudflare._entry" in str(step.get("run", ""))
    )
    assert "livery.extensions.cloudflare._entry" in w_step["run"]
    assert (
        web_job["env"]["CLOUDFLARE_WORKERS_TOKEN"]
        == "${{ secrets.CLOUDFLARE_WORKERS_TOKEN }}"
    )
    assert (
        web_job["env"]["CLOUDFLARE_API_TOKEN"] == "${{ secrets.CLOUDFLARE_API_TOKEN }}"
    )
    assert "CLOUDFLARE_R2_TOKEN" not in web_job["env"]

    docs_wf = yaml.safe_load(rendered[".github/workflows/deploy-docs.yml"])
    docs_job = docs_wf["jobs"]["publish"]
    p_step = next(
        step
        for step in docs_job["steps"]
        if "livery.extensions.cloudflare._entry" in str(step.get("run", ""))
    )
    assert "livery.extensions.cloudflare._entry" in p_step["run"]
    assert (
        docs_job["env"]["CLOUDFLARE_PAGES_TOKEN"]
        == "${{ secrets.CLOUDFLARE_PAGES_TOKEN }}"
    )
    assert (
        docs_job["env"]["CLOUDFLARE_API_TOKEN"] == "${{ secrets.CLOUDFLARE_API_TOKEN }}"
    )
    assert "CLOUDFLARE_WORKERS_TOKEN" not in docs_job["env"]

    # fm cloudflare.status distinguishes direct token vs fallback vs unset.
    with registry.capture():
        from livery.extensions.cloudflare import _tasks as tasks_mod

        monkeypatch.setattr(tasks_mod, "workspace_root", lambda: root)
        monkeypatch.setenv(R2_TOKEN_ENV, "secret-r2")
        monkeypatch.setenv(TOKEN_ENV, "secret-api")
        monkeypatch.delenv(WORKERS_TOKEN_ENV, raising=False)
        monkeypatch.delenv(PAGES_TOKEN_ENV, raising=False)
        tasks_mod.cloudflare_status()
        out = capsys.readouterr().out
        assert "r2 token:      CLOUDFLARE_R2_TOKEN (set)" in out
        assert "workers token: CLOUDFLARE_API_TOKEN (fallback)" in out
        assert "pages token:   CLOUDFLARE_API_TOKEN (fallback)" in out
        assert "secret-r2" not in out and "secret-api" not in out
