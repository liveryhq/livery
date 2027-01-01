"""Tests for the Cloudflare destination extension: refusals, R2 sync, CI, and CLI."""

from __future__ import annotations

import http.client
import http.server
import io
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml

import livery.extensions.cloudflare as cf_pkg
from livery.extensions.cloudflare import (
    DEFAULT_CACHE_IMMUTABLE,
    DEFAULT_CACHE_MUTABLE,
    DEFAULT_ENVIRONMENT,
    DEFAULT_R2_WORKERS,
    CloudflareClient,
    CloudflareConfig,
    CloudflareError,
    R2Object,
    R2Target,
    cloudflare_enabled,
    guess_content_type,
    parse_cloudflare_config,
    plan_r2_sync,
    read_cloudflare_config,
    sync_r2_directory,
)
from livery.extensions.cloudflare import _entry as entry_mod
from livery.footman import Failed
from livery.workshop._ci_generate import generate
from livery.workshop._credentials import all_credentials
from livery.workshop.testing import CLAUSES, Clause, Subject


def _mount(root: Path) -> None:
    """Mount *root*'s extensions under an isolated footman registry capture."""
    from livery.footman import _registry as registry
    from livery.workshop._extensions import mount_extensions

    with registry.capture():
        mount_extensions(root)


def _write_workspace(
    tmp_path: Path,
    *,
    extra_toml: str = "",
    extensions: tuple[str, ...] = ("cloudflare",),
) -> Path:
    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    ext_list = ", ".join(f'"{name}"' for name in extensions)
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        f"extensions = [{ext_list}]\n\n"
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
class _FakeR2State:
    """In-memory Cloudflare R2 REST v4 fake served over localhost."""

    account_id: str = "acct-123"
    token: str = "cf-secret-token-xyz"
    objects: dict[str, tuple[bytes, str, str]] = field(default_factory=dict)
    ops: list[tuple[str, str, dict[str, str]]] = field(default_factory=list)
    fail_on_put_key: str = ""
    page_size: int = 1000
    lock: threading.Lock = field(default_factory=threading.Lock)


@contextmanager
def _fake_r2_server(state: _FakeR2State, *, keep_alive: bool = False) -> Iterator[str]:
    """Start a local HTTP server emulating Cloudflare's R2 v4 REST endpoints."""

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1" if keep_alive else "HTTP/1.0"

        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization", "")
            if auth != f"Bearer {state.token}":
                self._send_json(
                    401,
                    {
                        "success": False,
                        "errors": [{"code": 10000, "message": "Authentication error"}],
                    },
                )
                return False
            return True

        def do_GET(self) -> None:
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            params = urllib.parse.parse_qs(parsed.query)
            prefix = params.get("prefix", [""])[0]
            cursor = int(params.get("cursor", ["0"])[0] or "0")
            with state.lock:
                keys = sorted(k for k in state.objects if k.startswith(prefix))
                batch = keys[cursor : cursor + state.page_size]
                next_idx = cursor + len(batch)
                truncated = next_idx < len(keys)
                state.ops.append(("GET", parsed.path, {"prefix": prefix}))
                result_items = [
                    {
                        "key": k,
                        "etag": f"etag-{k}",
                        "size": len(state.objects[k][0]),
                    }
                    for k in batch
                ]
            self._send_json(
                200,
                {
                    "success": True,
                    "errors": [],
                    "result": result_items,
                    "result_info": {
                        "is_truncated": truncated,
                        "cursor": str(next_idx) if truncated else "",
                    },
                },
            )

        def do_PUT(self) -> None:
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            prefix = f"/accounts/{state.account_id}/r2/buckets/"
            rest = parsed.path.removeprefix(prefix)
            _bucket, _, key_part = rest.partition("/objects/")
            key = urllib.parse.unquote(key_part)
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            ctype = self.headers.get("Content-Type", "")
            cc = self.headers.get("Cache-Control", "")
            with state.lock:
                state.ops.append(
                    ("PUT", key, {"content-type": ctype, "cache-control": cc})
                )
                should_fail = bool(
                    state.fail_on_put_key and key == state.fail_on_put_key
                )
                if not should_fail:
                    state.objects[key] = (body, ctype, cc)
            if should_fail:
                self._send_json(
                    500,
                    {
                        "success": False,
                        "errors": [{"code": 5000, "message": "simulated write error"}],
                    },
                )
                return
            self._send_json(
                200, {"success": True, "errors": [], "result": {"key": key}}
            )

        def do_DELETE(self) -> None:
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            prefix = f"/accounts/{state.account_id}/r2/buckets/"
            rest = parsed.path.removeprefix(prefix)
            _bucket, _, key_part = rest.partition("/objects/")
            key = urllib.parse.unquote(key_part)
            with state.lock:
                state.ops.append(("DELETE", key, {}))
                state.objects.pop(key, None)
            self._send_json(200, {"success": True, "errors": [], "result": None})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda clause: clause.name)
def test_cloudflare_extension_conformance(clause: Clause, tmp_path: Path) -> None:
    root = _write_workspace(tmp_path / "conf")
    _mount(root)
    subject = Subject("livery.extensions.cloudflare", steps=())
    assert clause.judge(subject) == []


def test_public_surface_and_lazy_getattr() -> None:
    for name in cf_pkg.__all__:
        assert hasattr(cf_pkg, name), name
    with pytest.raises(AttributeError, match="no_such_attr"):
        cf_pkg.no_such_attr  # noqa: B018


def test_contract_refusals_and_parsing(tmp_path: Path) -> None:
    # Removed [[cloudflare.*]] tables still fail unknown-key contract validation.
    removed_root = _write_workspace(
        tmp_path / "removed",
        extra_toml='\n[[cloudflare.r2]]\nbucket = "b"\npath = "d"\n',
    )
    with pytest.raises(Failed, match="r2"):
        read_cloudflare_config(removed_root)

    # Refusals on [[destinations.bucket]].
    with pytest.raises(Failed, match="expected an array of tables"):
        parse_cloudflare_config({"destinations": {"bucket": "bad"}})
    with pytest.raises(Failed, match="expected a table"):
        parse_cloudflare_config({"destinations": {"bucket": ["bad"]}})
    with pytest.raises(Failed, match="expected a table"):
        parse_cloudflare_config(
            {
                "destinations": {
                    "bucket": [{"provider": "cloudflare-r2", "options": "bad"}]
                }
            }
        )
    with pytest.raises(Failed, match="missing required 'bucket'"):
        parse_cloudflare_config(
            {"destinations": {"bucket": [{"provider": "cloudflare-r2", "path": "d"}]}}
        )
    with pytest.raises(Failed, match="missing required 'path'"):
        parse_cloudflare_config(
            {
                "destinations": {
                    "bucket": [
                        {"provider": "cloudflare-r2", "options": {"bucket": "b"}}
                    ]
                }
            }
        )
    with pytest.raises(Failed, match="duplicate Cloudflare R2 target name"):
        parse_cloudflare_config(
            {
                "destinations": {
                    "bucket": [
                        {
                            "provider": "cloudflare-r2",
                            "path": "d1",
                            "options": {"bucket": "b"},
                        },
                        {
                            "provider": "cloudflare-r2",
                            "path": "d2",
                            "options": {"bucket": "b"},
                        },
                    ]
                }
            }
        )
    with pytest.raises(Failed, match="must not start with '/'"):
        parse_cloudflare_config(
            {
                "destinations": {
                    "bucket": [
                        {
                            "provider": "cloudflare-r2",
                            "path": "d",
                            "prefix": "/bad",
                            "options": {"bucket": "b"},
                        }
                    ]
                }
            }
        )
    with pytest.raises(Failed, match=r"must not contain '\.' or '\.\.'"):
        parse_cloudflare_config(
            {
                "destinations": {
                    "bucket": [
                        {
                            "provider": "cloudflare-r2",
                            "path": "d",
                            "prefix": "a/../b",
                            "options": {"bucket": "b"},
                        }
                    ]
                }
            }
        )
    with pytest.raises(Failed, match="path entry cannot be empty"):
        parse_cloudflare_config(
            {
                "destinations": {
                    "bucket": [
                        {
                            "provider": "cloudflare-r2",
                            "path": "d",
                            "last": ["/"],
                            "options": {"bucket": "b"},
                        }
                    ]
                }
            }
        )
    with pytest.raises(Failed, match="expected a list of strings"):
        parse_cloudflare_config(
            {
                "destinations": {
                    "bucket": [
                        {
                            "provider": "cloudflare-r2",
                            "path": "d",
                            "immutable": "x",
                            "options": {"bucket": "b"},
                        }
                    ]
                }
            }
        )
    with pytest.raises(Failed, match="non-empty string"):
        parse_cloudflare_config(
            {
                "destinations": {
                    "bucket": [
                        {
                            "provider": "cloudflare-r2",
                            "path": "d",
                            "immutable": [" "],
                            "options": {"bucket": "b"},
                        }
                    ]
                }
            }
        )
    with pytest.raises(Failed, match="expected a boolean"):
        parse_cloudflare_config(
            {
                "destinations": {
                    "bucket": [
                        {
                            "provider": "cloudflare-r2",
                            "path": "d",
                            "delete-stale": "yes",
                            "options": {"bucket": "b"},
                        }
                    ]
                }
            }
        )
    with pytest.raises(Failed, match="expected a boolean"):
        parse_cloudflare_config(
            {
                "destinations": {
                    "bucket": [
                        {
                            "provider": "cloudflare-r2",
                            "path": "d",
                            "allow-root-delete": "yes",
                            "options": {"bucket": "b"},
                        }
                    ]
                }
            }
        )
    with pytest.raises(
        Failed,
        match=(
            "refusing delete-stale = true with empty prefix without allow-root-delete"
        ),
    ):
        parse_cloudflare_config(
            {
                "destinations": {
                    "bucket": [
                        {
                            "provider": "cloudflare-r2",
                            "path": "d",
                            "delete-stale": True,
                            "options": {"bucket": "b"},
                        }
                    ]
                }
            }
        )
    opted_in_root = parse_cloudflare_config(
        {
            "destinations": {
                "bucket": [
                    {
                        "provider": "cloudflare-r2",
                        "path": "d",
                        "delete-stale": True,
                        "allow-root-delete": True,
                        "exclude": ["drafts/", "*.tmp"],
                        "options": {"bucket": "b"},
                    }
                ]
            }
        }
    )
    assert opted_in_root.r2[0].allow_root_delete is True
    assert opted_in_root.r2[0].exclude == ("drafts/", "*.tmp")

    # Disabled and foreign-provider targets are skipped cleanly.
    skipped_cfg = parse_cloudflare_config(
        {
            "destinations": {
                "bucket": [
                    {
                        "name": "off",
                        "provider": "cloudflare-r2",
                        "path": "d",
                        "enabled": False,
                        "options": {"bucket": "b"},
                    },
                    {"name": "other", "provider": "other-bucket", "path": "d"},
                ]
            }
        }
    )
    assert skipped_cfg.r2 == ()

    # Defaults, env account-id fallback, and explicit enabled toggles.
    empty = parse_cloudflare_config({}, environ={"CLOUDFLARE_ACCOUNT_ID": "env-acct"})
    assert empty == CloudflareConfig(
        enabled=False,
        account_id="env-acct",
        environment=DEFAULT_ENVIRONMENT,
        r2=(),
    )
    explicit_on = parse_cloudflare_config({"cloudflare": {"enabled": True}}, environ={})
    assert explicit_on.enabled is True

    root = _write_workspace(
        tmp_path / "cfg",
        extra_toml=(
            '\n[cloudflare]\naccount-id = "acct-1"\nenvironment = "cf-prod"\n\n'
            '[[destinations.bucket]]\nname = "index"\npath = "dist"\n'
            'provider = "cloudflare-r2"\nprefix = "v1/"\n'
            'immutable = ["objects/*"]\nlast = ["keys.json", "pointer.json"]\n'
            "delete-stale = true\n[destinations.bucket.options]\n"
            'bucket = "tools-livery-sh"\n'
        ),
    )
    _mount(root)
    cfg = read_cloudflare_config(root)
    assert cfg.enabled is True
    assert cfg.account_id == "acct-1"
    assert cfg.environment == "cf-prod"
    assert cfg.r2 == (
        R2Target(
            name="index",
            bucket="tools-livery-sh",
            path="dist",
            prefix="v1",
            immutable=("objects/*",),
            last=("keys.json", "pointer.json"),
            cache_immutable=DEFAULT_CACHE_IMMUTABLE,
            cache_mutable=DEFAULT_CACHE_MUTABLE,
            delete_stale=True,
            environment="cf-prod",
        ),
    )
    assert cloudflare_enabled(root) is True

    off_root = _write_workspace(
        tmp_path / "cfg-off",
        extra_toml=(
            "\n[cloudflare]\nenabled = false\n\n"
            '[[destinations.bucket]]\nname = "idx"\npath = "dist"\n'
            'provider = "cloudflare-r2"\n[destinations.bucket.options]\nbucket = "b"\n'
        ),
    )
    assert cloudflare_enabled(off_root) is False


def test_ci_generation_and_credentials_registration(tmp_path: Path) -> None:
    from livery.workshop import _triggers

    root = _write_workspace(
        tmp_path / "ci-on",
        extra_toml=(
            '\n[cloudflare]\naccount-id = "acct-1"\n\n'
            '[[destinations.bucket]]\nname = "idx"\npath = "dist"\n'
            'provider = "cloudflare-r2"\n'
            '[destinations.bucket.options]\nbucket = "tools-livery-sh"\n'
        ),
    )
    _mount(root)

    creds = {c.name: c for c in all_credentials(root)}
    assert "cloudflare" in creds
    cf_cred = creds["cloudflare"]
    assert cf_cred.owner == "cloudflare"
    assert cf_cred.access == "write"
    assert cf_cred.reads_as == "CLOUDFLARE_API_TOKEN"
    assert cf_cred.secret == "CLOUDFLARE_API_TOKEN"

    rendered = generate(root)
    ci = yaml.safe_load(rendered[".github/workflows/ci.yml"])
    assert "deploy-cloudflare-r2" not in ci["jobs"]
    deploy_wf = yaml.safe_load(rendered[".github/workflows/deploy-idx.yml"])
    assert deploy_wf["concurrency"] == {
        "group": "deploy-idx",
        "cancel-in-progress": False,
    }
    cf_job = deploy_wf["jobs"]["publish"]
    assert cf_job["environment"] == "cloudflare"
    run_step = next(
        step
        for step in cf_job["steps"]
        if "livery.extensions.cloudflare._entry" in str(step.get("run", ""))
    )
    assert "python -I" in run_step["run"]
    assert "--target=idx" in run_step["run"]
    assert cf_job["env"]["CLOUDFLARE_R2_TOKEN"] == "${{ secrets.CLOUDFLARE_R2_TOKEN }}"
    assert (
        cf_job["env"]["CLOUDFLARE_API_TOKEN"] == "${{ secrets.CLOUDFLARE_API_TOKEN }}"
    )
    assert cf_job["env"]["CLOUDFLARE_ACCOUNT_ID"] == "${{ vars.CLOUDFLARE_ACCOUNT_ID }}"

    # Unlisted extension emits zero cloudflare workflow and zero cloudflare credential.
    saved = _triggers.snapshot()
    try:
        _triggers.restore(_triggers.snapshot(initial=True))
        plain = _write_workspace(tmp_path / "ci-off", extensions=())
        _mount(plain)
        plain_files = generate(plain)
        plain_creds = {c.name for c in all_credentials(plain)}
    finally:
        _triggers.restore(saved)
    assert ".github/workflows/deploy-idx.yml" not in plain_files
    assert "cloudflare" not in plain_creds


def test_api_client_refusals_redaction_and_edge_cases() -> None:
    with pytest.raises(CloudflareError, match="account_id is required"):
        CloudflareClient("", "tok")
    with pytest.raises(CloudflareError, match="API token is required"):
        CloudflareClient("acct", "   ")

    secret = "super-secret-bearer-999"

    class _Resp:
        def __init__(self, body: bytes, status: int = 200) -> None:
            self.status = status
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *args: object) -> None:
            del args

    # Plain-text HTTP error echoing the token is redacted cleanly.
    def _echo_http_error(req: urllib.request.Request, timeout: float) -> Any:
        del timeout
        raise urllib.error.HTTPError(
            req.full_url,
            403,
            f"Forbidden for {secret}",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(f"bad token {secret}".encode()),
        )

    client = CloudflareClient("acct", secret, opener=_echo_http_error)
    with pytest.raises(CloudflareError) as exc_info:
        client.list_r2_objects("b")
    assert secret not in str(exc_info.value)
    assert "<redacted>" in str(exc_info.value)
    assert "HTTP 403" in str(exc_info.value)

    # A 502 and a network error are retried, so both take a recorded sleep.
    waits: list[float] = []

    # Empty HTTP error body falls back to reason; JSON error formats message/raw.
    def _empty_http_error(req: urllib.request.Request, timeout: float) -> Any:
        del timeout
        raise urllib.error.HTTPError(
            req.full_url,
            502,
            "Bad Gateway",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b""),
        )

    with pytest.raises(CloudflareError, match="Bad Gateway"):
        CloudflareClient(
            "acct", secret, opener=_empty_http_error, sleep=waits.append
        ).delete_r2_object("b", "k")

    # Network error redacts token.
    def _net_error(req: urllib.request.Request, timeout: float) -> Any:
        del req, timeout
        raise urllib.error.URLError(f"failed with {secret}")

    with pytest.raises(CloudflareError) as net_exc:
        CloudflareClient(
            "acct", secret, opener=_net_error, sleep=waits.append
        ).list_r2_objects("b")
    assert waits
    assert secret not in str(net_exc.value)
    assert "<redacted>" in str(net_exc.value)

    # Invalid JSON, non-dict JSON, success=false JSON, empty body, dict-shaped list.
    with pytest.raises(CloudflareError, match="invalid JSON"):
        CloudflareClient(
            "acct", secret, opener=lambda _r, _t: _Resp(b"{not-json")
        ).list_r2_objects("b")

    with pytest.raises(CloudflareError, match="unexpected JSON payload"):
        CloudflareClient(
            "acct", secret, opener=lambda _r, _t: _Resp(b"[]")
        ).list_r2_objects("b")

    with pytest.raises(CloudflareError, match=r"boom; \[\{'x': 1\}\]|boom"):
        CloudflareClient(
            "acct",
            secret,
            opener=lambda _r, _t: _Resp(
                json.dumps(
                    {
                        "success": False,
                        "errors": [
                            {"message": "boom"},
                            {"x": 1},
                            "raw-err",
                        ],
                    }
                ).encode()
            ),
        ).list_r2_objects("b")

    # Empty body succeeds (e.g. 204 DELETE).
    CloudflareClient("acct", secret, opener=lambda _r, _t: _Resp(b"")).delete_r2_object(
        "b", "k"
    )

    # Dict-shaped result {"objects": [...]} and stuck cursor termination.
    dict_payload = json.dumps(
        {
            "success": True,
            "result": {"objects": [{"key": "a.json", "etag": "e1", "size": 4}]},
            "result_info": {"is_truncated": True, "cursor": ""},
        }
    ).encode()
    listed = CloudflareClient(
        "acct", secret, opener=lambda _r, _t: _Resp(dict_payload)
    ).list_r2_objects("b")
    assert listed == (R2Object("a.json", "e1", 4),)

    # Non-list/non-dict result returns empty cleanly; _redact with empty token noop.
    from livery.extensions.cloudflare._api import _format_api_errors, _redact

    assert _redact("abc", "") == "abc"
    assert _format_api_errors("not-a-dict", secrets=(secret,)) == ""
    assert _format_api_errors({"errors": []}, secrets=(secret,)) == ""
    assert (
        CloudflareClient(
            "acct",
            secret,
            opener=lambda _r, _t: _Resp(b'{"success": true, "result": ["skip-me"]}'),
        ).list_r2_objects("b")
        == ()
    )
    CloudflareClient(
        "acct", secret, opener=lambda _r, _t: _Resp(b'{"success": true}')
    ).put_r2_object("b", "k", b"hi", cache_control="")
    assert (
        CloudflareClient(
            "acct", secret, opener=lambda _r, _t: _Resp(b'{"success": true}')
        ).list_r2_objects("b")
        == ()
    )


def test_r2_sync_ordering_incremental_skip_and_atomic_abort(tmp_path: Path) -> None:
    # Refusal: missing source directory.
    target = R2Target(
        name="tools",
        bucket="tools-livery-sh",
        path="index",
        prefix="v1",
        immutable=("objects/*", "blobs/"),
        last=("keys.json", "pointer.json", "missing-optional.json"),
        delete_stale=True,
    )
    with pytest.raises(CloudflareError, match="source directory does not exist"):
        plan_r2_sync(tmp_path / "nope", target, remote_keys=())

    # Guess content types across explicit, extensionless, mimetypes, and unknown.
    assert guess_content_type(Path("pointer.json")) == "application/json"
    assert guess_content_type(Path("pointer.cbor")) == "application/cbor"
    assert (
        guess_content_type(Path("THIRD-PARTY-LICENSES")) == "text/plain; charset=utf-8"
    )
    assert guess_content_type(Path("archive.tar")) in (
        "application/x-tar",
        "application/octet-stream",
    )
    assert guess_content_type(Path("file.unknownbinxyz")) == "application/octet-stream"

    # Build a strongroom-like local directory.
    src = tmp_path / "index"
    (src / "objects" / "aa").mkdir(parents=True)
    (src / "blobs").mkdir(parents=True)
    (src / "objects" / "aa" / "existing.json").write_text('{"old": 1}', "utf-8")
    (src / "objects" / "aa" / "new.json").write_text('{"new": 2}', "utf-8")
    (src / "blobs" / "item.wasm").write_bytes(b"\x00asm")
    (src / "THIRD-PARTY-LICENSES").write_text("MIT\n", "utf-8")
    (src / "keys.json").write_text('{"keys": []}', "utf-8")
    (src / "pointer.json").write_text('{"version": 2}', "utf-8")

    # Pre-seed fake R2 bucket with one existing immutable object, one stale key
    # under prefix, and one unrelated key outside prefix.
    state = _FakeR2State(
        page_size=1,
        objects={
            "v1/objects/aa/existing.json": (
                b'{"old": 1}',
                "application/json",
                DEFAULT_CACHE_IMMUTABLE,
            ),
            "v1/stale.json": (b"stale", "application/json", DEFAULT_CACHE_MUTABLE),
            "other/keep.json": (b"keep", "application/json", DEFAULT_CACHE_MUTABLE),
        },
    )

    with _fake_r2_server(state) as base_url:
        # Wrong token refuses with HTTP 401.
        bad_client = CloudflareClient(
            state.account_id, "wrong-token", base_url=base_url
        )
        with pytest.raises(CloudflareError, match="HTTP 401"):
            sync_r2_directory(bad_client, src, target)

        client = CloudflareClient(state.account_id, state.token, base_url=base_url)

        # Dry run lists across pages and performs zero writes.
        dry = sync_r2_directory(client, src, target, dry_run=True)
        assert dry.dry_run is True
        assert dry.uploaded == ()
        assert dry.deleted == ()
        assert dry.skipped == ("v1/objects/aa/existing.json",)
        assert dry.planned_uploads == 5
        assert dry.planned_deletes == 1
        assert all(op[0] == "GET" for op in state.ops)

        # Atomic abort: failure on an object upload leaves pointer.json untouched!
        state.ops.clear()
        state.fail_on_put_key = "v1/objects/aa/new.json"
        with pytest.raises(CloudflareError, match="simulated write error"):
            sync_r2_directory(client, src, target, max_workers=1)
        assert "v1/pointer.json" not in state.objects
        assert "v1/keys.json" not in state.objects
        assert "v1/stale.json" in state.objects
        # blobs/item.wasm uploaded with immutable cache-control before the abort.
        pre_abort_puts = {k: hdrs for method, k, hdrs in state.ops if method == "PUT"}
        assert pre_abort_puts["v1/blobs/item.wasm"] == {
            "content-type": "application/wasm",
            "cache-control": DEFAULT_CACHE_IMMUTABLE,
        }
        client.close()
        bad_client.close()

        # Retry after partial failure: both pre-existing and already-uploaded
        # immutable objects are skipped; remaining files upload before keys -> pointer,
        # stale deleted last, unrelated prefix untouched.
        state.fail_on_put_key = ""
        state.ops.clear()
        result = sync_r2_directory(client, src, target)
        assert result.dry_run is False
        assert result.skipped == (
            "v1/blobs/item.wasm",
            "v1/objects/aa/existing.json",
        )
        assert result.deleted == ("v1/stale.json",)
        assert list(result.uploaded) == [
            "v1/THIRD-PARTY-LICENSES",
            "v1/objects/aa/new.json",
            "v1/keys.json",
            "v1/pointer.json",
        ]
        # Verify exact headers sent.
        puts = {k: hdrs for method, k, hdrs in state.ops if method == "PUT"}
        assert puts["v1/objects/aa/new.json"] == {
            "content-type": "application/json",
            "cache-control": DEFAULT_CACHE_IMMUTABLE,
        }
        assert puts["v1/THIRD-PARTY-LICENSES"] == {
            "content-type": "text/plain; charset=utf-8",
            "cache-control": DEFAULT_CACHE_MUTABLE,
        }
        assert puts["v1/pointer.json"] == {
            "content-type": "application/json",
            "cache-control": DEFAULT_CACHE_MUTABLE,
        }
        # Delete happened strictly after pointer.json upload.
        op_seq = [(m, k) for m, k, _ in state.ops if m in ("PUT", "DELETE")]
        assert op_seq[-2:] == [
            ("PUT", "v1/pointer.json"),
            ("DELETE", "v1/stale.json"),
        ]
        assert "other/keep.json" in state.objects
        assert "v1/stale.json" not in state.objects

        # Verify plan_r2_sync refuses delete_stale with empty prefix by default,
        # accepts explicit allow_root_delete opt-in, excludes Strongroom control
        # files, and aborts delete_stale on empty/incomplete local directories.
        no_prefix_target = R2Target(
            name="root", bucket="b", path="index", delete_stale=True
        )
        plan_other = plan_r2_sync(
            src, target, remote_keys=("other/keep.json", "v1/stale.json")
        )
        assert plan_other.delete_stale == ("v1/stale.json",)
        with pytest.raises(
            CloudflareError,
            match="refusing delete_stale with empty prefix without allow_root_delete",
        ):
            plan_r2_sync(src, no_prefix_target, remote_keys=("old.txt",))
        plan_root = plan_r2_sync(
            src,
            no_prefix_target,
            remote_keys=("old.txt",),
            allow_root_delete=True,
        )
        assert plan_root.delete_stale == ("old.txt",)

        # Strongroom local-only control files and target.exclude globs never upload.
        sr_dir = tmp_path / "sr-control"
        (sr_dir / "objects" / "pack").mkdir(parents=True)
        (sr_dir / "index" / "writers").mkdir(parents=True)
        (sr_dir / "index" / "views").mkdir(parents=True)
        (sr_dir / "index" / "pruned").mkdir(parents=True)
        (sr_dir / "refs").mkdir(parents=True)
        (sr_dir / "drafts").mkdir(parents=True)
        (sr_dir / "strongroom.cbor").write_bytes(b"\xa0")
        (sr_dir / "listing.cbor").write_bytes(b"\xa0")
        (sr_dir / "pointer.cbor").write_bytes(b"\x82\x40\x80")
        (sr_dir / "objects" / "pack" / "a.pack").write_bytes(b"pack")
        (sr_dir / "build.json").write_text("{}", "utf-8")
        (sr_dir / ".strongroom-view").write_bytes(b"view")
        (sr_dir / "index" / "midx").write_bytes(b"midx")
        (sr_dir / "index" / "verified.log").write_bytes(b"vlog")
        (sr_dir / "index" / "seal.lock").write_bytes(b"lock")
        (sr_dir / "index" / "writers" / "w1.cbor").write_bytes(b"lease")
        (sr_dir / "index" / "views" / "v1.cbor").write_bytes(b"vrec")
        (sr_dir / "index" / "pruned" / "p1.cbor").write_bytes(b"cut")
        (sr_dir / "refs" / "index").write_bytes(b"0" * 32)
        (sr_dir / "refs" / "surfaces").write_bytes(b"1" * 32)
        (sr_dir / "drafts" / "note.md").write_text("skip", "utf-8")
        (sr_dir / "scratch.tmp").write_text("skip", "utf-8")
        sr_target = R2Target(
            name="sr",
            bucket="b",
            path="sr-control",
            prefix="idx",
            immutable=("objects/*",),
            last=("strongroom.cbor", "listing.cbor", "pointer.cbor"),
            exclude=("drafts/", "*.tmp"),
            delete_stale=True,
        )
        sr_plan = plan_r2_sync(
            sr_dir,
            sr_target,
            remote_keys=("idx/index/midx", "idx/refs/index", "idx/build.json"),
        )
        sr_uploaded = [
            item.key for item in (*sr_plan.upload_regular, *sr_plan.upload_last)
        ]
        assert sr_uploaded == [
            "idx/objects/pack/a.pack",
            "idx/strongroom.cbor",
            "idx/listing.cbor",
            "idx/pointer.cbor",
        ]
        assert sr_plan.delete_stale == (
            "idx/build.json",
            "idx/index/midx",
            "idx/refs/index",
        )

        # Empty local directory (or control-files-only directory) aborts delete_stale.
        empty_src = tmp_path / "empty-src"
        empty_src.mkdir()
        (empty_src / "build.json").write_text("{}", "utf-8")
        with pytest.raises(
            CloudflareError, match="refusing delete_stale with empty source directory"
        ):
            plan_r2_sync(empty_src, sr_target, remote_keys=("idx/pointer.cbor",))

        # Missing all declared `last` entry artifacts aborts delete_stale.
        missing_last_src = tmp_path / "missing-last"
        (missing_last_src / "objects").mkdir(parents=True)
        (missing_last_src / "objects" / "orphan.bin").write_bytes(b"x")
        with pytest.raises(
            CloudflareError,
            match="refusing delete_stale when all declared last entry artifacts",
        ):
            plan_r2_sync(missing_last_src, sr_target, remote_keys=())


def test_entry_cli_and_tasks_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.footman import _registry as registry

    # Missing workshop.toml and bad TOML refusals.
    with pytest.raises(Failed, match=r"no workshop\.toml"):
        entry_mod.deploy_r2_targets(tmp_path / "empty")
    bad_toml = tmp_path / "bad-toml"
    bad_toml.mkdir()
    (bad_toml / "workshop.toml").write_text("not valid = [toml", encoding="utf-8")
    with pytest.raises(Failed, match="cannot read"):
        entry_mod.deploy_r2_targets(bad_toml)

    # Workspace with no targets prints notice and returns ().
    no_targets = _write_workspace(tmp_path / "no-targets")
    assert entry_mod.deploy_r2_targets(no_targets, environ={}) == ()
    assert "no cloudflare-r2 targets" in capsys.readouterr().out
    with pytest.raises(Failed, match="unknown Cloudflare R2 target 'nope'"):
        entry_mod.deploy_r2_targets(no_targets, target_name="nope", environ={})

    # Workspace with one R2 target.
    root = _write_workspace(
        tmp_path / "deploy",
        extra_toml=(
            '\n[cloudflare]\naccount-id = "acct-123"\n\n'
            '[[destinations.bucket]]\nname = "idx"\npath = "dist"\n'
            'provider = "cloudflare-r2"\nimmutable = ["objects/*"]\n'
            'last = ["pointer.json"]\n'
            '[destinations.bucket.options]\nbucket = "tools-livery-sh"\n'
        ),
    )
    dist = root / "dist"
    (dist / "objects").mkdir(parents=True)
    (dist / "objects" / "a.json").write_text("{}", "utf-8")
    (dist / "pointer.json").write_text('{"v": 1}', "utf-8")

    # Missing token fails cleanly.
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    assert entry_mod.main(["--root", str(root)]) == 1
    assert "API token is required" in capsys.readouterr().err

    state = _FakeR2State()
    with _fake_r2_server(state) as base_url:
        monkeypatch.setenv("CLOUDFLARE_API_TOKEN", state.token)

        # Missing source dir failure via CLI returns exit code 1.
        missing_root = _write_workspace(
            tmp_path / "missing-dir",
            extra_toml=(
                '\n[cloudflare]\naccount-id = "acct-123"\n\n'
                '[[destinations.bucket]]\nname = "b"\npath = "does-not-exist"\n'
                'provider = "cloudflare-r2"\n'
                '[destinations.bucket.options]\nbucket = "b"\n'
            ),
        )
        assert (
            entry_mod.main(["--root", str(missing_root), "--api-base", base_url]) == 1
        )
        assert "does not exist" in capsys.readouterr().err

        # Dry run via CLI exits 0 without uploading.
        assert (
            entry_mod.main(
                [
                    "--root",
                    str(root),
                    "--target",
                    "idx",
                    "--dry-run",
                    "--api-base",
                    base_url,
                ]
            )
            == 0
        )
        assert "dry-run" in capsys.readouterr().out
        assert not state.objects

        # Real deploy via CLI exits 0 and uploads objects before pointer.json.
        assert entry_mod.main(["--root", str(root), "--api-base", base_url]) == 0
        out = capsys.readouterr().out
        assert "uploaded 2" in out
        assert set(state.objects) == {"objects/a.json", "pointer.json"}

    # Tasks: status and r2.deploy outside & inside a workspace.
    with registry.capture():
        from livery.extensions.cloudflare import _tasks as tasks_mod

        monkeypatch.setattr(tasks_mod, "workspace_root", lambda: None)
        with pytest.raises(Failed, match="no workspace"):
            tasks_mod.cloudflare_status()
        with pytest.raises(Failed, match="no workspace"):
            tasks_mod.cloudflare_r2_deploy()

        monkeypatch.setattr(tasks_mod, "workspace_root", lambda: no_targets)
        monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
        tasks_mod.cloudflare_status()
        out = capsys.readouterr().out
        assert "Cloudflare destination: inactive" in out
        assert "r2 targets:      (none)" in out

        monkeypatch.setattr(tasks_mod, "workspace_root", lambda: root)
        monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "never-echo-this-secret")
        tasks_mod.cloudflare_status()
        out = capsys.readouterr().out
        assert "Cloudflare destination: enabled" in out
        assert "token (CLOUDFLARE_API_TOKEN): set" in out
        assert "never-echo-this-secret" not in out
        assert "idx: dist -> r2://tools-livery-sh" in out

        called: list[tuple[Path, str, bool]] = []

        def _fake_deploy(
            r: Path, *, target_name: str = "", dry_run: bool = False
        ) -> tuple[()]:
            called.append((r, target_name, dry_run))
            return ()

        from livery.footman import Context, use_context

        monkeypatch.setattr(tasks_mod, "deploy_r2_targets", _fake_deploy)
        with use_context(Context(dry_run=True)):
            tasks_mod.cloudflare_r2_deploy(target="idx")
        assert called == [(root, "idx", True)]


def test_r2_concurrency_keep_alive_and_transient_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent R2 uploads reuse keep-alive, enforce pointer-last, and retry."""
    # Contract & argument refusals first.
    for bad_workers in (0, -2, True, "fast"):
        with pytest.raises(Failed, match="expected a positive integer"):
            parse_cloudflare_config(
                {
                    "destinations": {
                        "bucket": [
                            {
                                "provider": "cloudflare-r2",
                                "path": "d",
                                "options": {"bucket": "b", "workers": bad_workers},
                            }
                        ]
                    }
                }
            )
    parsed_cfg = parse_cloudflare_config(
        {
            "destinations": {
                "bucket": [
                    {
                        "provider": "cloudflare-r2",
                        "path": "d",
                        "options": {"bucket": "b", "workers": 8},
                    }
                ]
            }
        }
    )
    assert parsed_cfg.r2[0].workers == 8
    assert R2Target(name="t", bucket="b", path="d").workers == DEFAULT_R2_WORKERS

    with pytest.raises(CloudflareError, match="max_retries must be >= 0"):
        CloudflareClient("acct", "tok", max_retries=-1)

    bad_url_client = CloudflareClient("acct", "tok", base_url="ftp://example.com")
    with pytest.raises(CloudflareError, match="must be http:// or https://"):
        bad_url_client.list_r2_objects("b")

    # Verify HTTPSConnection creation path without hitting the network.
    created_https: list[tuple[str, int | None]] = []

    class _FakeHTTPS:
        def __init__(
            self,
            host: str,
            port: int | None = None,
            timeout: float = 0.0,
            context: object = None,
        ) -> None:
            del timeout, context
            created_https.append((host, port))
            self.closed = False

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(http.client, "HTTPSConnection", _FakeHTTPS)
    with CloudflareClient(
        "acct", "tok", base_url="https://api.cloudflare.com/client/v4"
    ) as https_client:
        conn = https_client._acquire_connection()
        https_client._pool.put(conn)
        assert https_client._acquire_connection() is conn
        https_client._pool.put(conn)
    assert created_https == [("api.cloudflare.com", None)]
    assert getattr(conn, "closed", False) is True
    monkeypatch.undo()

    # Transient retry logic: 429 with numeric Retry-After (capped), invalid Retry-After,
    # 503 exponential backoff, RemoteDisconnected instant reconnect, and exhaustion.
    sleeps: list[float] = []
    responses: list[object] = [
        urllib.error.HTTPError(
            "https://api.test/x",
            429,
            "Too Many Requests",
            {"Retry-After": "999"},  # type: ignore[arg-type]
            io.BytesIO(b'{"success": false}'),
        ),
        urllib.error.HTTPError(
            "https://api.test/x",
            429,
            "Too Many Requests",
            {"Retry-After": "not-a-number"},  # type: ignore[arg-type]
            io.BytesIO(b'{"success": false}'),
        ),
        http.client.RemoteDisconnected("closed idle socket"),
        urllib.error.HTTPError(
            "https://api.test/x",
            503,
            "Service Unavailable",
            None,  # type: ignore[arg-type]
            io.BytesIO(b""),
        ),
    ]

    class _OkResp:
        status = 200

        def __enter__(self) -> _OkResp:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def read(self) -> bytes:
            return b'{"success": true, "result": []}'

    def _retry_opener(_req: urllib.request.Request, _timeout: float) -> Any:
        if responses:
            nxt = responses.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
        return _OkResp()

    retry_client = CloudflareClient(
        "acct",
        "tok",
        opener=_retry_opener,
        max_retries=4,
        backoff=0.25,
        sleep=sleeps.append,
    )
    assert retry_client.list_r2_objects("b") == ()
    assert sleeps == [30.0, 0.5, 1.0, 2.0]

    # RemoteDisconnected on attempt 0 reconnects with 0.0s delay; exhaustion raises.
    sleeps.clear()
    rd_calls = 0

    def _rd_opener(_req: urllib.request.Request, _timeout: float) -> Any:
        nonlocal rd_calls
        rd_calls += 1
        if rd_calls == 1:
            raise http.client.RemoteDisconnected("stale keep-alive")
        return _OkResp()

    rd_client = CloudflareClient(
        "acct", "tok", opener=_rd_opener, max_retries=2, sleep=sleeps.append
    )
    assert rd_client.list_r2_objects("b") == ()
    assert sleeps == [0.0]

    # Exhausting 503 retries raises CloudflareError.
    def _always_503(_req: urllib.request.Request, _timeout: float) -> Any:
        raise urllib.error.HTTPError(
            "https://api.test/x",
            503,
            "Unavailable",
            None,  # type: ignore[arg-type]
            io.BytesIO(b""),
        )

    exhaust_client = CloudflareClient(
        "acct", "tok", opener=_always_503, max_retries=1, sleep=lambda _s: None
    )
    with pytest.raises(CloudflareError, match="HTTP 503"):
        exhaust_client.list_r2_objects("b")

    # Concurrent R2 sync over keep-alive: 20 immutable objects + 3 stale deletes
    # + pointer-last ordering + abort before pointer.json on concurrent error.
    src = tmp_path / "bulk"
    (src / "objects").mkdir(parents=True)
    for i in range(20):
        (src / "objects" / f"blob-{i:02d}.json").write_text(f'{{"i": {i}}}', "utf-8")
    (src / "keys.json").write_text('{"keys": []}', "utf-8")
    (src / "pointer.json").write_text('{"schema": 1}', "utf-8")

    target = R2Target(
        name="bulk",
        bucket="tools-livery-sh",
        path="bulk",
        immutable=("objects/*",),
        last=("keys.json", "pointer.json"),
        delete_stale=True,
        allow_root_delete=True,
        workers=6,
    )
    state = _FakeR2State(
        objects={
            "stale-1.json": (b"1", "application/json", DEFAULT_CACHE_MUTABLE),
            "stale-2.json": (b"2", "application/json", DEFAULT_CACHE_MUTABLE),
            "stale-3.json": (b"3", "application/json", DEFAULT_CACHE_MUTABLE),
        }
    )

    with (
        _fake_r2_server(state, keep_alive=True) as base_url,
        CloudflareClient(
            state.account_id, state.token, base_url=base_url, max_retries=1
        ) as client,
    ):
        with pytest.raises(CloudflareError, match="max_workers must be >= 1"):
            sync_r2_directory(client, src, target, max_workers=0)

        # Failure in concurrent batch leaves keys.json, pointer.json, stale untouched.
        state.fail_on_put_key = "objects/blob-07.json"
        with pytest.raises(CloudflareError, match="simulated write error"):
            sync_r2_directory(client, src, target, max_workers=6)
        assert "keys.json" not in state.objects
        assert "pointer.json" not in state.objects
        assert "stale-1.json" in state.objects

        # Clear failure and run full concurrent sync over keep-alive connections.
        state.fail_on_put_key = ""
        state.objects = {
            "stale-1.json": (b"1", "application/json", DEFAULT_CACHE_MUTABLE),
            "stale-2.json": (b"2", "application/json", DEFAULT_CACHE_MUTABLE),
            "stale-3.json": (b"3", "application/json", DEFAULT_CACHE_MUTABLE),
        }
        state.ops.clear()
        result = sync_r2_directory(client, src, target, max_workers=6)
        assert len(result.uploaded) == 22
        assert result.uploaded[-2:] == ("keys.json", "pointer.json")
        assert result.deleted == (
            "stale-1.json",
            "stale-2.json",
            "stale-3.json",
        )
        # Every regular PUT completed before keys.json -> pointer.json -> DELETEs.
        op_seq = [(m, k) for m, k, _ in state.ops if m in ("PUT", "DELETE")]
        keys_idx = op_seq.index(("PUT", "keys.json"))
        ptr_idx = op_seq.index(("PUT", "pointer.json"))
        del_indices = [i for i, (m, _k) in enumerate(op_seq) if m == "DELETE"]
        assert keys_idx == 20
        assert ptr_idx == 21
        assert del_indices == [22, 23, 24]
        # Keep-alive pooled at most max_workers (6) connections across 26+ requests.
        assert 1 <= client._pool.qsize() <= 6

        # Network exception in pooled http.client path closes socket and retries.
        broken = _FakeHTTPS("127.0.0.1", 1)
        broken_req_calls = 0

        def _broken_request(*_a: object, **_kw: object) -> None:
            nonlocal broken_req_calls
            broken_req_calls += 1
            raise http.client.RemoteDisconnected("peer reset")

        broken.request = _broken_request  # type: ignore[attr-defined]
        while not client._pool.empty():
            client._pool.get_nowait().close()
        client._pool.put(broken)  # type: ignore[arg-type]
        assert len(client.list_r2_objects(target.bucket)) == 22
        assert broken_req_calls == 1
        assert broken.closed is True


def test_entry_honours_enforced_deploy_and_deploy_destination_seam(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Tier-1 cloudflare._entry honours workshop-config [enforced.deploy]."""
    import subprocess

    from livery.workshop._destinations import resolve_destinations
    from livery.workshop._forge_config import CACHE_DIR_ENV
    from livery.workshop_sdk import DeployTarget

    cache_root = tmp_path / "wc-cache"
    monkeypatch.setenv(CACHE_DIR_ENV, str(cache_root))
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.delenv("CLOUDFLARE_R2_TOKEN", raising=False)
    monkeypatch.delenv("CLOUDFLARE_WORKERS_TOKEN", raising=False)
    monkeypatch.delenv("CLOUDFLARE_PAGES_TOKEN", raising=False)

    root = _write_workspace(
        tmp_path / "enforced",
        extra_toml=(
            '\n[cloudflare]\naccount-id = "acct-123"\n\n'
            '[[destinations.bucket]]\nname = "idx"\npath = "dist"\n'
            'provider = "cloudflare-r2"\n'
            '[destinations.bucket.options]\nbucket = "b"\n'
            '[[destinations.site]]\nname = "web"\npath = "dist"\n'
            'provider = "cloudflare-workers"\n'
            '[destinations.site.options]\nscript = "s"\n'
            '[[destinations.site]]\nname = "docs"\npath = "dist"\n'
            'provider = "cloudflare-pages"\n'
            '[destinations.site.options]\nproject = "p"\n'
        ),
    )
    (root / "dist").mkdir()
    (root / "dist" / "index.html").write_text("hi", "utf-8")
    subprocess.run(
        ["git", "init", "-q", "--initial-branch=main", str(root)], check=True
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "remote",
            "add",
            "origin",
            "http://localhost:3100/acme/demo.git",
        ],
        check=True,
    )
    wc = cache_root / "LOCALHOST_3100" / "acme" / "workshop-config"
    wc.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "--initial-branch=main", str(wc)], check=True)
    subprocess.run(["git", "-C", str(wc), "config", "user.name", "T"], check=True)
    subprocess.run(
        ["git", "-C", str(wc), "config", "user.email", "t@e.invalid"], check=True
    )
    subprocess.run(
        ["git", "-C", str(wc), "config", "commit.gpgsign", "false"], check=True
    )
    (wc / "config.toml").write_text(
        '[enforced.deploy]\nmode = "local"\nlocal-root = "/tmp/d"\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(wc), "add", "config.toml"], check=True)
    subprocess.run(["git", "-C", str(wc), "commit", "-q", "-m", "local"], check=True)

    # Without ANY Cloudflare token set, every entry call skips cleanly!
    assert entry_mod.deploy_r2_targets(root, environ={}) == ()
    assert entry_mod.deploy_workers_targets(root, environ={}) == ()
    assert entry_mod.deploy_pages_targets(root, environ={}) == ()
    assert entry_mod.deploy_all_targets(root, environ={}) == ((), (), ())
    assert "mode = 'local'" in capsys.readouterr().out

    # mode = "off" also skips cleanly.
    off = _write_workspace(
        tmp_path / "off-mode",
        extra_toml=(
            '\n[deploy]\nmode = "off"\n'
            '[[destinations.bucket]]\nname = "idx"\npath = "dist"\n'
            'provider = "cloudflare-r2"\n'
            '[destinations.bucket.options]\nbucket = "b"\n'
        ),
    )
    assert entry_mod.deploy_all_targets(off, environ={}) == ((), (), ())
    assert "mode = 'off'" in capsys.readouterr().out

    # deploy_destination dispatches R2 (with options.workers) and refuses others.
    norm = _write_workspace(
        tmp_path / "norm-r2",
        extra_toml=(
            '\n[cloudflare]\naccount-id = "acct-123"\n\n'
            '[[destinations.bucket]]\nname = "idx"\npath = "dist"\n'
            'provider = "cloudflare-r2"\n'
            '[destinations.bucket.options]\nbucket = "tools"\nworkers = 4\n'
        ),
    )
    (norm / "dist").mkdir()
    (norm / "dist" / "a.txt").write_text("hi", "utf-8")
    state = _FakeR2State()
    with _fake_r2_server(state) as base_url:
        (resolved_r2,) = resolve_destinations(norm)
        assert resolved_r2.options == {"bucket": "tools", "workers": 4}
        dr = entry_mod.deploy_destination(
            DeployTarget(
                name=resolved_r2.name,
                provider=resolved_r2.effective_provider,
                path=resolved_r2.path,
            ),
            root=norm,
            environ={"CLOUDFLARE_API_TOKEN": state.token},
            api_base=base_url,
        )
        assert dr.url == "r2://tools"
        assert dr.uploaded == 1
    with pytest.raises(Failed, match="unsupported Cloudflare destination provider"):
        entry_mod.deploy_destination(
            DeployTarget(name="x", provider="other", path="dist"),
            root=norm,
        )


def test_cloudflare_entry_in_ci_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert entry_mod._in_ci() is True
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITEA_ACTIONS", raising=False)
    monkeypatch.delenv("GITLAB_CI", raising=False)
    assert entry_mod._in_ci() is False


def test_cloudflare_contract_refusals_and_workspace_root(tmp_path: Path) -> None:
    from livery.extensions.cloudflare._tasks import workspace_root

    assert workspace_root(tmp_path) is None
    with pytest.raises(Failed, match="expected a table"):
        parse_cloudflare_config({"cloudflare": "not-a-table"})
    bad_ws = tmp_path / "bad_ws"
    bad_ws.mkdir()
    (bad_ws / "workshop.toml").write_text("broken = [\n", encoding="utf-8")
    assert workspace_root(bad_ws) == bad_ws
    with pytest.raises(Failed):
        read_cloudflare_config(bad_ws)
