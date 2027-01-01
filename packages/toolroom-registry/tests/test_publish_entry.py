"""End-to-end and refusal tests for keygen, delegate, and Tier-1 `_publish_entry`."""

from __future__ import annotations

import base64
import http.server
import json
import os
import subprocess
import sys
import threading
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from livery.footman import Failed
from livery.strongroom import TierListing, cbor
from livery.toolroom import (
    KEYS_FILE,
    KEYS_SCHEMA,
    POINTER,
    ROLE_KEYS,
    ROLE_POINTER,
    SSHSIG_KEYS_NAMESPACE,
    Catalogue,
    Home,
    Layout,
    Record,
    RecordDelta,
    Surface,
    build_sk_sshsig_blob,
    build_ssh_sshsig_blob,
    decode_envelope,
    decode_keys_payload,
    decode_pointer_payload,
    ed25519_public_key,
    encode_envelope,
    encode_pointer_payload,
    encode_sk_public_key,
    generate_keypair,
    key_id,
    verify_keys_document,
)
from livery.toolroom_registry import _index, _publish_entry, _tasks


@dataclass
class _FakeR2Bucket:
    """In-memory Cloudflare R2 REST v4 API + public static GET server."""

    account_id: str = "acct-tools"
    token: str = "cf-tools-token"
    objects: dict[str, tuple[bytes, str, str]] = field(default_factory=dict)
    put_order: list[str] = field(default_factory=list)


@contextmanager
def _fake_r2_and_public_server(state: _FakeR2Bucket) -> Iterator[tuple[str, str]]:
    """Serve both Cloudflare R2 REST v4 API and public GET `/<key>` on localhost."""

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

        def do_HEAD(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            key = parsed.path.removeprefix("/public/").lstrip("/")
            stored = state.objects.get(key)
            if stored is None:
                self.send_response(404)
                self.end_headers()
                return
            body, ctype, _cc = stored
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            api_prefix = f"/accounts/{state.account_id}/r2/buckets/"
            if parsed.path.startswith(api_prefix):
                if self.headers.get("Authorization") != f"Bearer {state.token}":
                    self._send_json(
                        401,
                        {"success": False, "errors": [{"message": "unauthorized"}]},
                    )
                    return
                params = urllib.parse.parse_qs(parsed.query)
                prefix = params.get("prefix", [""])[0]
                keys = sorted(k for k in state.objects if k.startswith(prefix))
                self._send_json(
                    200,
                    {
                        "success": True,
                        "result": [
                            {
                                "key": k,
                                "etag": f"e-{k}",
                                "size": len(state.objects[k][0]),
                            }
                            for k in keys
                        ],
                        "result_info": {"is_truncated": False, "cursor": ""},
                    },
                )
                return

            # Public read path: /public/<key>
            key = parsed.path.removeprefix("/public/").lstrip("/")
            stored = state.objects.get(key)
            if stored is None:
                self.send_response(404)
                self.end_headers()
                return
            body, ctype, _cc = stored
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                start_s, end_s = rng.removeprefix("bytes=").split("-", 1)
                start = int(start_s)
                end = int(end_s) if end_s else len(body) - 1
                chunk = body[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_PUT(self) -> None:
            if self.headers.get("Authorization") != f"Bearer {state.token}":
                self._send_json(
                    401, {"success": False, "errors": [{"message": "unauthorized"}]}
                )
                return
            parsed = urllib.parse.urlparse(self.path)
            rest = parsed.path.removeprefix(f"/accounts/{state.account_id}/r2/buckets/")
            _bucket, _, key_part = rest.partition("/objects/")
            key = urllib.parse.unquote(key_part)
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            ctype = self.headers.get("Content-Type", "application/octet-stream")
            cc = self.headers.get("Cache-Control", "")
            state.objects[key] = (body, ctype, cc)
            state.put_order.append(key)
            self._send_json(200, {"success": True, "result": {"key": key}})

        def do_DELETE(self) -> None:
            if self.headers.get("Authorization") != f"Bearer {state.token}":
                self._send_json(
                    401, {"success": False, "errors": [{"message": "unauthorized"}]}
                )
                return
            parsed = urllib.parse.urlparse(self.path)
            rest = parsed.path.removeprefix(f"/accounts/{state.account_id}/r2/buckets/")
            _bucket, _, key_part = rest.partition("/objects/")
            key = urllib.parse.unquote(key_part)
            state.objects.pop(key, None)
            self._send_json(200, {"success": True, "result": None})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        yield base, f"{base}/public"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_index_keygen_and_delegate_refusals_and_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. keygen writes 0600 seed file, never prints private seed, refuses overwrite.
    seed_file = tmp_path / "secrets" / "ci.seed"
    ci_pub = _tasks.index_keygen(out=str(seed_file))
    seed_hex = seed_file.read_text(encoding="ascii").strip()
    assert len(seed_hex) == 64
    out = capsys.readouterr().out
    assert ci_pub in out
    assert key_id(ci_pub) in out
    assert seed_hex not in out
    if os.name == "posix":
        assert (seed_file.stat().st_mode & 0o777) == 0o600
    with pytest.raises(Failed, match="already exists"):
        _tasks.index_keygen(out=str(seed_file))
    ci_pub2 = _tasks.index_keygen(out=str(seed_file), overwrite=True)
    assert ci_pub2 != ci_pub

    # 2. delegate refusals.
    with pytest.raises(Failed, match="invalid --public-key"):
        _tasks.index_delegate(public_key="bad", root_seed_env="X")
    with pytest.raises(Failed, match="--expires is required"):
        _tasks.index_delegate(public_key=ci_pub, expires=" ", root_seed_env="X")
    with pytest.raises(Failed, match="at least 1d"):
        _tasks.index_delegate(public_key=ci_pub, expires="0d", root_seed_env="X")
    with pytest.raises(Failed, match="specify exactly one root signing method"):
        _tasks.index_delegate(public_key=ci_pub)
    with pytest.raises(Failed, match="unset or empty"):
        monkeypatch.delenv("MISSING_ROOT_SEED", raising=False)
        _tasks.index_delegate(public_key=ci_pub, root_seed_env="MISSING_ROOT_SEED")
    monkeypatch.setenv("BAD_ROOT_SEED", "not-base64!!!")
    with pytest.raises(Failed, match="malformed Ed25519 seed"):
        _tasks.index_delegate(public_key=ci_pub, root_seed_env="BAD_ROOT_SEED")
    monkeypatch.setenv("SHORT_ROOT_SEED", base64.b64encode(b"short").decode("ascii"))
    with pytest.raises(Failed, match="must decode to 32 bytes"):
        _tasks.index_delegate(public_key=ci_pub, root_seed_env="SHORT_ROOT_SEED")
    with pytest.raises(Failed, match="--root-sig requires --root-pub"):
        _tasks.index_delegate(public_key=ci_pub, root_sig=str(tmp_path / "x.sig"))
    with pytest.raises(Failed, match="signature file not found"):
        _tasks.index_delegate(
            public_key=ci_pub,
            root_sig=str(tmp_path / "missing.sig"),
            root_pub=ci_pub,
        )
    with pytest.raises(Failed, match="SSH key file not found"):
        _tasks.index_delegate(
            public_key=ci_pub, root_ssh_key=str(tmp_path / "missing_sk")
        )
    with pytest.raises(Failed, match="root public key is empty"):
        _tasks._resolve_root_pub("   ")

    # 3. delegate via --root-seed-env + --append rotation + expired refusal.
    root_seed, root_pub = generate_keypair()
    monkeypatch.setenv("ROOT_SEED_HEX", root_seed.hex())
    keys_out = tmp_path / "keys.cbor"
    with pytest.raises(Failed, match="already expired"):
        _tasks.index_delegate(
            public_key=ci_pub,
            expires="2020-01-01T00:00:00Z",
            out=str(keys_out),
            root_seed_env="ROOT_SEED_HEX",
        )
    _tasks.index_delegate(
        public_key=ci_pub,
        expires="365d",
        out=str(keys_out),
        root_seed_env="ROOT_SEED_HEX",
    )
    raw1 = keys_out.read_bytes()
    assert list(verify_keys_document(raw1, root_pub)) == [key_id(ci_pub)]

    # Append a second delegated key keeping the first active key.
    _tasks.index_delegate(
        public_key=ci_pub2,
        expires="2099-01-01T00:00:00Z",
        out=str(keys_out),
        root_seed_env="ROOT_SEED_HEX",
        append=True,
    )
    raw2 = keys_out.read_bytes()
    assert set(verify_keys_document(raw2, root_pub)) == {
        key_id(ci_pub),
        key_id(ci_pub2),
    }

    # 4. delegate via --root-ssh-key invoking ssh-keygen (stubbed subprocess).
    sk_seed, _ = generate_keypair()
    sk_pub_raw = ed25519_public_key(sk_seed)
    sk_pub_str = encode_sk_public_key(sk_pub_raw)
    fake_key = tmp_path / "id_ed25519_sk"
    fake_key.write_text("stub-handle", encoding="utf-8")
    fake_pub = tmp_path / "id_ed25519_sk.pub"
    fake_pub.write_text(sk_pub_str + "\n", encoding="utf-8")

    def _fake_ssh_keygen(
        cmd: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        payload_file = Path(cmd[-1])
        blob = build_sk_sshsig_blob(
            sk_seed, payload_file.read_bytes(), namespace=SSHSIG_KEYS_NAMESPACE
        )
        armored = (
            "-----BEGIN SSH SIGNATURE-----\n"
            + base64.b64encode(blob).decode("ascii")
            + "\n-----END SSH SIGNATURE-----\n"
        )
        Path(f"{payload_file}.sig").write_text(armored, encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_ssh_keygen)
    sk_keys_out = tmp_path / "sk-keys.cbor"
    _tasks.index_delegate(
        public_key=ci_pub,
        expires="2099-01-01T00:00:00Z",
        out=str(sk_keys_out),
        root_ssh_key=str(fake_key),
    )
    sk_raw = sk_keys_out.read_bytes()
    assert list(verify_keys_document(sk_raw, sk_pub_str)) == [key_id(ci_pub)]

    # 5. delegate via inline ssh-ed25519 public key + --ssh-program (1Password)
    #    and via a .pub file directly.
    from livery.toolroom._signing import SSH_ED25519_KEY_TYPE, _ssh_pack_string

    op_seed, op_pub = generate_keypair()
    op_wire = _ssh_pack_string(SSH_ED25519_KEY_TYPE.encode()) + _ssh_pack_string(
        ed25519_public_key(op_seed)
    )
    op_pub_line = (
        f"{SSH_ED25519_KEY_TYPE} {base64.b64encode(op_wire).decode('ascii')} 1password"
    )
    seen_programs: list[str] = []

    def _fake_op_sign(
        cmd: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        seen_programs.append(cmd[0])
        payload_file = Path(cmd[-1])
        blob = build_ssh_sshsig_blob(
            op_seed, payload_file.read_bytes(), namespace=SSHSIG_KEYS_NAMESPACE
        )
        armored = (
            "-----BEGIN SSH SIGNATURE-----\n"
            + base64.b64encode(blob).decode("ascii")
            + "\n-----END SSH SIGNATURE-----\n"
        )
        Path(f"{payload_file}.sig").write_text(armored, encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_op_sign)
    op_keys_out = tmp_path / "op-keys.cbor"
    _tasks.index_delegate(
        public_key=ci_pub,
        expires="2099-01-01T00:00:00Z",
        out=str(op_keys_out),
        root_ssh_key=op_pub_line,
        ssh_program="/Applications/1Password.app/Contents/MacOS/op-ssh-sign",
    )
    assert seen_programs == ["/Applications/1Password.app/Contents/MacOS/op-ssh-sign"]
    op_raw = op_keys_out.read_bytes()
    _op_payload, op_sigs = decode_envelope(op_raw)
    assert op_sigs[0]["alg"] == "ssh-ed25519"
    assert list(verify_keys_document(op_raw, op_pub)) == [key_id(ci_pub)]

    op_pub_file = tmp_path / "op-root.pub"
    op_pub_file.write_text(op_pub_line + "\n", encoding="utf-8")
    op_keys_out2 = tmp_path / "op-keys-2.cbor"
    _tasks.index_delegate(
        public_key=ci_pub,
        expires="2099-01-01T00:00:00Z",
        out=str(op_keys_out2),
        root_ssh_key=str(op_pub_file),
    )
    assert seen_programs[-1] == "ssh-keygen"
    op_raw2 = op_keys_out2.read_bytes()
    assert list(verify_keys_document(op_raw2, op_pub)) == [key_id(ci_pub)]

    # 6. --ssh-agent override, missing socket refusal, and 1Password agent
    #    auto-discovery (when SSH_AUTH_SOCK is unset or active agent lacks key).
    fake_op_sock = tmp_path / "1password-agent.sock"
    fake_op_sock.write_text("", encoding="utf-8")
    monkeypatch.setattr(_tasks, "_onepassword_agent_sockets", lambda: (fake_op_sock,))

    seen_socks: list[str] = []

    def _fake_agent_sign(
        cmd: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        sock = (kwargs.get("env") or {}).get("SSH_AUTH_SOCK", "")
        seen_socks.append(sock)
        if sock != str(fake_op_sock):
            return subprocess.CompletedProcess(
                cmd, 255, stdout="", stderr="Couldn't find key in agent"
            )
        return _fake_op_sign(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", _fake_agent_sign)

    # 6a. Explicit --ssh-agent works and missing socket refuses cleanly.
    if sys.platform != "win32":
        with pytest.raises(Failed, match="SSH agent socket not found"):
            _tasks.index_delegate(
                public_key=ci_pub,
                expires="2099-01-01T00:00:00Z",
                out=str(tmp_path / "bad-agent.cbor"),
                root_ssh_key=op_pub_line,
                ssh_agent=str(tmp_path / "missing.sock"),
            )
    seen_socks.clear()
    _tasks.index_delegate(
        public_key=ci_pub,
        expires="2099-01-01T00:00:00Z",
        out=str(tmp_path / "explicit-agent.cbor"),
        root_ssh_key=op_pub_line,
        ssh_agent=str(fake_op_sock),
    )
    assert seen_socks == [str(fake_op_sock)]

    # 6b. Unset SSH_AUTH_SOCK discovers 1Password socket directly on first attempt.
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    seen_socks.clear()
    _tasks.index_delegate(
        public_key=ci_pub,
        expires="2099-01-01T00:00:00Z",
        out=str(tmp_path / "auto-unset.cbor"),
        root_ssh_key=op_pub_line,
    )
    assert seen_socks == [str(fake_op_sock)]

    # 6c. Active default agent fails -> retries automatically with 1Password socket.
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/launchd-default.sock")
    seen_socks.clear()
    _tasks.index_delegate(
        public_key=ci_pub,
        expires="2099-01-01T00:00:00Z",
        out=str(tmp_path / "auto-fallback.cbor"),
        root_ssh_key=op_pub_line,
    )
    assert seen_socks == ["/tmp/launchd-default.sock", str(fake_op_sock)]


def test_end_to_end_keygen_delegate_build_publish_entry_and_consumer_verify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """End-to-end: keygen -> FIDO2 delegate -> build -> _publish_entry -> verify."""
    # 1. Generate rotating CI key via keygen.
    ci_seed_file = tmp_path / "ci.seed"
    ci_pub = _tasks.index_keygen(out=str(ci_seed_file))
    ci_seed_hex = ci_seed_file.read_text(encoding="ascii").strip()

    # 2. Primary + backup FIDO2 root keys; backup signs keys.cbor via --root-sig.
    primary_seed, _ = generate_keypair()
    backup_seed, _ = generate_keypair()
    primary_root = encode_sk_public_key(
        ed25519_public_key(primary_seed), application="ssh:primary"
    )
    backup_root = encode_sk_public_key(
        ed25519_public_key(backup_seed), application="ssh:backup"
    )

    unsigned_keys = {
        "schema": KEYS_SCHEMA,
        "role": ROLE_KEYS,
        "version": 1,
        "keys": [
            {
                "key": ci_pub,
                "keyid": key_id(ci_pub),
                "expires": "2099-01-01T00:00:00Z",
                "role": ROLE_POINTER,
            }
        ],
    }
    sig_blob = build_sk_sshsig_blob(
        backup_seed,
        cbor.encode(unsigned_keys),
        namespace=SSHSIG_KEYS_NAMESPACE,
        application="ssh:backup",
    )
    sig_file = tmp_path / "keys.sig"
    sig_file.write_text(
        "-----BEGIN SSH SIGNATURE-----\n"
        + base64.b64encode(sig_blob).decode("ascii")
        + "\n-----END SSH SIGNATURE-----\n",
        encoding="utf-8",
    )
    keys_file = tmp_path / "keys.cbor"
    _tasks.index_delegate(
        public_key=ci_pub,
        expires="2099-01-01T00:00:00Z",
        out=str(keys_file),
        root_sig=str(sig_file),
        root_pub=backup_root,
    )

    # 3. Build an unsigned index from a sample record.
    records_dir = tmp_path / "records"
    Record(
        "demo",
        kind="pypi",
        layout=Layout(entry_points=("demo",)),
        deltas=(
            RecordDelta(
                1,
                "1.2.3",
                "2026-01-01",
                {},
                surface=Surface(("Linux",), 1, "Demo tool."),
                published_at="2026-01-01T00:00:00Z",
            ),
        ),
    ).save(records_dir)
    index_dir = tmp_path / "built-index"
    _index.build(records_dir, index_dir)
    (index_dir / "THIRD-PARTY-LICENSES").write_text("MIT\n", encoding="utf-8")

    # 4. Refusals in _publish_entry before touching R2.
    with pytest.raises(Failed, match="not found"):
        _publish_entry.sign_and_publish_index(tmp_path / "no-index", environ={})
    bad_cbor = tmp_path / "bad-cbor"
    bad_cbor.mkdir()
    (bad_cbor / POINTER).write_bytes(b"\xff\x01")
    with pytest.raises(Failed, match="cannot read"):
        _publish_entry.sign_and_publish_index(bad_cbor, environ={})
    (bad_cbor / POINTER).write_bytes(encode_envelope(cbor.encode([])))
    with pytest.raises(Failed, match="payload must be a CBOR map"):
        _publish_entry.sign_and_publish_index(bad_cbor, environ={})
    with pytest.raises(Failed, match="unset or empty"):
        _publish_entry.sign_and_publish_index(index_dir, environ={})
    with pytest.raises(Failed, match="malformed Ed25519 seed"):
        _publish_entry.sign_and_publish_index(
            index_dir, environ={"TOOLROOM_SIGNING_SEED": "!!!"}
        )
    with pytest.raises(Failed, match="must decode to 32 bytes"):
        _publish_entry.sign_and_publish_index(
            index_dir,
            environ={
                "TOOLROOM_SIGNING_SEED": base64.b64encode(b"short").decode("ascii")
            },
        )
    # Wrong root key refuses before any network call.
    _, wrong_root = generate_keypair()
    with pytest.raises(Failed, match="no signature matches a trusted active key"):
        _publish_entry.sign_and_publish_index(
            index_dir,
            keys_path=keys_file,
            root_keys=wrong_root,
            environ={"TOOLROOM_SIGNING_SEED": ci_seed_hex},
        )

    # 5. Run _publish_entry against fake R2 HTTP server (dry-run then real publish).
    state = _FakeR2Bucket()
    with _fake_r2_and_public_server(state) as (api_base, public_url):
        monkeypatch.setenv("TOOLROOM_SIGNING_SEED", ci_seed_hex)
        monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", state.account_id)
        monkeypatch.setenv("CLOUDFLARE_API_TOKEN", state.token)

        # Missing Cloudflare token refusal via CLI returns 1.
        monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "")
        assert (
            _publish_entry.main(
                [
                    "--root",
                    str(tmp_path),
                    "--index",
                    str(index_dir),
                    "--keys",
                    str(keys_file),
                    "--root-key",
                    f"{primary_root},{backup_root}",
                    "--api-base",
                    api_base,
                ]
            )
            == 1
        )
        assert "API token is required" in capsys.readouterr().err

        # Dry run verifies signature and plans R2 uploads without mutating disk or R2.
        monkeypatch.setenv("CLOUDFLARE_API_TOKEN", state.token)
        assert (
            _publish_entry.main(
                [
                    "--root",
                    str(tmp_path),
                    "--index",
                    str(index_dir),
                    "--keys",
                    str(keys_file),
                    "--root-key",
                    f"{primary_root},{backup_root}",
                    "--dry-run",
                    "--api-base",
                    api_base,
                ]
            )
            == 0
        )
        assert "publish dry-run" in capsys.readouterr().out
        assert not state.objects

        # Real publish: objects/* uploaded BEFORE keys.cbor BEFORE pointer.cbor!
        assert (
            _publish_entry.main(
                [
                    "--root",
                    str(tmp_path),
                    "--index",
                    str(index_dir),
                    "--bucket",
                    "tools-livery-sh",
                    "--keys",
                    str(keys_file),
                    "--root-key",
                    f"{primary_root},{backup_root}",
                    "--api-base",
                    api_base,
                ]
            )
            == 0
        )
        assert "published (tools-livery-sh)" in capsys.readouterr().out
        assert state.put_order[-2:] == [KEYS_FILE, POINTER]
        assert any(k.startswith("objects/") for k in state.put_order[:-2])
        # Local-only Strongroom control files and build.json are never uploaded to R2.
        for forbidden_key in (
            "build.json",
            "index/midx",
            "index/verified.log",
            "index/seal.lock",
            "refs/index",
            "refs/surfaces",
        ):
            assert forbidden_key not in state.objects
        assert state.objects[POINTER][2] == "public, max-age=60"
        obj_key = next(k for k in state.objects if k.startswith("objects/"))
        assert state.objects[obj_key][2] == "public, max-age=31536000, immutable"

        # 6. Consumer opens Catalogue.of_index over HTTP against 1-of-2 hardware roots!
        home = Home(tmp_path / "consumer-home")
        cat = Catalogue.of_index(
            public_url,
            home=home,
            index_key=(primary_root, backup_root),
        )
        assert list(cat.tools) == ["demo"]
        assert cat.tools["demo"].versions == ("1.2.3",)

        # Second publish with keys.cbor in index_dir skips immutable objects.
        state.put_order.clear()
        outcome = _publish_entry.sign_and_publish_index(
            index_dir,
            bucket="tools-livery-sh",
            prefix="v1",
            root_keys=(primary_root, backup_root),
            api_base=api_base,
        )
        assert outcome.prefix == "v1"
        assert outcome.keyid == key_id(ci_pub)
        # Re-run same prefix to confirm immutable objects skipped.
        outcome2 = _publish_entry.sign_and_publish_index(
            index_dir,
            bucket="tools-livery-sh",
            prefix="v1",
            root_keys=(primary_root, backup_root),
            api_base=api_base,
        )
        assert "skipped 0" not in outcome2.output
        assert "skipped " in outcome2.output

        # 7. Contract-driven _publish_entry.main() and HTTP(S) --previous check.
        ws_dir = tmp_path / "contract-ws"
        ws_dir.mkdir()
        (ws_dir / "workshop.toml").write_text(
            "[toolroom-publish]\n"
            f'index = "{index_dir.as_posix()}"\n'
            'bucket = "tools-livery-sh"\n'
            f'keys = "{keys_file.as_posix()}"\n'
            f'root-key = "{primary_root},{backup_root}"\n'
            f'index-url = "{public_url}"\n',
            encoding="utf-8",
        )
        assert (
            _publish_entry.main(
                ["--root", str(ws_dir), "--dry-run", "--api-base", api_base]
            )
            == 0
        )
        assert "publish dry-run (tools-livery-sh)" in capsys.readouterr().out

        # HTTP previous_index: 404 refuses unless bootstrap=True is explicit;
        # live URL verifies pointer.cbor signature and enforces immutability.
        with pytest.raises(ValueError, match=r"HTTP 404.*--bootstrap"):
            _index.build(
                records_dir,
                tmp_path / "boot-index-refused",
                previous_index=f"{public_url}/missing-bootstrap",
                root_keys=(primary_root, backup_root),
            )
        built_boot = _index.build(
            records_dir,
            tmp_path / "boot-index",
            previous_index=f"{public_url}/missing-bootstrap",
            root_keys=(primary_root, backup_root),
            bootstrap=True,
        )
        assert list(built_boot.tools) == ["demo"]

        from livery.toolroom import Artifact, SignatureError

        mutated_dir = tmp_path / "mutated-records"
        Record(
            "demo",
            kind="download",
            hosts=("linux-x64",),
            layout=Layout(entry_points=("demo",), paths=(".",)),
            deltas=(
                RecordDelta(
                    1,
                    "1.2.3",
                    "2026-01-01",
                    {
                        "linux-x64": Artifact(
                            url="https://example.invalid/demo.tar.gz",
                            sha256="a" * 64,
                        )
                    },
                    surface=Surface(("Linux",), 1, "Demo tool."),
                    published_at="2026-01-01T00:00:00Z",
                ),
            ),
        ).save(mutated_dir)
        # First publish the download-record index to the fake R2 server under /dl.
        dl_index = tmp_path / "dl-index"
        _index.build(mutated_dir, dl_index)
        _publish_entry.sign_and_publish_index(
            dl_index,
            bucket="tools-livery-sh",
            prefix="dl",
            keys_path=keys_file,
            root_keys=(primary_root, backup_root),
            api_base=api_base,
        )
        # Unchanged record against live HTTP URL succeeds with trusted root keys
        # and refuses when verified against an untrusted root key.
        _index.build(
            mutated_dir,
            tmp_path / "dl-index-2",
            previous_index=f"{public_url}/dl",
            root_keys=(primary_root, backup_root),
        )
        _, bogus_root = generate_keypair()
        with pytest.raises(SignatureError):
            _index.build(
                mutated_dir,
                tmp_path / "dl-index-untrusted",
                previous_index=f"{public_url}/dl",
                root_keys=bogus_root,
            )
        # Mutating the artifact SHA-256 against the live HTTP URL refuses.
        Record(
            "demo",
            kind="download",
            hosts=("linux-x64",),
            layout=Layout(entry_points=("demo",), paths=(".",)),
            deltas=(
                RecordDelta(
                    1,
                    "1.2.3",
                    "2026-01-01",
                    {
                        "linux-x64": Artifact(
                            url="https://example.invalid/demo.tar.gz",
                            sha256="b" * 64,
                        )
                    },
                    surface=Surface(("Linux",), 1, "Demo tool."),
                    published_at="2026-01-01T00:00:00Z",
                ),
            ),
        ).save(mutated_dir)
        with pytest.raises(_index.ImmutabilityError, match="immutable"):
            _index.build(
                mutated_dir,
                tmp_path / "dl-index-3",
                previous_index=f"{public_url}/dl",
                root_keys=(primary_root, backup_root),
            )


def test_published_digests_from_url_sends_explicit_user_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import urllib.request

    from livery.toolroom import sign_document
    from livery.toolroom_registry import _index

    seed, pub = generate_keypair()
    signed_ptr = sign_document(
        {
            "schema": 1,
            "role": ROLE_POINTER,
            "version": 1,
            "expires": "2099-01-01T00:00:00Z",
            "tools": {},
        },
        seed,
    )
    seen_headers: list[dict[str, str]] = []

    def _fake_urlopen(req: object, timeout: float = 0) -> io.BytesIO:
        del timeout
        assert isinstance(req, urllib.request.Request)
        seen_headers.append(dict(req.header_items()))
        return io.BytesIO(signed_ptr)

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    assert (
        _index._published_digests_from_url(
            "https://tools.example.test", {}, root_keys=pub
        )
        == {}
    )
    assert len(seen_headers) == 1
    assert seen_headers[0].get("User-agent", "").startswith("livery-toolroom-registry/")


def test_cloudflare_child_env_allowlists_and_excludes_signing_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cloudflare R2 child subprocess gets an allowlisted env with no signing seed."""
    parent_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/runner",
        "TMPDIR": "/tmp",
        "LC_ALL": "C.UTF-8",
        "SSL_CERT_FILE": "/etc/ssl/certs/ca-bundle.crt",
        "HTTPS_PROXY": "http://proxy.internal:8080",
        "CLOUDFLARE_R2_TOKEN": "cf-r2-secret",
        "CLOUDFLARE_API_TOKEN": "cf-api-secret",
        "CLOUDFLARE_ACCOUNT_ID": "acct-123",
        "TOOLROOM_SIGNING_SEED": "deadbeef" * 8,
        "FORGE_ADMIN_TOKEN": "ghp_admin_secret",
        "PYPI_TOKEN": "pypi-secret",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
    }
    child_env = _publish_entry._cloudflare_child_env(parent_env)
    assert child_env["CLOUDFLARE_R2_TOKEN"] == "cf-r2-secret"
    assert child_env["CLOUDFLARE_API_TOKEN"] == "cf-api-secret"
    assert child_env["CLOUDFLARE_ACCOUNT_ID"] == "acct-123"
    assert child_env["PATH"] == "/usr/bin:/bin"
    assert child_env["HOME"] == "/home/runner"
    assert child_env["LC_ALL"] == "C.UTF-8"
    assert child_env["SSL_CERT_FILE"] == "/etc/ssl/certs/ca-bundle.crt"
    assert child_env["HTTPS_PROXY"] == "http://proxy.internal:8080"
    assert child_env["PYTHONUTF8"] == "1"
    for forbidden in (
        "TOOLROOM_SIGNING_SEED",
        "FORGE_ADMIN_TOKEN",
        "PYPI_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
    ):
        assert forbidden not in child_env

    # Verify sign_and_publish_index passes the allowlisted env to subprocess.run.
    seed, pub = generate_keypair()
    index_dir = tmp_path / "idx"
    index_dir.mkdir()
    (index_dir / POINTER).write_bytes(
        encode_envelope(encode_pointer_payload(tools={}, version=1))
    )
    spawn_env = {**parent_env, "TOOLROOM_SIGNING_SEED": seed.hex()}
    captured_envs: list[dict[str, str]] = []

    def _fake_run(
        cmd: list[str], *, env: dict[str, str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        captured_envs.append(dict(env))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    _publish_entry.sign_and_publish_index(
        index_dir,
        bucket="tools-bucket",
        root_keys=pub,
        dry_run=True,
        environ=spawn_env,
    )
    assert len(captured_envs) == 1
    assert "TOOLROOM_SIGNING_SEED" not in captured_envs[0]
    assert "FORGE_ADMIN_TOKEN" not in captured_envs[0]
    assert captured_envs[0]["CLOUDFLARE_R2_TOKEN"] == "cf-r2-secret"


def test_phase_t3_keygen_git_guard_delegate_append_and_expiry_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Keygen git guard, delegate --append verification/versioning, and expiry gate."""
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from livery.toolroom import DelegatedKey, sign_keys_document

    # 1. index_keygen refuses destinations inside a git repository.
    git_repo = tmp_path / "repo"
    (git_repo / ".git").mkdir(parents=True)
    with pytest.raises(Failed, match="inside git repository"):
        _tasks.index_keygen(out=str(git_repo / "sub" / "seed.hex"))

    # 2. index_delegate validates --expires BEFORE invoking ssh-keygen,
    #    refuses tampered keys.cbor on --append, bumps version, and prints keys.
    root_seed, root_pub = generate_keypair()
    ci1_seed, ci1_pub = generate_keypair()
    _ci2_seed, ci2_pub = generate_keypair()
    _rogue_seed, rogue_pub = generate_keypair()
    monkeypatch.setenv("ROOT_SEED_T3", root_seed.hex())

    ssh_calls: list[list[str]] = []

    def _never_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        ssh_calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="should not run")

    monkeypatch.setattr(subprocess, "run", _never_run)
    with pytest.raises(Failed, match="RFC 3339 UTC"):
        _tasks.index_delegate(
            public_key=ci1_pub,
            expires="2099-01-01",
            out=str(tmp_path / "k.cbor"),
            root_ssh_key="ssh-ed25519 AAAA",
        )
    assert ssh_calls == []
    with pytest.raises(Failed, match="already expired"):
        _tasks.index_delegate(
            public_key=ci1_pub,
            expires="2020-01-01T00:00:00Z",
            out=str(tmp_path / "k.cbor"),
            root_ssh_key="ssh-ed25519 AAAA",
        )
    assert ssh_calls == []

    keys_path = tmp_path / "keys.cbor"
    _tasks.index_delegate(
        public_key=ci1_pub,
        expires="2099-01-01T00:00:00Z",
        out=str(keys_path),
        root_seed_env="ROOT_SEED_T3",
    )
    out1 = capsys.readouterr().out
    assert key_id(ci1_pub) in out1
    assert "2099-01-01T00:00:00Z" in out1
    payload1, sigs1 = decode_envelope(keys_path.read_bytes())
    doc1 = decode_keys_payload(payload1)
    assert doc1["version"] == 1

    # Tampering with keys.cbor causes --append to refuse before copying or signing!
    tampered = dict(doc1)
    tampered["keys"] = [
        *doc1["keys"],
        {
            "key": rogue_pub,
            "keyid": key_id(rogue_pub),
            "expires": "2099-01-01T00:00:00Z",
            "role": ROLE_POINTER,
        },
    ]
    tampered_path = tmp_path / "tampered-keys.cbor"
    tampered_path.write_bytes(encode_envelope(cbor.encode(tampered), sigs1))
    with pytest.raises(Failed, match="refusing --append on untrusted or tampered"):
        _tasks.index_delegate(
            public_key=ci2_pub,
            expires="2099-06-01T00:00:00Z",
            out=str(tampered_path),
            root_seed_env="ROOT_SEED_T3",
            append=True,
        )

    # Valid --append verifies existing keys.cbor, keeps ci1, adds ci2, bumps version.
    _tasks.index_delegate(
        public_key=ci2_pub,
        expires="2099-06-01T00:00:00Z",
        out=str(keys_path),
        root_seed_env="ROOT_SEED_T3",
        append=True,
        root_key=root_pub,
    )
    out2 = capsys.readouterr().out
    assert key_id(ci1_pub) in out2 and key_id(ci2_pub) in out2
    raw2 = keys_path.read_bytes()
    payload2, _sigs2 = decode_envelope(raw2)
    doc2 = decode_keys_payload(payload2)
    assert doc2["version"] == 2
    assert set(verify_keys_document(raw2, root_pub, min_version=2)) == {
        key_id(ci1_pub),
        key_id(ci2_pub),
    }

    # 3. _index.build stamps monotonic version (1 -> 2) and signed expires, and
    #    _publish_entry stamps version + 30d expires before signing.
    records_dir = tmp_path / "records"
    Record(
        "demo",
        kind="pypi",
        layout=Layout(entry_points=("demo",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {},
                surface=Surface(("Linux",), 1, "Demo."),
                published_at="2026-01-01T00:00:00Z",
            ),
        ),
    ).save(records_dir)
    idx1 = tmp_path / "idx1"
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    _index.build(records_dir, idx1, sign_seed=ci1_seed, now=fixed_now)
    ptr1_payload, _ = decode_envelope((idx1 / POINTER).read_bytes())
    ptr1 = decode_pointer_payload(ptr1_payload)
    assert ptr1["version"] == 1
    assert ptr1["expires"] == "2026-07-01T12:00:00Z"

    idx2 = tmp_path / "idx2"
    _index.build(
        records_dir,
        idx2,
        previous_index=idx1,
        sign_seed=ci1_seed,
        now=fixed_now,
    )
    ptr2_payload, _ = decode_envelope((idx2 / POINTER).read_bytes())
    ptr2 = decode_pointer_payload(ptr2_payload)
    assert ptr2["version"] == 2
    assert ptr2["expires"] == "2026-07-01T12:00:00Z"

    # _publish_entry stamps expires (30d TTL) and preserves version when signing.
    idx3 = tmp_path / "idx3"
    _index.build(records_dir, idx3, previous_index=idx2)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd, 0, stdout="ok\n", stderr=""
        ),
    )
    _publish_entry.sign_and_publish_index(
        idx3,
        bucket="tools-bucket",
        keys_path=keys_path,
        root_keys=root_pub,
        environ={"TOOLROOM_SIGNING_SEED": ci1_seed.hex()},
        now=fixed_now,
    )
    ptr3_payload, _ = decode_envelope((idx3 / POINTER).read_bytes())
    ptr3 = decode_pointer_payload(ptr3_payload)
    assert ptr3["version"] == 3
    assert ptr3["expires"] == "2026-07-01T12:00:00Z"

    # 4. Key-expiry gate check fails within 30 days, passes beyond 30 days, and
    #    fails on tampered signatures or missing file.
    near_exp = (fixed_now + timedelta(days=29)).strftime("%Y-%m-%dT%H:%M:%SZ")
    safe_exp = (fixed_now + timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%SZ")
    near_keys = tmp_path / "near-keys.cbor"
    safe_keys = tmp_path / "safe-keys.cbor"
    near_keys.write_bytes(
        sign_keys_document(
            root_seed, [DelegatedKey(ci1_pub, expires=near_exp)], version=1
        )
    )
    safe_keys.write_bytes(
        sign_keys_document(
            root_seed, [DelegatedKey(ci1_pub, expires=safe_exp)], version=1
        )
    )
    assert (
        _tasks.validate_index_keys_file(safe_keys, root_keys=root_pub, now=fixed_now)
        == []
    )
    near_problems = _tasks.validate_index_keys_file(
        near_keys, root_keys=root_pub, now=fixed_now
    )
    assert len(near_problems) == 1 and "below 30-day gate floor" in near_problems[0]
    tampered_problems = _tasks.validate_index_keys_file(
        tampered_path, root_keys=root_pub, now=fixed_now
    )
    assert (
        len(tampered_problems) == 1
        and "invalid ed25519 signature" in tampered_problems[0]
    )

    # Gate step check_index_keys reads [toolroom-publish] keys + root-key.
    gate_ws = tmp_path / "gate-ws"
    gate_ws.mkdir()
    (gate_ws / "keys.cbor").write_bytes(safe_keys.read_bytes())
    (gate_ws / "workshop.toml").write_text(
        f'[toolroom-publish]\nkeys = "keys.cbor"\nroot-key = "{root_pub}"\n',
        encoding="utf-8",
    )
    # Using a real future key passes check_index_keys; near-expiry key fails it.
    (gate_ws / "keys.cbor").write_bytes(keys_path.read_bytes())
    _tasks.check_index_keys(SimpleNamespace(root=gate_ws))
    (gate_ws / "keys.cbor").write_bytes(near_keys.read_bytes())
    with pytest.raises(Failed, match="toolroom index keys check failed"):
        _tasks.check_index_keys(SimpleNamespace(root=gate_ws))


def test_phase_t4_immutability_ledger_gate_yank_and_non_leaking_build_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Immutability ledger, yank, and relative build.json enforce Phase T4 rules."""
    from types import SimpleNamespace

    from livery.toolroom import BUILD_FILE, Artifact, build_current

    sha_a = "a" * 64
    sha_b = "b" * 64
    ws = tmp_path / "ws"
    records_dir = ws / "packages" / "toolroom-registry" / "records"
    ledger_path = ws / "packages" / "toolroom-registry" / _index.IMMUTABILITY_LEDGER

    def make_rec(
        sha: str = sha_a,
        *,
        version: str = "1.0.0",
        published_at: str = "2026-06-01T00:00:00Z",
        extra_v2: bool = False,
    ) -> Record:
        deltas = [
            RecordDelta(
                1,
                version,
                "2026-06-01",
                {"linux-x64": Artifact("https://example.invalid/demo-1.zip", sha)},
                published_at=published_at,
            )
        ]
        if extra_v2:
            deltas.append(
                RecordDelta(
                    2,
                    "2.0.0",
                    "2026-06-02",
                    {
                        "linux-x64": Artifact(
                            "https://example.invalid/demo-2.zip", sha_b
                        )
                    },
                    published_at="2026-06-02T00:00:00Z",
                )
            )
        return Record(
            "demo",
            kind="download",
            hosts=("linux-x64",),
            layout=Layout(entry_points=("demo",), paths=(".",)),
            deltas=tuple(deltas),
        )

    make_rec().save(records_dir)

    # 1. Gate fails before ledger exists, succeeds once ledger is synced.
    monkeypatch.setattr(_tasks, "_RECORDS", records_dir)
    assert _index.validate_immutability_ledger(records_dir, ledger_path)
    out = _tasks.index_ledger()
    assert out == {"added": 1, "total": 1}
    assert _index.validate_immutability_ledger(records_dir, ledger_path) == []
    _tasks.check_index_immutability(SimpleNamespace(root=ws))
    assert _tasks.index_ledger(check=True) == {"added": 0, "total": 1}

    # 2. In-place SHA-256 mutation fails gate, ledger sync, and index build.
    make_rec(sha=sha_b).save(records_dir)
    problems = _index.validate_immutability_ledger(records_dir, ledger_path)
    assert len(problems) == 1 and "immutable" in problems[0]
    with pytest.raises(Failed, match="toolroom immutability check failed"):
        _tasks.check_index_immutability(SimpleNamespace(root=ws))
    with pytest.raises(_index.ImmutabilityError, match="immutable"):
        _index.build(records_dir, ws / "dist" / "idx")

    # 3. Delete-then-readd with different bytes STILL caught by append-only ledger!
    (records_dir / "demo.jsonl").unlink()
    assert _index.validate_immutability_ledger(records_dir, ledger_path) == []
    make_rec(sha=sha_b).save(records_dir)
    problems_readd = _index.validate_immutability_ledger(records_dir, ledger_path)
    assert len(problems_readd) == 1 and "immutable" in problems_readd[0]

    # 4. published_at tampering is caught by gate.
    make_rec(sha=sha_a, published_at="2020-01-01T00:00:00Z").save(records_dir)
    problems_ts = _index.validate_immutability_ledger(records_dir, ledger_path)
    assert len(problems_ts) == 1 and "published_at is immutable" in problems_ts[0]

    # 5. Baseline append-only check catches deletion of an existing ledger line.
    make_rec(sha=sha_a).save(records_dir)
    baseline = _index.read_immutability_ledger(ledger_path)
    ledger_path.write_text("", encoding="utf-8")
    problems_del = _index.validate_immutability_ledger(
        records_dir, ledger_path, baseline_entries=baseline
    )
    assert any("was removed" in p for p in problems_del)
    # Restore ledger cleanly.
    _index.sync_immutability_ledger(records_dir, ledger_path)

    # 6. fm toolroom.yank marks yanked without altering digest; ledger stays green.
    with pytest.raises(Failed, match="--reason must be non-empty"):
        _tasks.tools_yank("demo", "1.0.0", "   ")
    with pytest.raises(Failed, match="no record of missing"):
        _tasks.tools_yank("missing", "1.0.0", "CVE-2026-0001")
    with pytest.raises(Failed, match=r"does not track version 9\.9\.9"):
        _tasks.tools_yank("demo", "9.9.9", "CVE-2026-0001")
    _tasks.tools_yank("demo", "1.0.0", "CVE-2026-1234 compromised binary")
    assert (
        "yanked demo 1.0.0: CVE-2026-1234 compromised binary" in capsys.readouterr().out
    )
    reloaded = Record.load(records_dir / "demo.jsonl")
    assert reloaded.delta_for("1.0.0").yanked == "CVE-2026-1234 compromised binary"
    assert reloaded.delta_for("1.0.0").artifacts["linux-x64"].sha256 == sha_a
    assert _index.validate_immutability_ledger(records_dir, ledger_path) == []

    # 7. build.json never leaks absolute host paths and still satisfies build_current.
    idx_dir = ws / "dist" / "tools-index"
    _index.build(records_dir, idx_dir)
    build_meta = json.loads((idx_dir / BUILD_FILE).read_text(encoding="utf-8"))
    rec_path = build_meta["records"].get("path", "")
    assert not Path(rec_path).is_absolute()
    assert rec_path == "../../packages/toolroom-registry/records"
    assert build_current(idx_dir) is True
    assert build_current(idx_dir, records=records_dir) is True

    # Outside a shared local ancestor, _safe_relative_records_path omits path.
    assert _index._safe_relative_records_path(records_dir, Path("/")) is None
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    assert (
        _index._safe_relative_records_path(fake_home / "a" / "r", fake_home / "b" / "i")
        is None
    )

    # 8. Ledger parser, baseline mutation, sync conflict, and gate contract paths.
    for bad_line in (
        "{not json\n",
        "[]\n",
        '{"tool": "", "version": "1", "host": "h", "sha256": "' + sha_a + '"}\n',
        '{"tool": "t", "version": "1", "host": "h", "sha256": "short"}\n',
        '{"tool": "t", "version": "1", "host": "h", "sha256": "'
        + sha_a
        + '", "published_at": 123}\n',
    ):
        with pytest.raises(_index.ImmutabilityError):
            _index.parse_immutability_ledger("\n" + bad_line)

    dup_conflict = (
        json.dumps(
            {
                "tool": "t",
                "version": "1",
                "host": "linux-x64",
                "sha256": sha_a,
                "published_at": "",
            }
        )
        + "\n"
        + json.dumps(
            {
                "tool": "t",
                "version": "1",
                "host": "linux-x64",
                "sha256": sha_b,
                "published_at": "",
            }
        )
        + "\n"
    )
    with pytest.raises(_index.ImmutabilityError, match="conflicting duplicate"):
        _index.parse_immutability_ledger(dup_conflict)
    with pytest.raises(_index.ImmutabilityError, match="cannot read ledger"):
        _index.read_immutability_ledger(tmp_path / "missing-ledger.jsonl")

    # Malformed ledger reported cleanly by validate_immutability_ledger.
    bad_ledger = tmp_path / "bad-ledger.jsonl"
    bad_ledger.write_text("{bad\n", encoding="utf-8")
    assert _index.validate_immutability_ledger(records_dir, bad_ledger)

    # Baseline digest & published_at mutation checks.
    mutated_base_sha = {
        ("demo", "1.0.0", "linux-x64"): _index.LedgerEntry(
            "demo", "1.0.0", "linux-x64", sha_b, "2026-06-01T00:00:00Z"
        )
    }
    assert any(
        "ledger digest" in p
        for p in _index.validate_immutability_ledger(
            records_dir, ledger_path, baseline_entries=mutated_base_sha
        )
    )
    mutated_base_ts = {
        ("demo", "1.0.0", "linux-x64"): _index.LedgerEntry(
            "demo", "1.0.0", "linux-x64", sha_a, "2025-01-01T00:00:00Z"
        )
    }
    assert any(
        "ledger published_at" in p
        for p in _index.validate_immutability_ledger(
            records_dir, ledger_path, baseline_entries=mutated_base_ts
        )
    )

    # sync_immutability_ledger & _check_ledger_immutability refuse conflicts.
    make_rec(sha=sha_b).save(records_dir)
    with pytest.raises(_index.ImmutabilityError, match="digest is immutable"):
        _index.sync_immutability_ledger(records_dir, ledger_path)
    with pytest.raises(Failed, match="digest is immutable"):
        _tasks.index_ledger()
    with pytest.raises(Failed, match="toolroom immutability check failed"):
        _tasks.index_ledger(check=True)
    make_rec(sha=sha_a, published_at="2025-01-01T00:00:00Z").save(records_dir)
    with pytest.raises(_index.ImmutabilityError, match="published_at is immutable"):
        _index.sync_immutability_ledger(records_dir, ledger_path)
    with pytest.raises(_index.ImmutabilityError, match="published_at is immutable"):
        _index.build(records_dir, ws / "dist" / "ts-fail")

    # Restored + new version v2 appends cleanly and gate passes via [toolroom-publish].
    make_rec(sha=sha_a, extra_v2=True).save(records_dir)
    assert any(
        "not yet recorded" in p
        for p in _index.validate_immutability_ledger(records_dir, ledger_path)
    )
    _tasks._maybe_sync_ledger(records_dir)
    assert _index.validate_immutability_ledger(records_dir, ledger_path) == []

    (ws / "workshop.toml").write_text(
        "[toolroom-publish]\n"
        'immutability = "packages/toolroom-registry/immutability.jsonl"\n',
        encoding="utf-8",
    )
    _tasks.check_index_immutability(SimpleNamespace(root=ws))
    # Consumer workspace with no ledger skips silently.
    empty_ws = tmp_path / "consumer-ws"
    empty_ws.mkdir()
    _tasks.check_index_immutability(SimpleNamespace(root=empty_ws))


def test_sign_and_publish_unions_remote_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """sign_and_publish_index unions live listing.cbor unless delete_stale=True."""
    seed, pub = generate_keypair()
    local_listing = TierListing(
        store_id=b"\x01" * 16,
        packs=("pack-b.idx", "pack-c.idx"),
        loose=(b"\x02" * 32, b"\x04" * 32),
    )
    remote_listing = TierListing(
        store_id=b"\x99" * 16,
        packs=("pack-a.idx", "pack-b.idx"),
        loose=(b"\x01" * 32, b"\x02" * 32),
    )
    response_mode: dict[str, Any] = {"status": 200, "body": remote_listing.encode()}
    seen_paths: list[str] = []

    class _ListingHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def do_GET(self) -> None:
            seen_paths.append(self.path)
            status = response_mode["status"]
            assert isinstance(status, int)
            if status != 200:
                self.send_response(status)
                self.end_headers()
                return
            body = response_mode["body"]
            assert isinstance(body, bytes)
            self.send_response(200)
            self.send_header("Content-Type", "application/cbor")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ListingHandler)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    index_url = f"http://127.0.0.1:{server.server_port}/idx"

    def _make_index(name: str) -> Path:
        target = tmp_path / name
        target.mkdir()
        (target / POINTER).write_bytes(
            encode_envelope(
                encode_pointer_payload(
                    tools={}, version=1, expires="2099-01-01T00:00:00Z"
                )
            )
        )
        (target / "listing.cbor").write_bytes(local_listing.encode())
        return target

    uploaded_listings: list[bytes] = []

    def _fake_upload(
        cmd: list[str], *, env: dict[str, str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        del env
        target = current_target["path"]
        uploaded_listings.append((target / "listing.cbor").read_bytes())
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    current_target: dict[str, Path] = {}
    monkeypatch.setattr(subprocess, "run", _fake_upload)
    env = {"TOOLROOM_SIGNING_SEED": seed.hex()}

    try:
        # 1. delete_stale=False + HTTP 200 -> unions sorted unique packs and loose.
        idx_200 = _make_index("idx-200")
        current_target["path"] = idx_200
        seen_paths.clear()
        uploaded_listings.clear()
        _publish_entry.sign_and_publish_index(
            idx_200,
            bucket="tools-bucket",
            root_keys=pub,
            index_url=index_url,
            delete_stale=False,
            environ=env,
        )
        assert seen_paths == ["/idx/listing.cbor"]
        assert len(uploaded_listings) == 1
        merged = TierListing.decode(uploaded_listings[0])
        assert merged.store_id == local_listing.store_id
        assert merged.packs == ("pack-a.idx", "pack-b.idx", "pack-c.idx")
        assert merged.loose == (b"\x01" * 32, b"\x02" * 32, b"\x04" * 32)
        assert (idx_200 / "listing.cbor").read_bytes() == uploaded_listings[0]

        # 2. delete_stale=False + HTTP 404 leaves local listing.cbor intact.
        response_mode["status"] = 404
        idx_404 = _make_index("idx-404")
        current_target["path"] = idx_404
        seen_paths.clear()
        uploaded_listings.clear()
        _publish_entry.sign_and_publish_index(
            idx_404,
            bucket="tools-bucket",
            root_keys=pub,
            index_url=index_url,
            delete_stale=False,
            environ=env,
        )
        assert seen_paths == ["/idx/listing.cbor"]
        assert uploaded_listings == [local_listing.encode()]
        assert (idx_404 / "listing.cbor").read_bytes() == local_listing.encode()

        # 3. delete_stale=False + HTTP 500 -> fails cleanly naming HTTP 500.
        response_mode["status"] = 500
        idx_500 = _make_index("idx-500")
        current_target["path"] = idx_500
        seen_paths.clear()
        uploaded_listings.clear()
        with pytest.raises(Failed, match="HTTP 500"):
            _publish_entry.sign_and_publish_index(
                idx_500,
                bucket="tools-bucket",
                root_keys=pub,
                index_url=index_url,
                delete_stale=False,
                environ=env,
            )
        assert seen_paths == ["/idx/listing.cbor"]
        assert uploaded_listings == []
        assert (idx_500 / "listing.cbor").read_bytes() == local_listing.encode()

        # 4. delete_stale=True refuses empty prefix by default, succeeds with prefix
        #    (or allow_root_delete=True), and skips fetching remote listing.cbor.
        response_mode["status"] = 500
        idx_stale = _make_index("idx-stale")
        current_target["path"] = idx_stale
        seen_paths.clear()
        uploaded_listings.clear()
        with pytest.raises(Failed, match="refusing delete-stale with empty prefix"):
            _publish_entry.sign_and_publish_index(
                idx_stale,
                bucket="tools-bucket",
                root_keys=pub,
                index_url=index_url,
                delete_stale=True,
                environ=env,
            )
        _publish_entry.sign_and_publish_index(
            idx_stale,
            bucket="tools-bucket",
            prefix="idx",
            root_keys=pub,
            index_url=index_url,
            delete_stale=True,
            environ=env,
        )
        assert seen_paths == []
        assert uploaded_listings == [local_listing.encode()]
        assert (idx_stale / "listing.cbor").read_bytes() == local_listing.encode()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_delete_stale_prunes_unreferenced_and_superseded_packs_and_allow_root_delete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`delete_stale=True` prunes historical/subset packs and enforces root opt-in."""
    import struct

    seed, pub = generate_keypair()

    # Edge cases on _pack_idx_digests (short / bad magic / truncated count).
    assert _publish_entry._pack_idx_digests(b"short") == set()
    bad_count = (
        b"SRPIDX\x00\x01\x00\x00\x00\x00"
        + struct.pack(">I", 99)
        + b"\x00" * (32 + 256 * 4 + 64)
    )
    assert _publish_entry._pack_idx_digests(bad_count) == set()

    from toolroom_registry_readings import history, reading

    rec_dir = tmp_path / "records"
    history(
        "alpha",
        ("1.0.0", "2026-01-01", reading("alpha_flag"), ["Linux"]),
    ).save(rec_dir)
    history(
        "beta",
        ("1.0.0", "2026-01-01", reading("beta_flag"), ["Linux"]),
    ).save(rec_dir)

    idx_dir = tmp_path / "index"
    _index.build(rec_dir, idx_dir)
    initial_packs = {p.name for p in (idx_dir / "objects" / "pack").glob("*.pack")}
    assert len(initial_packs) == 3  # 1 core + 2 surface packs

    state = _FakeR2Bucket()
    with _fake_r2_and_public_server(state) as (api_base, public_url):
        monkeypatch.setenv("TOOLROOM_SIGNING_SEED", seed.hex())
        monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", state.account_id)
        monkeypatch.setenv("CLOUDFLARE_API_TOKEN", state.token)

        # Publish v1 under prefix "v1" with delete_stale=True (clean single-build path).
        _publish_entry.sign_and_publish_index(
            idx_dir,
            bucket="tools-livery-sh",
            prefix="v1",
            root_keys=pub,
            delete_stale=True,
            api_base=api_base,
        )
        r2_packs_v1 = {
            k.rsplit("/", 1)[-1]
            for k in state.objects
            if k.startswith("v1/objects/pack/") and k.endswith(".pack")
        }
        assert r2_packs_v1 == initial_packs

        # Update beta in-place (creating a superseded beta v1 subset pack in idx_dir)
        # and drop alpha (creating a completely unreferenced alpha pack in idx_dir).
        (rec_dir / "alpha.jsonl").unlink()
        history(
            "beta",
            ("1.0.0", "2026-01-01", reading("beta_flag"), ["Linux"]),
            ("1.1.0", "2026-02-01", reading("beta_flag", "gamma_flag"), ["Linux"]),
        ).save(rec_dir)
        _index.build(rec_dir, idx_dir)
        pre_prune_packs = {
            p.name for p in (idx_dir / "objects" / "pack").glob("*.pack")
        }
        assert len(pre_prune_packs) > 2

        # Publish v2 with delete_stale=True -> prunes both alpha's dead pack and beta's
        # superseded v1 subset pack locally, in listing.cbor, and on R2!
        _publish_entry.sign_and_publish_index(
            idx_dir,
            bucket="tools-livery-sh",
            prefix="v1",
            root_keys=pub,
            delete_stale=True,
            api_base=api_base,
        )
        post_prune_packs = {
            p.name for p in (idx_dir / "objects" / "pack").glob("*.pack")
        }
        assert post_prune_packs < pre_prune_packs
        live_listing = TierListing.decode(state.objects["v1/listing.cbor"][0])
        assert set(live_listing.packs) == post_prune_packs
        r2_packs_v2 = {
            k.rsplit("/", 1)[-1]
            for k in state.objects
            if k.startswith("v1/objects/pack/") and k.endswith(".pack")
        }
        assert r2_packs_v2 == post_prune_packs

        # Consumer verifies and reads the pruned index cleanly over HTTP.
        cat = Catalogue.of_index(
            f"{public_url}/v1",
            home=Home(tmp_path / "consumer-home"),
            index_key=pub,
        )
        assert list(cat.tools) == ["beta"]
        assert cat.observation("beta", "1.0.0").help == "A demo tool."
        assert "gamma_flag" in dict(
            cat.observation("beta", "1.1.0").verbs[""]["options"]
        )

        # CLI --delete-stale at bucket root succeeds when --allow-root-delete is passed.
        assert (
            _publish_entry.main(
                [
                    "--root",
                    str(tmp_path),
                    "--index",
                    str(idx_dir),
                    "--bucket",
                    "tools-livery-sh",
                    "--root-key",
                    pub,
                    "--delete-stale",
                    "--allow-root-delete",
                    "--api-base",
                    api_base,
                ]
            )
            == 0
        )
