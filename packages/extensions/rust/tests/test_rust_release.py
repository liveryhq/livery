"""Phase 11 tests: Cargo registries, stamp, isolated build/prove, and Tier-1 publish."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.client import HTTPMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import livery.footman as footman
from livery import git
from livery.extensions.rust import (
    _answers,
    _cargo_registry,
    _manifest,
    _publish,
    _release,
    _steps,
    _toolchain,
    _workspace,
)
from livery.footman import Failed
from livery.forge import ForgeError
from livery.forge.testing import FakeForge
from livery.toolroom.env import Home, Record, Store, StoreError, resolve
from livery.workshop import (
    Package,
    PhaseContext,
    RegistryTarget,
    build_release_dists,
    resolve_registries,
)
from livery.workshop import _steps as step_registry
from livery.workshop._publish import isolated_publish_wave
from livery.workshop._steps import StepRecord

REPO_ROOT = Path(__file__).resolve().parents[4]

BASE_WS = """\
[workspace]
name = "acme"
description = "Acme Rust workspace."
namespace = "acme"
authors = [{ name = "Acme", email = "dev@acme.test" }]
copyright-year = "2026"
extensions = ["rust"]
"""


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_AUTHOR_NAME"] = "Test"
    env["GIT_AUTHOR_EMAIL"] = "test@acme.invalid"
    env["GIT_COMMITTER_NAME"] = "Test"
    env["GIT_COMMITTER_EMAIL"] = "test@acme.invalid"
    return env


def _init_git(root: Path) -> None:
    env = _git_env()
    git.run(root, "init", "-q", "--initial-branch=main", env=env)
    git.run(root, "config", "user.name", "Test", env=env)
    git.run(root, "config", "user.email", "test@acme.invalid", env=env)
    git.run(root, "config", "commit.gpgsign", "false", env=env)
    git.run(root, "config", "tag.gpgsign", "false", env=env)


def _commit_all(root: Path, message: str = "chore: init") -> str:
    env = _git_env()
    git.run(root, "add", "--all", env=env)
    git.run(
        root,
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        message,
        env=env,
    )
    return git.head_sha(root)


def _add_bare_origin(tmp_path: Path, root: Path) -> Path:
    bare = tmp_path / "origin.git"
    env = _git_env()
    git.run(tmp_path, "init", "--bare", "-q", str(bare), env=env)
    git.run(root, "remote", "add", "origin", str(bare), env=env)
    git.run(root, "push", "-q", "-u", "origin", "main", env=env)
    return bare


def _make_crate(
    pkg_dir: Path,
    *,
    crate_name: str,
    version: str = "0.1.0",
    lib_rs: str = "pub fn hello() -> i32 { 42 }\n",
    extra_toml: str = "",
    readme: str | None = None,
    test_rs: str | None = None,
) -> None:
    (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
    readme_line = f'readme = "{readme}"\n' if readme else ""
    (pkg_dir / "Cargo.toml").write_text(
        f'[package]\nname = "{crate_name}"\n'
        f'version = "{version}"\nedition = "2024"\n{readme_line}{extra_toml}',
        encoding="utf-8",
    )
    (pkg_dir / "src" / "lib.rs").write_text(lib_rs, encoding="utf-8")
    if readme:
        (pkg_dir / readme).write_text(f"# {crate_name}\n", encoding="utf-8")
    if test_rs is not None:
        (pkg_dir / "tests").mkdir(parents=True, exist_ok=True)
        (pkg_dir / "tests" / "smoke.rs").write_text(test_rs, encoding="utf-8")


def _write_fake_crate(
    path: Path,
    *,
    crate_name: str,
    version: str,
    deps_toml: str = "",
    readme: str | None = None,
    lib_rs: str = "pub fn v() -> i32 { 1 }\n",
    test_rs: str | None = None,
    include_cargo_toml: bool = True,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    prefix = f"{crate_name}-{version}"
    with tarfile.open(path, "w:gz") as tf:
        if include_cargo_toml:
            readme_line = f'readme = "{readme}"\n' if readme else ""
            cargo_bytes = (
                f'[package]\nname = "{crate_name}"\n'
                f'version = "{version}"\nedition = "2024"\n'
                f"{readme_line}{deps_toml}"
            ).encode()
            info = tarfile.TarInfo(f"{prefix}/Cargo.toml")
            info.size = len(cargo_bytes)
            tf.addfile(info, io.BytesIO(cargo_bytes))
        lib_bytes = lib_rs.encode("utf-8")
        lib_info = tarfile.TarInfo(f"{prefix}/src/lib.rs")
        lib_info.size = len(lib_bytes)
        tf.addfile(lib_info, io.BytesIO(lib_bytes))
        if readme:
            rm_bytes = f"# {crate_name}\n".encode()
            rm_info = tarfile.TarInfo(f"{prefix}/{readme}")
            rm_info.size = len(rm_bytes)
            tf.addfile(rm_info, io.BytesIO(rm_bytes))
        if test_rs is not None:
            t_bytes = test_rs.encode("utf-8")
            t_info = tarfile.TarInfo(f"{prefix}/tests/smoke.rs")
            t_info.size = len(t_bytes)
            tf.addfile(t_info, io.BytesIO(t_bytes))
    return path


def _try_provision_rust(root: Path, monkeypatch: pytest.MonkeyPatch) -> bool:
    from livery.workshop import store_home

    home: Home = store_home()
    store = Store(home, offline=False)
    record = Record.load(
        REPO_ROOT / "packages" / "toolroom-registry" / "records" / "rust.jsonl"
    )
    deployment = resolve(record, "1.100.1", store.host)
    if deployment is None:
        return False
    try:
        ensured = store.supply("rust", record.kind, "1.100.1", deployment)
    except (StoreError, OSError):
        return False
    receipt_dir = root / ".toolroom" / "receipts"
    receipt_dir.mkdir(parents=True, exist_ok=True)
    receipt = {
        "schema": 1,
        "tool": "rust",
        "version": "1.100.1",
        "host": store.host,
        "kind": "download",
        "mode": "path",
        "deployment": str(deployment.digest()),
        "tool_dir": str(ensured.tool_dir),
        "paths": [str(p) for p in ensured.paths],
        "env": ensured.env,
        "entry_points": list(deployment.entry_points),
        "source": "store",
        "answered": "",
        "stamp": {},
    }
    (receipt_dir / "rust.json").write_text(json.dumps(receipt), encoding="utf-8")
    monkeypatch.setenv("CARGO_HOME", str(root / ".cargo-home"))
    return True


def _fake_http_response(
    status: int, body: bytes, url: str = "http://stub.invalid"
) -> io.BytesIO:
    buf = io.BytesIO(body)
    buf.status = status  # type: ignore[attr-defined]
    buf.url = url  # type: ignore[attr-defined]
    return buf


class _InMemoryCargoServer:
    """In-process Cargo sparse index + /api/v1/crates/new endpoint."""

    def __init__(self, base: str, *, require_auth: bool = False) -> None:
        self.base = base.rstrip("/")
        self.require_auth = require_auth
        self.crates: dict[str, list[dict[str, Any]]] = {}
        self.uploads: list[tuple[str, str, dict[str, Any], bytes]] = []
        self.auth_headers: list[str] = []

    def index_url(self) -> str:
        return f"{self.base}/"

    def handle_get(self, req: urllib.request.Request) -> io.BytesIO:
        url = req.full_url
        prefix = f"{self.base}/"
        rel = url.removeprefix(prefix)
        lower_crate = rel.rsplit("/", 1)[-1]
        rows = self.crates.get(lower_crate)
        if not rows:
            raise urllib.error.HTTPError(
                url, 404, "Not Found", HTTPMessage(), io.BytesIO(b"not found")
            )
        payload = "\n".join(json.dumps(row) for row in rows) + "\n"
        return _fake_http_response(200, payload.encode("utf-8"), url)

    def handle_put(self, req: urllib.request.Request) -> io.BytesIO:
        auth = str(req.get_header("Authorization") or "")
        self.auth_headers.append(auth)
        if self.require_auth and not auth:
            raise urllib.error.HTTPError(
                req.full_url,
                401,
                "Unauthorized",
                HTTPMessage(),
                io.BytesIO(b"missing auth"),
            )
        raw = req.data if isinstance(req.data, bytes) else b""
        meta_len = struct.unpack("<I", raw[:4])[0]
        meta = json.loads(raw[4 : 4 + meta_len].decode("utf-8"))
        crate_len = struct.unpack("<I", raw[4 + meta_len : 8 + meta_len])[0]
        crate_bytes = raw[8 + meta_len : 8 + meta_len + crate_len]
        name = str(meta["name"])
        vers = str(meta["vers"])
        existing = self.crates.setdefault(name.lower(), [])
        if any(row["vers"] == vers for row in existing):
            raise urllib.error.HTTPError(
                req.full_url,
                409,
                "Conflict",
                HTTPMessage(),
                io.BytesIO(b"crate version already exists"),
            )
        cksum = hashlib.sha256(crate_bytes).hexdigest()
        existing.append({"name": name, "vers": vers, "deps": [], "cksum": cksum})
        self.uploads.append((name, vers, meta, crate_bytes))
        return _fake_http_response(200, b'{"ok":true}', req.full_url)


def _step_ctx(
    root: Path,
    package: Package,
    *,
    phase: str,
    step: str,
    fn: Any,
    reads: tuple[str, ...],
    provides: tuple[tuple[str, str], ...],
    given: dict[str, object],
) -> PhaseContext:
    record = StepRecord(
        step,
        phase,
        fn,
        scope="package",
        extension="rust",
        reads=reads,
        provides=provides,
    )
    return PhaseContext(
        root=root,
        package=package,
        phase=phase,
        step=f"{phase}.{step}",
        _steps={f"{phase}.{step}": record},
        _given={phase: given},
    )


@pytest.fixture
def registered_rust() -> Iterator[None]:
    from livery.workshop._extensions import declaration, register_declared

    state = step_registry.snapshot()
    found = declaration("rust")
    assert found is not None
    register_declared("rust", found.additions)
    try:
        yield
    finally:
        step_registry.restore(state)


# --- 1. .cargo/config.toml rendering & queries/answers ------------------------


def test_cargo_config_rendering_private_vs_dual_crates_io(tmp_path: Path) -> None:
    assert _workspace._committed_cargo_registries(tmp_path / "missing") == ()
    ws = tmp_path / "ws"
    ws.mkdir()

    # Invalid TOML & non-dict [registries]
    (ws / "workshop.toml").write_text("not = [valid\n", encoding="utf-8")
    assert _workspace._committed_cargo_registries(ws) == ()
    (ws / "workshop.toml").write_text('registries = "bad"\n', encoding="utf-8")
    assert _workspace._committed_cargo_registries(ws) == ()

    # [registries] source = "forge" on Gitea renders [registries.forge]
    (ws / "workshop.toml").write_text(
        BASE_WS
        + '[forge]\nkind = "gitea"\nowner = "acme"\nurl = "https://git.acme.test"\n'
        + '[registries]\nsource = "forge"\n',
        encoding="utf-8",
    )
    rendered = _workspace.render_cargo_config(ws)
    assert (
        '[registries.forge]\nindex = "sparse+https://git.acme.test/api/packages/acme/cargo/"'
        in rendered
    )

    # No [[registries.cargo]]
    (ws / "workshop.toml").write_text(BASE_WS, encoding="utf-8")
    assert "[registries." not in _workspace.render_cargo_config(ws)

    # Private-only: store="forge" + Artifactory + second URL + releases + invalid/empty
    (ws / "workshop.toml").write_text(
        BASE_WS
        + '[forge]\nkind = "gitea"\nowner = "acme"\nurl = "https://git.acme.test"\n'
        + '[[registries.cargo]]\nstore = "releases"\n'
        + '[[registries.cargo]]\nstore = "forge"\n'
        + '[[registries.cargo]]\nurl = "https://art.acme.test/cargo/index"\n'
        + '[[registries.cargo]]\nurl = "https://kellnr.acme.test/api/v1/crates"\n'
        + '[[registries.cargo]]\nurl = ""\n',
        encoding="utf-8",
    )
    assert _workspace._committed_cargo_registries(ws) == (
        ("forge", "https://git.acme.test/api/packages/acme/cargo/"),
        ("workshop", "https://art.acme.test/cargo/index/"),
        ("workshop-2", "https://kellnr.acme.test/api/v1/crates/"),
    )
    priv_cfg = _workspace.render_cargo_config(ws)
    assert "[registries.forge]" in priv_cfg
    assert "[registries.workshop]" in priv_cfg
    assert "[registries.workshop-2]" in priv_cfg

    # Non-dict entry, non-list cargo entries, and store="forge" without forge URL
    bad_entry_ws = tmp_path / "bad-entry"
    bad_entry_ws.mkdir()
    (bad_entry_ws / "workshop.toml").write_text(
        BASE_WS + "registries = { cargo = [123] }\n", encoding="utf-8"
    )
    assert _workspace._committed_cargo_registries(bad_entry_ws) == ()
    (bad_entry_ws / "workshop.toml").write_text(
        BASE_WS + 'registries = { cargo = "not-a-list" }\n', encoding="utf-8"
    )
    assert _workspace._committed_cargo_registries(bad_entry_ws) == ()
    (bad_entry_ws / "workshop.toml").write_text(
        BASE_WS
        + '[forge]\nkind = "github"\nowner = "acme"\n'
        + '[[registries.cargo]]\nstore = "forge"\n',
        encoding="utf-8",
    )
    assert _workspace._committed_cargo_registries(bad_entry_ws) == ()

    # Dual crates.io + secondary private target emits NO [registries.*]
    (ws / "workshop.toml").write_text(
        BASE_WS
        + '[forge]\nkind = "gitea"\nowner = "acme"\nurl = "https://git.acme.test"\n'
        + '[[registries.cargo]]\nurl = "https://index.crates.io/"\n'
        + 'publish = "https://crates.io"\noidc = true\n'
        + '[[registries.cargo]]\nstore = "forge"\n'
        + '[[registries.cargo]]\nurl = "https://art.acme.test/cargo/index"\n',
        encoding="utf-8",
    )
    assert _workspace._committed_cargo_registries(ws) == ()
    assert "[registries." not in _workspace.render_cargo_config(ws)


def test_answers_distributions_and_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_forge = FakeForge()
    fake_forge.create_repo("acme", "acme", private=False, description="ws")
    fake_repo = fake_forge.repository("acme", "acme")
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _r: fake_repo
    )
    monkeypatch.setattr(
        "livery.workshop._tokens.forge_token", lambda *_a, **_k: ("tok", "env")
    )

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        BASE_WS
        + '[forge]\nkind = "github"\nowner = "acme"\n\n'
        + '[[registries.cargo]]\nstore = "releases"\n'
        + '[[registries.cargo]]\nurl = "https://art.acme.test/index/"\n'
        + 'publish = "https://art.acme.test/pub"\n',
        encoding="utf-8",
    )

    empty_dir = ws / "packages" / "empty"
    empty_dir.mkdir(parents=True)
    empty_pkg = Package(
        empty_dir, "packages/empty", "acme-empty", (), extensions=("rust",)
    )
    assert not _answers.is_cargo_publishable(empty_pkg)
    assert _answers.distributions(empty_pkg) == ()
    assert _answers.registry(empty_pkg) is None

    # Invalid [package] type in Cargo.toml
    bad_dir = ws / "packages" / "bad"
    bad_dir.mkdir(parents=True)
    (bad_dir / "Cargo.toml").write_text('package = "not-a-table"\n', encoding="utf-8")
    bad_pkg = Package(bad_dir, "packages/bad", "acme-bad", (), extensions=("rust",))
    assert not _answers.is_cargo_publishable(bad_pkg)

    # workshop.toml publish = false -> ()
    ws_priv_dir = ws / "packages" / "ws-priv"
    _make_crate(ws_priv_dir, crate_name="ws-priv")
    ws_priv_pkg = Package(
        ws_priv_dir,
        "packages/ws-priv",
        "acme-ws-priv",
        (),
        extensions=("rust",),
        publish=False,
    )
    assert _answers.distributions(ws_priv_pkg) == ()

    # Cargo.toml publish = false and publish = [] -> ()
    for val in ("false", "[]"):
        cdir = ws / "packages" / f"pub-{val.strip('[]')}"
        _make_crate(cdir, crate_name="priv-crate", extra_toml=f"publish = {val}\n")
        cpkg = Package(
            cdir, f"packages/{cdir.name}", cdir.name, (), extensions=("rust",)
        )
        assert not _answers.is_cargo_publishable(cpkg)
        assert _answers.distributions(cpkg) == ()

    # Publishable crate whose package.name != crate_name -> CompositeRegistry + aliases
    pub_dir = ws / "packages" / "core"
    _make_crate(pub_dir, crate_name="core-rs")
    pub_pkg = Package(pub_dir, "packages/core", "acme-core", (), extensions=("rust",))
    assert _answers.distributions(pub_pkg) == (("cargo", "core-rs"),)
    probe = _answers.registry(pub_pkg)
    assert probe is not None
    assert type(probe).__name__ == "CompositeRegistry"

    # Single target fallback
    (ws / "workshop.toml").write_text(
        BASE_WS
        + '[forge]\nkind = "github"\nowner = "acme"\n\n'
        + '[[registries.cargo]]\nstore = "releases"\n',
        encoding="utf-8",
    )
    single_probe = _answers.registry(pub_pkg)
    assert single_probe is not None and type(single_probe).__name__ == "ReleaseRegistry"


# --- 2. Pure-stdlib Cargo sparse index, SemVer, OIDC, upload, local-registry -


def test_cargo_registry_helpers_sparse_semver_oidc_and_put(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _cargo_registry.is_crates_io_url("https://crates.io/api")
    assert _cargo_registry.is_crates_io_url("https://index.crates.io/")
    assert not _cargo_registry.is_crates_io_url("https://art.acme.test/")

    assert _cargo_registry.sparse_index_relpath("a") == "1/a"
    assert _cargo_registry.sparse_index_relpath("ab") == "2/ab"
    assert _cargo_registry.sparse_index_relpath("abc") == "3/a/abc"
    assert _cargo_registry.sparse_index_relpath("Core-Rs") == "co/re/core-rs"
    with pytest.raises(ValueError, match="non-empty"):
        _cargo_registry.sparse_index_relpath("   ")

    assert _cargo_registry._auth_header("https://crates.io", "") == {}
    assert _cargo_registry._auth_header("https://crates.io", "Bearer abc") == {
        "Authorization": "Bearer abc"
    }
    assert _cargo_registry._auth_header("https://crates.io", "rawtok") == {
        "Authorization": "rawtok"
    }
    assert _cargo_registry._auth_header("https://gitea.local/cargo", "gtok") == {
        "Authorization": "Bearer gtok"
    }
    assert _cargo_registry._auth_header("https://gitea.local/cargo", "token abc") == {
        "Authorization": "token abc"
    }
    assert _cargo_registry._auth_header_candidates(
        "https://gitea.local/cargo", "token abc"
    ) == ({"Authorization": "token abc"},)
    cands = _cargo_registry._auth_header_candidates("https://gitea.local/cargo", "raw")
    assert [c["Authorization"].split()[0] for c in cands] == [
        "Bearer",
        "token",
        "Basic",
    ]

    # Redirect stripping across origins vs same-origin (with non-Auth header retained)
    redir = _cargo_registry._StripCrossOriginAuthRedirect()
    req = urllib.request.Request(
        "https://a.example/x",
        headers={"Accept": "application/json", "Authorization": "Bearer tok"},
    )
    cross = redir.redirect_request(
        req, io.BytesIO(b""), 302, "Found", HTTPMessage(), "https://b.example/y"
    )
    assert cross is not None
    assert "Authorization" not in cross.headers
    assert cross.headers["Accept"] == "application/json"
    same = redir.redirect_request(
        req, io.BytesIO(b""), 302, "Found", HTTPMessage(), "https://a.example/z"
    )
    assert same is not None and same.headers["Authorization"] == "Bearer tok"
    monkeypatch.setattr(
        urllib.request.HTTPRedirectHandler,
        "redirect_request",
        lambda *_a, **_k: None,
    )
    assert (
        redir.redirect_request(
            req, io.BytesIO(b""), 302, "Found", HTTPMessage(), "https://a.example/z"
        )
        is None
    )
    monkeypatch.undo()
    assert isinstance(_cargo_registry._default_opener(), urllib.request.OpenerDirector)

    # CargoSparseRegistry opener variations
    class _Opener:
        def __init__(self, handler: Any) -> None:
            self.handler = handler

        def open(self, r: urllib.request.Request, timeout: int = 30) -> Any:
            del timeout
            return self.handler(r)

    # Valid NDJSON with blank lines, non-dict, and yanked version
    ndjson_body = (
        '\n"skip-scalar"\n'
        + json.dumps({"name": "core-rs", "vers": "0.1.0", "yanked": True})
        + "\n"
        + json.dumps({"name": "core-rs", "vers": "0.2.0", "yanked": False})
        + "\n"
    ).encode("utf-8")
    reg_ok = _cargo_registry.CargoSparseRegistry(
        "https://idx.test/",
        token="tok",
        aliases={"acme-core": "core-rs"},
        opener=_Opener(lambda r: _fake_http_response(200, ndjson_body, r.full_url)),
    )
    assert reg_ok.versions("acme-core") == ("0.2.0",)

    # 401 retries Bearer -> token -> Basic, succeeds on Basic, and re-raises if all 401.
    auth_seen: list[str] = []

    def _retry_401(r: urllib.request.Request) -> Any:
        auth_seen.append(str(r.headers.get("Authorization", "")))
        if len(auth_seen) < 3:
            raise urllib.error.HTTPError(
                r.full_url, 401, "Unauthorized", HTTPMessage(), io.BytesIO(b"denied")
            )
        return _fake_http_response(200, ndjson_body, r.full_url)

    reg_retry = _cargo_registry.CargoSparseRegistry(
        "https://gitea.local/cargo/",
        token="rawtok",
        opener=_Opener(_retry_401),
    )
    assert reg_retry.versions("core-rs") == ("0.2.0",)
    assert [a.split()[0] for a in auth_seen] == ["Bearer", "token", "Basic"]

    def _always_401(r: urllib.request.Request) -> Any:
        raise urllib.error.HTTPError(
            r.full_url, 401, "Unauthorized", HTTPMessage(), io.BytesIO(b"denied")
        )

    reg_401 = _cargo_registry.CargoSparseRegistry(
        "https://gitea.local/cargo/",
        token="rawtok",
        opener=_Opener(_always_401),
    )
    with pytest.raises(ForgeError, match="HTTP 401"):
        reg_401.versions("core-rs")

    # 404 -> ()
    def _raise_404(r: urllib.request.Request) -> Any:
        raise urllib.error.HTTPError(
            r.full_url, 404, "Not Found", HTTPMessage(), io.BytesIO(b"")
        )

    assert (
        _cargo_registry.CargoSparseRegistry(
            "https://idx.test", opener=_Opener(_raise_404)
        ).versions("core")
        == ()
    )

    # 500 -> ForgeError
    def _raise_500(r: urllib.request.Request) -> Any:
        raise urllib.error.HTTPError(
            r.full_url, 500, "Server Error", HTTPMessage(), io.BytesIO(b"")
        )

    with pytest.raises(ForgeError, match="HTTP 500"):
        _cargo_registry.CargoSparseRegistry(
            "https://idx.test", opener=_Opener(_raise_500)
        ).entries("core")

    # URLError -> ForgeError
    def _raise_url(r: urllib.request.Request) -> Any:
        del r
        raise urllib.error.URLError("offline")

    with pytest.raises(ForgeError, match="unreachable"):
        _cargo_registry.CargoSparseRegistry(
            "https://idx.test", opener=_Opener(_raise_url)
        ).entries("core")

    # Malformed NDJSON -> ForgeError
    reg_bad = _cargo_registry.CargoSparseRegistry(
        "https://idx.test",
        opener=_Opener(lambda r: _fake_http_response(200, b"{not-json\n", r.full_url)),
    )
    with pytest.raises(ForgeError, match="malformed NDJSON"):
        reg_bad.entries("core")

    # SemVer matching branches
    assert _cargo_registry.version_matches_req("1.2.3", "")
    assert _cargo_registry.version_matches_req("1.2.3", "*")
    assert not _cargo_registry.version_matches_req("1.2.3-rc.1", "*")
    assert not _cargo_registry.version_matches_req("bad", "^1.0.0")
    assert _cargo_registry.version_matches_req("1.5.0", "1.*")
    assert _cargo_registry.version_matches_req("1.5.2", "1.5.*")
    assert not _cargo_registry.version_matches_req("1.5.0", "1.2.3.*")
    assert _cargo_registry.version_matches_req(
        "1.0.0-alpha.2", ">=1.0.0-alpha.1, <1.0.0-beta"
    )
    assert not _cargo_registry.version_matches_req("1.0.0-alpha.1", ">=1.0.0")
    assert _cargo_registry.version_matches_req("1.9.0", "=1")
    assert _cargo_registry.version_matches_req("1.2.9", "=1.2")
    assert _cargo_registry.version_matches_req("1.2.3", "=1.2.3")
    assert _cargo_registry.version_matches_req("1.2.4", ">1.2.3, <=1.3.0")
    assert _cargo_registry.version_matches_req("1.2.3", "~1.2")
    assert _cargo_registry.version_matches_req("1.2.3", "~1")
    assert _cargo_registry.version_matches_req("0.0.3", "^0.0.3")
    assert not _cargo_registry.version_matches_req("0.0.4", "^0.0.3")
    assert _cargo_registry.version_matches_req("0.2.9", "^0.2")
    assert _cargo_registry.version_matches_req("0.9.0", "^0")
    assert _cargo_registry.version_matches_req("0.0.9", "^0.0")
    assert not _cargo_registry.version_matches_req("1.0.0", "invalid!!")

    assert (
        _cargo_registry.lowest_matching_version(
            [
                {"vers": "1.0.0", "yanked": True},
                {"vers": "1.2.0", "yanked": False},
                {"vers": "1.1.0", "yanked": False},
            ],
            "^1.0",
        )
        == "1.1.0"
    )
    assert _cargo_registry.lowest_matching_version([{"vers": "2.0.0"}], "^1.0") is None

    # OIDC token exchange
    monkeypatch.delenv("CARGO_ID_TOKEN", raising=False)
    monkeypatch.delenv("ACTIONS_ID_TOKEN_REQUEST_URL", raising=False)
    monkeypatch.delenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", raising=False)
    with pytest.raises(Failed, match="requires CARGO_ID_TOKEN"):
        _cargo_registry.exchange_crates_io_oidc_token("https://crates.io")

    monkeypatch.setenv(
        "ACTIONS_ID_TOKEN_REQUEST_URL", "https://oidc.gh.invalid/token?x=1"
    )
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "gh-req-tok")
    with pytest.raises(Failed, match="failed to mint OIDC JWT"):
        _cargo_registry.exchange_crates_io_oidc_token(
            "https://crates.io", opener=_Opener(_raise_url)
        )
    with pytest.raises(Failed, match="no token value"):
        _cargo_registry.exchange_crates_io_oidc_token(
            "https://crates.io",
            opener=_Opener(lambda r: _fake_http_response(200, b"{}", r.full_url)),
        )

    def _gh_and_crates_handler(r: urllib.request.Request) -> Any:
        if "oidc.gh.invalid" in r.full_url:
            return _fake_http_response(200, b'{"value":"jwt-123"}', r.full_url)
        assert r.get_method() == "POST"
        return _fake_http_response(200, b'{"token":"cio-short-tok"}', r.full_url)

    assert (
        _cargo_registry.exchange_crates_io_oidc_token(
            "https://crates.io", opener=_Opener(_gh_and_crates_handler)
        )
        == "cio-short-tok"
    )

    monkeypatch.setenv("CARGO_ID_TOKEN", "gitlab-jwt")
    with pytest.raises(Failed, match="HTTP 403"):
        _cargo_registry.exchange_crates_io_oidc_token(
            "https://crates.io",
            opener=_Opener(
                lambda r: (_ for _ in ()).throw(
                    urllib.error.HTTPError(
                        r.full_url,
                        403,
                        "Forbidden",
                        HTTPMessage(),
                        io.BytesIO(b"denied"),
                    )
                )
            ),
        )
    with pytest.raises(Failed, match="token exchange failed"):
        _cargo_registry.exchange_crates_io_oidc_token(
            "https://crates.io", opener=_Opener(_raise_url)
        )
    with pytest.raises(Failed, match="no 'token' field"):
        _cargo_registry.exchange_crates_io_oidc_token(
            "https://crates.io",
            opener=_Opener(lambda r: _fake_http_response(200, b"{}", r.full_url)),
        )

    # put_crate_new variants
    with pytest.raises(Failed, match="no Cargo publish URL"):
        _cargo_registry.put_crate_new(
            "", metadata_bytes=b"{}", crate_bytes=b"abc", token="t", package_name="p"
        )
    assert (
        _cargo_registry.put_crate_new(
            "https://crates.io",
            metadata_bytes=b"{}",
            crate_bytes=b"abc",
            token="t",
            package_name="p",
            opener=_Opener(
                lambda r: _fake_http_response(
                    200,
                    b'{"errors":[{"detail":"crate version already exists"}]}',
                    r.full_url,
                )
            ),
        )
        is False
    )
    with pytest.raises(Failed, match="refused"):
        _cargo_registry.put_crate_new(
            "https://crates.io",
            metadata_bytes=b"{}",
            crate_bytes=b"abc",
            token="t",
            package_name="p",
            opener=_Opener(
                lambda r: _fake_http_response(
                    200, b'{"errors":[{"detail":"bad manifest"}]}', r.full_url
                )
            ),
        )
    assert (
        _cargo_registry.put_crate_new(
            "https://crates.io",
            metadata_bytes=b"{}",
            crate_bytes=b"abc",
            token="t",
            package_name="p",
            opener=_Opener(
                lambda r: (_ for _ in ()).throw(
                    urllib.error.HTTPError(
                        r.full_url,
                        409,
                        "Conflict",
                        HTTPMessage(),
                        io.BytesIO(b"version already exists"),
                    )
                )
            ),
        )
        is False
    )
    assert (
        _cargo_registry.put_crate_new(
            "https://crates.io",
            metadata_bytes=b"{}",
            crate_bytes=b"abc",
            token="t",
            package_name="p",
            opener=_Opener(lambda r: _fake_http_response(200, b"", r.full_url)),
        )
        is True
    )
    assert (
        _cargo_registry.put_crate_new(
            "https://crates.io",
            metadata_bytes=b"{}",
            crate_bytes=b"abc",
            token="t",
            package_name="p",
            opener=_Opener(
                lambda r: _fake_http_response(200, b"non-json-ok", r.full_url)
            ),
        )
        is True
    )
    with pytest.raises(Failed, match="HTTP 500"):
        _cargo_registry.put_crate_new(
            "https://crates.io",
            metadata_bytes=b"{}",
            crate_bytes=b"abc",
            token="t",
            package_name="p",
            opener=_Opener(_raise_500),
        )
    with pytest.raises(Failed, match="unreachable"):
        _cargo_registry.put_crate_new(
            "https://crates.io",
            metadata_bytes=b"{}",
            crate_bytes=b"abc",
            token="t",
            package_name="p",
            opener=_Opener(_raise_url),
        )

    # materialize_local_registry edge cases
    crate_file = _write_fake_crate(
        tmp_path / "dist" / "app-0.2.0.crate", crate_name="app", version="0.2.0"
    )
    bad_meta = tmp_path / "bad.cargo-publish.json"
    bad_meta.write_text('{"name":"","vers":""}', encoding="utf-8")
    with pytest.raises(Failed, match="missing crate name"):
        _cargo_registry.materialize_local_registry(
            tmp_path / "lr", crate_path=crate_file, publish_json_path=bad_meta
        )

    good_meta = tmp_path / "app-0.2.0.cargo-publish.json"
    good_meta.write_text(
        json.dumps(
            {
                "name": "app",
                "vers": "0.2.0",
                "deps": [
                    "ignore-non-dict",
                    {
                        "name": "plain-dep",
                        "version_req": "^0.1.0",
                        "features": [],
                        "optional": False,
                        "default_features": True,
                        "target": None,
                        "kind": "normal",
                    },
                    {
                        "name": "core-rs",
                        "version_req": "^0.1.0",
                        "features": [],
                        "optional": False,
                        "default_features": True,
                        "target": None,
                        "kind": "normal",
                        "registry": "sparse+https://art.acme.test/",
                        "explicit_name_in_toml": "core_alias",
                    },
                ],
                "features": {},
                "links": "foo",
                "rust_version": "1.80",
            }
        ),
        encoding="utf-8",
    )
    local_reg = tmp_path / "lr"
    _cargo_registry.materialize_local_registry(
        local_reg, crate_path=crate_file, publish_json_path=good_meta
    )
    idx_file = local_reg / "index" / "3" / "a" / "app"
    assert idx_file.is_file()
    # Second materialization merges/replaces version 0.2.0 without duplicating
    idx_file.write_text(
        '\n{"name":"app","vers":"0.1.0","deps":[],"cksum":"00"}\n'
        '{"name":"app","vers":"0.2.0","deps":[],"cksum":"stale"}\n',
        encoding="utf-8",
    )
    _cargo_registry.materialize_local_registry(
        local_reg, crate_path=crate_file, publish_json_path=good_meta
    )
    rows = [
        json.loads(line) for line in idx_file.read_text("utf-8").splitlines() if line
    ]
    assert [r["vers"] for r in rows] == ["0.1.0", "0.2.0"]
    assert rows[1]["links"] == "foo"
    assert rows[1]["rust_version"] == "1.80"
    assert rows[1]["deps"][1]["package"] == "core_alias"


# --- 3. stamp.rust ------------------------------------------------------------


def test_stamp_rust_updates_versions_sibling_floors_and_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered_rust: None
) -> None:
    ws = tmp_path / "ws"
    (ws / "packages" / "core").mkdir(parents=True)
    (ws / "packages" / "app").mkdir(parents=True)
    (ws / "workshop.toml").write_text(BASE_WS, encoding="utf-8")
    (ws / "packages" / "core" / "workshop.toml").write_text("", encoding="utf-8")
    (ws / "packages" / "app" / "workshop.toml").write_text(
        '[[depends]]\npath = "packages/core"\nkind = "runtime"\nfloor = "0.2.0"\n',
        encoding="utf-8",
    )
    _make_crate(ws / "packages" / "core", crate_name="core-rs", version="0.1.0")
    (ws / "packages" / "app" / "src").mkdir(parents=True)
    (ws / "packages" / "app" / "src" / "lib.rs").write_text("", encoding="utf-8")
    (ws / "packages" / "app" / "Cargo.toml").write_text(
        '[package]\nname = "app-rs"\nversion = "0.1.0"\nedition = "2024"\n\n'
        "[dependencies]\n"
        'core-rs = { path = "../core", version = "0.1.0" }\n'
        'renamed = { package = "core-rs", path = "../core", version = "0.1.0" }\n'
        'bare-core = "0.1.0"\n\n'
        "[target.'cfg(unix)'.dependencies.core-rs]\n"
        'path = "../core"\nversion = "0.1.0"\n\n'
        '[dependencies.serde]\nversion = "1.0"\n',
        encoding="utf-8",
    )
    assert _manifest._raise_dep_floors_in_text("x = 1\n", {}) == "x = 1\n"
    # Include bare-core check coverage via alias mapping or second sibling
    (ws / "packages" / "bare").mkdir(parents=True)
    (ws / "packages" / "bare" / "workshop.toml").write_text("", encoding="utf-8")
    _make_crate(ws / "packages" / "bare", crate_name="bare-core", version="0.1.0")
    (ws / "packages" / "app" / "workshop.toml").write_text(
        ""
        '[[depends]]\npath = "packages/core"\nkind = "runtime"\nfloor = "0.2.0"\n'
        '[[depends]]\npath = "packages/bare"\nkind = "runtime"\nfloor = "0.3.0"\n',
        encoding="utf-8",
    )
    (ws / "Cargo.lock").write_text("# lock\n", encoding="utf-8")

    app_pkg = Package(
        ws / "packages" / "app", "packages/app", "acme-app", (), extensions=("rust",)
    )

    cargo_bin = tmp_path / "bin" / "cargo"
    cargo_bin.parent.mkdir(parents=True, exist_ok=True)
    cargo_bin.write_text("", encoding="utf-8")
    monkeypatch.setattr(_manifest, "_resolve_rust_tool", lambda r, t: cargo_bin)
    monkeypatch.setattr(_manifest, "rust_toolchain_env", lambda r: {})

    def _forbid_rust_env(_r: Path) -> dict[str, str]:
        raise AssertionError("stamp must not call rust_env")

    monkeypatch.setattr(_manifest, "rust_env", _forbid_rust_env)

    calls: list[list[str]] = []

    def _fake_lock_run(argv: list[str], **_kw: Any) -> SimpleNamespace:
        calls.append(list(argv))
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", _fake_lock_run)
    ctx = _step_ctx(
        ws,
        app_pkg,
        phase="stamp",
        step="rust",
        fn=_steps.stamp_rust,
        reads=("version", "floors"),
        provides=(("rust-changed", "strs"),),
        given={
            "version": "0.4.0",
            "floors": {"packages/core": "0.2.0", "packages/bare": "0.3.0"},
        },
    )
    _steps.stamp_rust(ctx)
    assert ctx.result("rust-changed") == ["Cargo.toml"]
    text = (ws / "packages" / "app" / "Cargo.toml").read_text("utf-8")
    assert 'version = "0.4.0"' in text
    assert 'core-rs = { path = "../core", version = "0.2.0" }' in text
    assert (
        'renamed = { package = "core-rs", path = "../core", version = "0.2.0" }' in text
    )
    assert 'bare-core = "0.3.0"' in text
    assert (
        "[target.'cfg(unix)'.dependencies.core-rs]\n"
        'path = "../core"\nversion = "0.2.0"' in text
    )
    assert calls == [[str(cargo_bin), "update", "--offline", "-p", "app-rs"]]

    # Idempotent second run produces [] and skips Cargo.lock refresh
    assert (
        _manifest.stamp(
            app_pkg, "0.4.0", {"packages/core": "0.2.0", "packages/bare": "0.3.0"}
        )
        == []
    )
    assert _manifest.stamp(app_pkg, "0.4.0") == []

    # Edge refusals in stamp.rust
    no_pkg_dir = ws / "packages" / "nopkg"
    no_pkg_dir.mkdir(parents=True)
    no_pkg = Package(
        no_pkg_dir, "packages/nopkg", "acme-nopkg", (), extensions=("rust",)
    )
    with pytest.raises(Failed, match=r"has no Cargo\.toml"):
        _manifest.stamp(no_pkg, "0.1.0", {})

    with pytest.raises(Failed, match="missing \\[package\\]"):
        _manifest._replace_package_version(
            "[lib]\nname='x'\n", "0.1.0", Path("Cargo.toml")
        )
    with pytest.raises(Failed, match="no string version"):
        _manifest._replace_package_version(
            "[package]\nname='x'\n", "0.1.0", Path("Cargo.toml")
        )

    monkeypatch.setattr(_manifest, "crate_names_of", lambda p: ())
    _manifest._refresh_cargo_lock_after_stamp(app_pkg)
    monkeypatch.undo()

    # No Cargo.lock returns early; generate-lockfile fallback works; both fail refuses
    no_lock_pkg = Package(
        ws / "packages" / "core", "packages/core", "acme-core", (), extensions=("rust",)
    )
    (ws / "Cargo.lock").unlink()
    _manifest._refresh_cargo_lock_after_stamp(no_lock_pkg)
    (ws / "Cargo.lock").write_text("# lock\n", encoding="utf-8")

    monkeypatch.setattr(_manifest, "_resolve_rust_tool", lambda r, t: cargo_bin)
    monkeypatch.setattr(_manifest, "rust_toolchain_env", lambda r: {})
    monkeypatch.setattr(_manifest, "rust_env", _forbid_rust_env)
    monkeypatch.setattr(
        footman,
        "run",
        lambda argv, **_k: SimpleNamespace(
            code=1 if "update" in argv else 0, stdout="", stderr=""
        ),
    )
    _manifest._refresh_cargo_lock_after_stamp(app_pkg)
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(code=1, stdout="", stderr="lock broken"),
    )
    with pytest.raises(Failed, match="cargo lock update after stamping"):
        _manifest._refresh_cargo_lock_after_stamp(app_pkg)


def test_stamp_floor_only_skips_lock_refresh_and_handles_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered_rust: None
) -> None:
    ws = tmp_path / "ws"
    (ws / "packages" / "core").mkdir(parents=True)
    (ws / "packages" / "app").mkdir(parents=True)
    (ws / "packages" / "py").mkdir(parents=True)
    (ws / "workshop.toml").write_text(
        BASE_WS.replace('extensions = ["rust"]', 'extensions = ["rust", "python"]'),
        encoding="utf-8",
    )
    (ws / "packages" / "core" / "workshop.toml").write_text("", encoding="utf-8")
    _make_crate(ws / "packages" / "core", crate_name="core-rs", version="0.1.0")
    (ws / "packages" / "app" / "workshop.toml").write_text("", encoding="utf-8")
    (ws / "packages" / "app" / "src").mkdir(parents=True)
    (ws / "packages" / "app" / "src" / "lib.rs").write_text("", encoding="utf-8")
    (ws / "packages" / "app" / "Cargo.toml").write_text(
        '[package]\nname = "app-rs"\nversion = "0.1.0"\nedition = "2024"\n\n'
        "[dependencies]\n"
        'core-rs = { path = "../core", version = "0.1.0" }\n'
        'serde = "1.0"\n'
        'missing = { path = "../missing", version = "0.1.0" }\n'
        'unversioned = { path = "../core" }\n'
        "[target.'cfg(unix)'.dependencies]\n"
        'core-alias = { package = "core-rs", path = "../core", version = "0.1.0" }\n',
        encoding="utf-8",
    )
    (ws / "packages" / "py" / "workshop.toml").write_text("", encoding="utf-8")
    (ws / "packages" / "py" / "pyproject.toml").write_text(
        '[project]\nname = "acme-py"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (ws / "Cargo.lock").write_text("# empty\n", encoding="utf-8")

    app_pkg = Package(
        ws / "packages" / "app", "packages/app", "acme-app", (), extensions=("rust",)
    )

    def _forbid_run(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("floor-only stamp must not refresh Cargo.lock")

    monkeypatch.setattr(footman, "run", _forbid_run)
    changed = _manifest.stamp(app_pkg, "0.1.0", {"packages/core": "0.2.0"})
    assert changed == ["Cargo.toml"]
    assert _manifest._workspace_has_pending_member_floor(ws) is True

    # Already-satisfied floors return False, and non-matching/invalid entries skip.
    (ws / "packages" / "core" / "Cargo.toml").write_text(
        '[package]\nname = "core-rs"\nversion = "0.2.0"\nedition = "2024"\n',
        encoding="utf-8",
    )
    assert _manifest._workspace_has_pending_member_floor(ws) is False

    # Edge cases in helper parsers: invalid TOML, missing [package], non-mapping target,
    # non-list package in Cargo.lock, registry package with source, and unmatched crate.
    bad_dir = ws / "packages" / "bad"
    bad_dir.mkdir(parents=True)
    (bad_dir / "workshop.toml").write_text("", encoding="utf-8")
    (bad_dir / "Cargo.toml").write_text("[invalid", encoding="utf-8")
    nopkg_dir = ws / "packages" / "nopkg"
    nopkg_dir.mkdir(parents=True)
    (nopkg_dir / "workshop.toml").write_text("", encoding="utf-8")
    (nopkg_dir / "Cargo.toml").write_text('[lib]\nname = "nopkg"\n', encoding="utf-8")
    nover_dir = ws / "packages" / "nover"
    nover_dir.mkdir(parents=True)
    (nover_dir / "workshop.toml").write_text("", encoding="utf-8")
    (nover_dir / "Cargo.toml").write_text(
        '[package]\nname = "nover"\n', encoding="utf-8"
    )
    (ws / "packages" / "app" / "Cargo.toml").write_text(
        '[package]\nname = "app-rs"\nversion = "0.1.0"\nedition = "2024"\n\n'
        '[target]\n"cfg(unix)" = "not-a-table"\n\n'
        "[target.'cfg(windows)'.dependencies]\n"
        'other = "1.0"\n',
        encoding="utf-8",
    )
    bad_pkg = Package(bad_dir, "packages/bad", "acme-bad", (), extensions=("rust",))
    nopkg_pkg = Package(
        nopkg_dir, "packages/nopkg", "acme-nopkg", (), extensions=("rust",)
    )
    nover_pkg = Package(
        nover_dir, "packages/nover", "acme-nover", (), extensions=("rust",)
    )
    core_pkg = Package(
        ws / "packages" / "core", "packages/core", "acme-core", (), extensions=("rust",)
    )
    py_pkg = Package(
        ws / "packages" / "py", "packages/py", "acme-py", (), extensions=("python",)
    )
    monkeypatch.setattr(
        _manifest,
        "raw_packages",
        lambda _r: (core_pkg, app_pkg, py_pkg, bad_pkg, nopkg_pkg, nover_pkg),
    )
    assert _manifest._workspace_has_pending_member_floor(ws) is False

    lock_path = ws / "Cargo.lock"
    lock_path.write_text("[invalid", encoding="utf-8")
    assert _manifest._lagging_workspace_crates(ws, lock_path) == ()

    lock_path.write_text('package = "not-a-list"\n', encoding="utf-8")
    assert _manifest._lagging_workspace_crates(ws, lock_path) == ()

    lock_path.write_text(
        '[[package]]\nname = "serde"\nversion = "1.0.0"\nsource = "registry+https://example"\n'
        '[[package]]\nname = "core-rs"\nversion = "0.1.0"\n'
        '[[package]]\nname = "app-rs"\nversion = "0.1.0"\n'
        '[[package]]\nname = "nameless"\n',
        encoding="utf-8",
    )
    assert _manifest._lagging_workspace_crates(ws, lock_path) == ("core-rs",)


def test_live_stamp_three_crate_chain_defers_and_catches_up_cargo_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered_rust: None
) -> None:
    cargo = _toolchain._resolve_rust_tool(REPO_ROOT, "cargo")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(BASE_WS, encoding="utf-8")
    (ws / "Cargo.toml").write_text(
        "[workspace]\n"
        'resolver = "2"\n'
        'members = ["packages/a", "packages/b", "packages/c"]\n',
        encoding="utf-8",
    )
    for name in ("a", "b", "c"):
        (ws / "packages" / name / "src").mkdir(parents=True)
        (ws / "packages" / name / "workshop.toml").write_text("", encoding="utf-8")
        (ws / "packages" / name / "src" / "lib.rs").write_text(
            "pub fn ok() -> bool { true }\n", encoding="utf-8"
        )
    (ws / "packages" / "a" / "Cargo.toml").write_text(
        '[package]\nname = "crate-a"\nversion = "0.1.0"\nedition = "2024"\n',
        encoding="utf-8",
    )
    (ws / "packages" / "b" / "Cargo.toml").write_text(
        '[package]\nname = "crate-b"\nversion = "0.1.0"\nedition = "2024"\n\n'
        "[dependencies]\n"
        'crate-a = { path = "../a", version = "0.1.0" }\n',
        encoding="utf-8",
    )
    (ws / "packages" / "c" / "Cargo.toml").write_text(
        '[package]\nname = "crate-c"\nversion = "0.1.0"\nedition = "2024"\n\n'
        "[dependencies]\n"
        'crate-b = { path = "../b", version = "0.1.0" }\n\n'
        "[target.'cfg(unix)'.dependencies]\n"
        'a-unix = { package = "crate-a", path = "../a", version = "0.1.0" }\n',
        encoding="utf-8",
    )
    env = _toolchain.rust_toolchain_env(ws)
    init = subprocess.run(
        [str(cargo), "generate-lockfile", "--offline"],
        cwd=ws,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert init.returncode == 0, init.stderr

    pkg_a = Package(
        ws / "packages" / "a", "packages/a", "crate-a", (), extensions=("rust",)
    )
    pkg_b = Package(
        ws / "packages" / "b", "packages/b", "crate-b", (), extensions=("rust",)
    )
    pkg_c = Package(
        ws / "packages" / "c", "packages/c", "crate-c", (), extensions=("rust",)
    )

    def _forbid_rust_env(_r: Path) -> dict[str, str]:
        raise AssertionError("stamp must not call rust_env")

    monkeypatch.setattr(_manifest, "rust_env", _forbid_rust_env)
    monkeypatch.setattr(_manifest, "_resolve_rust_tool", lambda _r, _t: cargo)

    # Simulate bump_set_floors: floor-only stamps leave Cargo.lock untouched.
    floors = {
        "packages/a": "0.2.0",
        "packages/b": "0.2.0",
        "packages/c": "0.2.0",
    }
    lock_before = (ws / "Cargo.lock").read_text("utf-8")
    assert _manifest.stamp(pkg_a, "0.1.0", floors) == []
    assert _manifest.stamp(pkg_b, "0.1.0", floors) == ["Cargo.toml"]
    assert _manifest.stamp(pkg_c, "0.1.0", floors) == ["Cargo.toml"]
    assert (ws / "Cargo.lock").read_text("utf-8") == lock_before

    # Stamping a while c still requires b ^0.2.0 and b is 0.1.0 defers cleanly.
    assert _manifest.stamp(pkg_a, "0.2.0", floors) == ["Cargo.toml"]
    # Stamping b satisfies c's requirement and refreshes both lagging a and b.
    assert _manifest.stamp(pkg_b, "0.2.0", floors) == ["Cargo.toml"]
    # Stamping c finishes the workspace lock refresh.
    assert _manifest.stamp(pkg_c, "0.2.0", floors) == ["Cargo.toml"]

    meta = subprocess.run(
        [str(cargo), "metadata", "--format-version=1", "--locked", "--offline"],
        cwd=ws,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert meta.returncode == 0, meta.stderr
    lock_text = (ws / "Cargo.lock").read_text("utf-8")
    for crate in ("crate-a", "crate-b", "crate-c"):
        assert f'name = "{crate}"\nversion = "0.2.0"' in lock_text


# --- 4. build_release, isolated_test ([release] prove), publish_rust ---------


def test_build_release_isolated_test_and_publish_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered_rust: None
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        BASE_WS
        + '[forge]\nkind = "gitea"\nowner = "acme"\nurl = "https://git.acme.test"\n'
        + '[[registries.cargo]]\nstore = "forge"\n',
        encoding="utf-8",
    )
    core_dir = ws / "packages" / "core"
    _make_crate(core_dir, crate_name="core-rs", version="0.1.0", readme="README.md")
    app_dir = ws / "packages" / "app"
    _make_crate(
        app_dir,
        crate_name="app-rs",
        version="0.1.0",
        extra_toml=(
            '[dependencies]\ncore-rs = { version = "0.1.0", registry = "forge" }\n'
            'serde = "1.0"\n'
            "[target.'cfg(unix)'.dependencies]\nlibc = \"0.2\"\n"
        ),
    )
    (ws / "packages" / "core" / "workshop.toml").write_text("", encoding="utf-8")
    (ws / "packages" / "app" / "workshop.toml").write_text("", encoding="utf-8")

    core_pkg = Package(core_dir, "packages/core", "acme-core", (), extensions=("rust",))
    app_pkg = Package(app_dir, "packages/app", "acme-app", (), extensions=("rust",))
    priv_dir = ws / "packages" / "priv"
    _make_crate(priv_dir, crate_name="priv-rs", extra_toml="publish = false\n")
    (priv_dir / "workshop.toml").write_text("", encoding="utf-8")
    priv_pkg = Package(priv_dir, "packages/priv", "acme-priv", (), extensions=("rust",))
    assert _release.build_release(priv_pkg, ws) == priv_dir / "dist"
    assert not (priv_dir / "dist").exists()

    # Refusals on invalid Cargo.toml / failed cargo package / missing .crate
    nover_ws = tmp_path / "nover_ws"
    nover_dir = nover_ws / "packages" / "nover"
    nover_dir.mkdir(parents=True)
    (nover_dir / "Cargo.toml").write_text(
        '[package]\nname = "nover"\n', encoding="utf-8"
    )
    nover_pkg = Package(
        nover_dir, "packages/nover", "acme-nover", (), extensions=("rust",)
    )
    with pytest.raises(Failed, match="declares no \\[package\\] version"):
        _release.build_release(nover_pkg, nover_ws)

    with monkeypatch.context() as mp:
        mp.setattr(_release, "_resolve_rust_tool", lambda r, b: Path("/bin/cargo"))
        mp.setattr(
            _release, "rust_env", lambda r: {"CARGO_TARGET_DIR": str(tmp_path / "tgt")}
        )
        mp.setattr(_release, "_only_stamp_files_dirty", lambda r, p: True)

        def _mock_pkg_fail(argv: list[str], **_k: Any) -> SimpleNamespace:
            if "metadata" in argv:
                return SimpleNamespace(
                    code=0,
                    stdout=json.dumps({"target_directory": str(tmp_path / "tgt")}),
                    stderr="",
                )
            return SimpleNamespace(code=1, stdout="", stderr="pkg failed")

        mp.setattr(footman, "run", _mock_pkg_fail)
        with pytest.raises(Failed, match="cargo package"):
            _release.build_release(core_pkg, ws)

        mp.setattr(
            footman,
            "run",
            lambda argv, **_k: SimpleNamespace(
                code=0,
                stdout="{bad json" if "metadata" in argv else "",
                stderr="",
            ),
        )
        with pytest.raises(Failed, match="produced no archive"):
            _release.build_release(core_pkg, ws)

    # _only_stamp_files_dirty & archive extraction & metadata branches
    assert not _release._only_stamp_files_dirty(ws, core_pkg)
    _init_git(ws)
    _commit_all(ws, "init")
    assert not _release._only_stamp_files_dirty(ws, core_pkg)
    with monkeypatch.context() as mp_git:
        mp_git.setattr(
            git,
            "call",
            lambda *_a, **_k: SimpleNamespace(code=0, stdout="\0x", stderr=""),
        )
        assert not _release._only_stamp_files_dirty(ws, core_pkg)
    (core_dir / "Cargo.toml").write_text(
        (core_dir / "Cargo.toml").read_text("utf-8") + "\n", encoding="utf-8"
    )
    assert _release._only_stamp_files_dirty(ws, core_pkg)
    (core_dir / "src" / "lib.rs").write_text("pub fn dirty() {}\n", encoding="utf-8")
    assert not _release._only_stamp_files_dirty(ws, core_pkg)

    # _target_directory success path & fallback without CARGO_TARGET_DIR
    with monkeypatch.context() as mp_td:
        mp_td.setattr(_release, "_resolve_rust_tool", lambda r, b: Path("/bin/cargo"))
        mp_td.setattr(
            footman,
            "run",
            lambda *_a, **_k: SimpleNamespace(
                code=0,
                stdout=json.dumps({"target_directory": "/tmp/custom-target"}),
                stderr="",
            ),
        )
        assert _release._target_directory(ws, {}) == Path("/tmp/custom-target")
        mp_td.setattr(
            footman,
            "run",
            lambda *_a, **_k: SimpleNamespace(
                code=0, stdout='{"target_directory": ""}', stderr=""
            ),
        )
        assert _release._target_directory(ws, {}) == ws / "target"

    # _extract_crate_archive with missing readme file & _unpack_crate fallback/refusal
    missing_rm_crate = _write_fake_crate(
        tmp_path / "mrm.crate", crate_name="mrm", version="0.1.0"
    )
    with tarfile.open(tmp_path / "mrm2.crate", "w:gz") as tf_out:
        cbytes = b'[package]\nname = "mrm"\nversion = "0.1.0"\nreadme = "NOPE.md"\n'
        ti = tarfile.TarInfo("custom-dir/Cargo.toml")
        ti.size = len(cbytes)
        tf_out.addfile(ti, io.BytesIO(cbytes))
    parsed_mrm, mrm_rm = _release._extract_crate_archive(
        tmp_path / "mrm2.crate", tmp_path / "mrm-unpack"
    )
    assert parsed_mrm["package"]["name"] == "mrm" and mrm_rm == ""
    _parsed_no_rm, no_rm = _release._extract_crate_archive(missing_rm_crate, Path())
    assert no_rm == ""
    unpacked_custom = _release._unpack_crate(tmp_path / "mrm2.crate", tmp_path / "u2")
    assert unpacked_custom.name == "custom-dir"
    assert missing_rm_crate.is_file()

    with tarfile.open(tmp_path / "notop.crate", "w:gz") as tf_empty:
        ti = tarfile.TarInfo("empty/README.md")
        ti.size = 2
        tf_empty.addfile(ti, io.BytesIO(b"hi"))
    with pytest.raises(Failed, match=r"unpacked archive contains no Cargo\.toml"):
        _release._unpack_crate(tmp_path / "notop.crate", tmp_path / "u-empty")

    bad_crate = _write_fake_crate(
        tmp_path / "bad.crate",
        crate_name="bad",
        version="0.1.0",
        include_cargo_toml=False,
    )
    with pytest.raises(Failed, match=r"contains no Cargo\.toml"):
        _release._extract_crate_archive(bad_crate, tmp_path / "unpack-bad")

    with pytest.raises(Failed, match="missing \\[package\\] table"):
        _release._build_publish_metadata(
            {"package": "bad"}, readme_text="", private_registries={}
        )
    with pytest.raises(Failed, match="missing \\[package\\] name"):
        _release._build_publish_metadata(
            {"package": {}}, readme_text="", private_registries={}
        )

    meta = _release._build_publish_metadata(
        {
            "package": {"name": "app-rs", "version": "0.1.0"},
            "dependencies": {
                "serde": "1.0",
                "bar": {"version": "0.2", "optional": True},
                "core_alias": {
                    "package": "core-rs",
                    "version": "^0.1.0",
                    "registry": "forge",
                },
                "ignored": 42,
            },
            "target": {"cfg(unix)": {"dependencies": {"libc": "0.2"}}, "bad": "scalar"},
            "features": {"default": ["serde"]},
            "badges": {"maintenance": {"status": "actively-developed"}},
        },
        readme_text="# app\n",
        private_registries={"forge": "https://git.acme.test/api/packages/acme/cargo/"},
    )
    assert meta["deps"][2]["explicit_name_in_toml"] == "core_alias"
    assert (
        meta["deps"][2]["registry"]
        == "sparse+https://git.acme.test/api/packages/acme/cargo/"
    )
    assert meta["deps"][3]["target"] == "cfg(unix)"

    # build_rust context test producing fake built .crate
    built_tgt = tmp_path / "tgt" / "package" / "core-rs-0.1.0.crate"
    _write_fake_crate(
        built_tgt, crate_name="core-rs", version="0.1.0", readme="README.md"
    )
    monkeypatch.setattr(_release, "_resolve_rust_tool", lambda r, b: Path("/bin/cargo"))
    monkeypatch.setattr(
        _release, "rust_env", lambda r: {"CARGO_TARGET_DIR": str(tmp_path / "tgt")}
    )
    monkeypatch.setattr(
        footman, "run", lambda argv, **_k: SimpleNamespace(code=0, stdout="", stderr="")
    )
    ctx_build = _step_ctx(
        ws,
        core_pkg,
        phase="build",
        step="rust",
        fn=_steps.build_rust,
        reads=("epoch",),
        provides=(("cargo-distributions", "path"),),
        given={"epoch": 1700000000},
    )
    _steps.build_rust(ctx_build)
    assert (core_dir / "dist" / "core-rs-0.1.0.crate").is_file()
    assert (core_dir / "dist" / "core-rs-0.1.0.cargo-publish.json").is_file()

    # Non-Cargo-publishable crate returns early without wiping dist/ or providing output
    keep_file = priv_dir / "dist" / "keep.whl"
    keep_file.parent.mkdir(parents=True, exist_ok=True)
    keep_file.write_bytes(b"whl")
    ctx_priv_build = _step_ctx(
        ws,
        priv_pkg,
        phase="build",
        step="rust",
        fn=_steps.build_rust,
        reads=("epoch",),
        provides=(("cargo-distributions", "path"),),
        given={"epoch": 1700000000},
    )
    _steps.build_rust(ctx_priv_build)
    assert ctx_priv_build.result("cargo-distributions") is None
    assert keep_file.is_file()

    # isolated_test / isolated_test_rust edge cases (mocked cargo)
    with pytest.raises(Failed, match="floor, latest, head, not 'nightly'"):
        _release.isolated_test(core_pkg, ws, resolution="nightly")
    assert _release.isolated_test(priv_pkg, ws, resolution="latest") == {}
    with pytest.raises(Failed, match=r"no packaged \.crate"):
        _release.isolated_test(app_pkg, ws, resolution="latest")

    # Head leg without Cargo.lock refuses
    with pytest.raises(Failed, match=r"Cargo\.lock, which does not exist"):
        _release.isolated_test(core_pkg, ws, resolution="head")

    # Prepare app crate + sibling release_dir + store="releases" mock + floor/head
    _write_fake_crate(
        app_dir / "dist" / "app-rs-0.1.0.crate",
        crate_name="app-rs",
        version="0.1.0",
        deps_toml=(
            "[dependencies]\n"
            'core-rs = { version = "0.1.0", registry = "forge" }\n'
            'serde = { version = "^1.0.100" }\n'
            'local_sub = { path = "../sub", version = "0.1.0" }\n'
            "weird = 99\n"
            "[target.'cfg(unix)'.dependencies]\nlibc = \"0.2.150\"\n"
        ),
    )

    server = _InMemoryCargoServer("https://art.acme.test/cargo")
    server.crates["serde"] = [{"vers": "1.0.100"}, {"vers": "1.0.200"}]
    server.crates["libc"] = [{"vers": "0.2.150"}, {"vers": "0.2.155"}]
    server.crates["core-rs"] = [{"vers": "0.1.0"}]

    def _mock_probe_entries(
        self: _cargo_registry.CargoSparseRegistry, name: str
    ) -> tuple[dict[str, Any], ...]:
        crate = self._aliases.get(name, name)
        return tuple(server.crates.get(crate.lower(), []))

    monkeypatch.setattr(
        _cargo_registry.CargoSparseRegistry, "entries", _mock_probe_entries
    )

    def _mock_cargo_prove(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        cwd = Path(kwargs["cwd"])
        if "generate-lockfile" in argv:
            (cwd / "Cargo.lock").write_text(
                '[[package]]\nname = "app-rs"\nversion = "0.1.0"\n'
                '[[package]]\nname = "serde"\nversion = "1.0.200"\n'
                '[[package]]\nname = "libc"\nversion = "0.2.155"\n',
                encoding="utf-8",
            )
            return SimpleNamespace(code=0, stdout="", stderr="")
        if "update" in argv:
            pkg_spec = argv[argv.index("-p") + 1]
            precise = argv[argv.index("--precise") + 1]
            lock = (cwd / "Cargo.lock").read_text("utf-8")
            if pkg_spec == "serde":
                lock = lock.replace('version = "1.0.200"', f'version = "{precise}"', 1)
            if pkg_spec == "libc":
                lock = lock.replace('version = "0.2.155"', f'version = "{precise}"', 1)
            (cwd / "Cargo.lock").write_text(lock, encoding="utf-8")
            return SimpleNamespace(code=0, stdout="", stderr="")
        if "metadata" in argv:
            return SimpleNamespace(
                code=0,
                stdout=json.dumps(
                    {"packages": [{"name": "app-rs", "version": "0.1.0"}]}
                ),
                stderr="",
            )
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", _mock_cargo_prove)
    ctx_test = _step_ctx(
        ws,
        app_pkg,
        phase="test",
        step="rust",
        fn=_steps.isolated_test_rust,
        reads=("resolution", "release-dirs"),
        provides=(("resolved", "table"),),
        given={"resolution": "floor", "release-dirs": [core_dir / "dist"]},
    )
    _steps.isolated_test_rust(ctx_test)
    assert ctx_test.result("resolved") == {"app-rs": "0.1.0"}

    # Stale floor failure in combined floor leg
    def _mock_cargo_stale_floor(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        cwd = Path(kwargs["cwd"])
        if "generate-lockfile" in argv:
            (cwd / "Cargo.lock").write_text(
                '[[package]]\nname = "serde"\nversion = "1.0.200"\n', encoding="utf-8"
            )
            return SimpleNamespace(code=0, stdout="", stderr="")
        if "update" in argv:
            # Resolver refuses downgrade or leaves 1.0.200 in Cargo.lock
            return SimpleNamespace(
                code=1, stdout="", stderr="failed to select serde 1.0.100"
            )
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", _mock_cargo_stale_floor)
    with pytest.raises(Failed, match="floor leg failed pinning serde"):
        _release.isolated_test(
            app_pkg, ws, resolution="floor", release_dirs=(core_dir / "dist",)
        )

    # Empty dir, missing dep in lock, duplicate dep version, target non-mapping, errors
    assert _release._direct_external_deps({"target": "bad"}, set()) == []
    assert _release._direct_external_deps({"target": {"cfg(unix)": "bad"}}, set()) == []
    sample_lock = tmp_path / "sample.lock"
    sample_lock.write_text('package = ["bad", {name = ""}]\n', encoding="utf-8")
    assert _release._locked_crate_versions(sample_lock) == {}

    # _sparse_probes_for_prove fallback when resolve_registries fails
    with monkeypatch.context() as mp_sp:
        mp_sp.setattr(
            "livery.workshop.resolve_registries",
            lambda *_a, **_k: (_ for _ in ()).throw(Failed("no")),
        )
        _named, defs = _release._sparse_probes_for_prove(ws, {})
        assert defs[0]._base == "https://index.crates.io"

    # Missing rdir, same-crate rdir, store="releases" restore, private URL fallback
    app_unpack = tmp_path / "empty-rdir"
    fake_forge2 = FakeForge()
    fake_forge2.create_repo("acme", "ws2", private=False, description="ws")
    fake_repo2 = fake_forge2.repository("acme", "ws2")
    with monkeypatch.context() as mp_iso:
        mp_iso.setattr(
            "livery.workshop._forge_lane.this_repository", lambda _r: fake_repo2
        )
        mp_iso.setattr(
            "livery.workshop._tokens.forge_token", lambda *_a, **_k: ("tok", "env")
        )
        mp_iso.setattr(
            _release,
            "restore_from_releases",
            lambda *_a, **_k: core_dir / "dist" / "core-rs-0.1.0.crate",
        )
        (ws / "workshop.toml").write_text(
            BASE_WS
            + '[forge]\nkind = "github"\nowner = "acme"\n\n'
            + '[[registries.cargo]]\nstore = "releases"\n'
            + '[[registries.cargo]]\nurl = "https://index.crates.io/"\n'
            + '[[registries.cargo]]\nurl = "https://art.acme.test/cargo/"\n'
            + 'publish = "https://art.acme.test/cargo"\n',
            encoding="utf-8",
        )
        mp_iso.setattr(
            footman,
            "run",
            lambda argv, **kw: (
                SimpleNamespace(
                    code=0,
                    stdout=json.dumps(
                        {"packages": ["skip", {"name": "app-rs", "version": "0.1.0"}]}
                    ),
                    stderr="",
                )
                if "metadata" in argv
                else SimpleNamespace(code=0, stdout="", stderr="")
            ),
        )
        nover_sib = ws / "packages" / "nover-sib"
        nover_sib.mkdir(parents=True)
        (nover_sib / "workshop.toml").write_text("", encoding="utf-8")
        (nover_sib / "Cargo.toml").write_text(
            '[package]\nname = "serde"\n', encoding="utf-8"
        )
        assert _release.isolated_test(
            app_pkg,
            ws,
            resolution="latest",
            release_dirs=(app_unpack, app_dir / "dist"),
        ) == {"app-rs": "0.1.0"}
        shutil.rmtree(nover_sib)

        # No config rendered for crates.io only; probe multi-HTTP fallback in floor
        (ws / "workshop.toml").write_text(
            BASE_WS
            + '[forge]\nkind = "github"\nowner = "acme"\n\n'
            + '[[registries.cargo]]\nstore = "releases"\n'
            + '[[registries.cargo]]\nurl = "https://art1.acme.test/missing/"\n'
            + '[[registries.cargo]]\nurl = "https://art2.acme.test/"\n',
            encoding="utf-8",
        )
        _named_p, def_p = _release._sparse_probes_for_prove(ws, {})
        assert len(def_p) == 3
        assert def_p[-1]._base == "https://index.crates.io"
        with monkeypatch.context() as mp_p:
            calls_p: list[str] = []

            def _entries_miss_then_hit(
                self_p: Any, name: str
            ) -> tuple[dict[str, Any], ...]:
                calls_p.append(self_p._base)
                if "missing" in self_p._base:
                    return ()
                return ({"vers": "1.0.100"},)

            mp_p.setattr(
                _cargo_registry.CargoSparseRegistry, "entries", _entries_miss_then_hit
            )
            floor_scratch = tmp_path / "floor_scratch"
            floor_scratch.mkdir()
            (floor_scratch / "Cargo.lock").write_text(
                '[[package]]\nname = "serde"\nversion = "1.0.100"\n', encoding="utf-8"
            )
            _release._apply_combined_floor(
                ws,
                app_pkg,
                floor_scratch,
                {"dependencies": {"serde": "^1.0"}},
                set(),
                {},
            )
            assert len(calls_p) >= 2

        # 401 on an earlier private probe falls through to crates.io;
        # a 401 on the final probe still raises ForgeError.
        with monkeypatch.context() as mp_401:
            seen_401: list[str] = []

            def _entries_401_then_hit(
                self_p: Any, name: str
            ) -> tuple[dict[str, Any], ...]:
                del name
                seen_401.append(self_p._base)
                if "index.crates.io" not in self_p._base:
                    raise ForgeError(
                        "cargo sparse index refused serde: HTTP 401", status=401
                    )
                return ({"vers": "1.0.100"},)

            mp_401.setattr(
                _cargo_registry.CargoSparseRegistry, "entries", _entries_401_then_hit
            )
            _release._apply_combined_floor(
                ws,
                app_pkg,
                floor_scratch,
                {"dependencies": {"serde": "^1.0"}},
                set(),
                {},
            )
            assert any("index.crates.io" in b for b in seen_401)

            def _entries_all_401(self_p: Any, name: str) -> tuple[dict[str, Any], ...]:
                del self_p, name
                raise ForgeError(
                    "cargo sparse index refused serde: HTTP 401", status=401
                )

            mp_401.setattr(
                _cargo_registry.CargoSparseRegistry, "entries", _entries_all_401
            )
            with pytest.raises(ForgeError, match="HTTP 401"):
                _release._apply_combined_floor(
                    ws,
                    app_pkg,
                    floor_scratch,
                    {"dependencies": {"serde": "^1.0"}},
                    set(),
                    {},
                )

        (ws / "workshop.toml").write_text(
            BASE_WS + '[[registries.cargo]]\nurl = "https://index.crates.io/"\n',
            encoding="utf-8",
        )
        assert _release.isolated_test(core_pkg, ws, resolution="latest") == {
            "app-rs": "0.1.0"
        }
        with monkeypatch.context() as mp_fail:
            mp_fail.setattr(
                "livery.workshop.resolve_registries",
                lambda *_a, **_k: (_ for _ in ()).throw(Failed("no reg")),
            )
            assert _release.isolated_test(core_pkg, ws, resolution="latest") == {
                "app-rs": "0.1.0"
            }

        from livery.extensions.rust import _workspace as _ws_mod

        (ws / "workshop.toml").write_text(
            BASE_WS + "[registries]\ncargo = []\n", encoding="utf-8"
        )
        assert _ws_mod._committed_cargo_registries(ws) == ()
        (ws / "workshop.toml").write_text(
            BASE_WS
            + '[forge]\nkind = "gitea"\nowner = "acme"\nurl = "https://git.acme.test"\n'
            + '[registries]\ncargo = ["skip", { store = "forge" }]\n',
            encoding="utf-8",
        )
        assert _ws_mod._committed_cargo_registries(ws) == (
            ("forge", "https://git.acme.test/api/packages/acme/cargo/"),
        )

    # Restore workshop.toml and test floor failures + metadata + cargo test errors
    (ws / "workshop.toml").write_text(
        BASE_WS
        + '[forge]\nkind = "gitea"\nowner = "acme"\nurl = "https://git.acme.test"\n'
        + '[[registries.cargo]]\nstore = "forge"\n',
        encoding="utf-8",
    )
    server.crates["serde"] = [{"vers": "2.0.0"}]
    with pytest.raises(Failed, match="found no non-yanked version of serde"):
        _release.isolated_test(
            app_pkg, ws, resolution="floor", release_dirs=(core_dir / "dist",)
        )

    # _apply_combined_floor edge cases: empty deps, generate fail, missing/drift lock
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(code=1, stdout="", stderr="gen fail"),
    )
    with pytest.raises(Failed, match="floor leg generate-lockfile failed"):
        _release._apply_combined_floor(ws, app_pkg, tmp_path, {}, set(), {})
    monkeypatch.setattr(
        footman, "run", lambda *_a, **_k: SimpleNamespace(code=0, stdout="", stderr="")
    )
    _release._apply_combined_floor(ws, app_pkg, tmp_path, {}, set(), {})

    server.crates["serde"] = [{"vers": "1.0.100"}, {"vers": "1.0.200"}]

    def _mock_floor_edges(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        cwd = Path(kwargs["cwd"])
        if "generate-lockfile" in argv:
            (cwd / "Cargo.lock").write_text(
                '[[package]]\nname = "serde"\nversion = "1.0.100"\n', encoding="utf-8"
            )
        if "metadata" in argv:
            return SimpleNamespace(
                code=0,
                stdout=json.dumps(
                    {"packages": [{"name": "app-rs", "version": "0.1.0"}]}
                ),
                stderr="",
            )
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", _mock_floor_edges)
    _release.isolated_test(
        app_pkg, ws, resolution="floor", release_dirs=(core_dir / "dist",)
    )

    def _mock_floor_multi_and_drift(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        cwd = Path(kwargs["cwd"])
        if "generate-lockfile" in argv:
            (cwd / "Cargo.lock").write_text(
                '[[package]]\nname = "serde"\nversion = "1.0.150"\n'
                '[[package]]\nname = "serde"\nversion = "1.0.200"\n',
                encoding="utf-8",
            )
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", _mock_floor_multi_and_drift)
    with pytest.raises(Failed, match="combined floor leg could not keep serde"):
        _release.isolated_test(
            app_pkg, ws, resolution="floor", release_dirs=(core_dir / "dist",)
        )

    # Cargo test exit != 0 & cargo metadata exit != 0
    monkeypatch.setattr(
        _release, "download_from_sparse_registry", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        footman,
        "run",
        lambda argv, **_k: SimpleNamespace(code=2, stdout="", stderr="test boom"),
    )
    with pytest.raises(Failed, match=r"isolated Cargo tests .* failed"):
        _release.isolated_test(app_pkg, ws, resolution="latest")
    monkeypatch.setattr(
        footman,
        "run",
        lambda argv, **_k: SimpleNamespace(
            code=1 if "metadata" in argv else 0, stdout="", stderr="meta boom"
        ),
    )
    with pytest.raises(Failed, match="cargo metadata in"):
        _release.isolated_test(app_pkg, ws, resolution="latest")

    # Restore from non-crates.io sparse HTTP registry when store="releases" absent
    with monkeypatch.context() as mp_sparse:
        fetched_calls: list[tuple[str, str, str]] = []

        def _fake_sparse_dl(url: str, crate: str, ver: str, **_kw: Any) -> Path | None:
            fetched_calls.append((url, crate, ver))
            if "miss" in url:
                return None
            return core_dir / "dist" / "core-rs-0.1.0.crate"

        mp_sparse.setattr(
            _release,
            "download_from_sparse_registry",
            _fake_sparse_dl,
        )
        mp_sparse.setattr(
            footman,
            "run",
            lambda argv, **_k: (
                SimpleNamespace(
                    code=0,
                    stdout=json.dumps(
                        {"packages": [{"name": "app-rs", "version": "0.1.0"}]}
                    ),
                    stderr="",
                )
                if "metadata" in argv
                else SimpleNamespace(code=0, stdout="", stderr="")
            ),
        )
        (ws / "workshop.toml").write_text(
            BASE_WS
            + '[[registries.cargo]]\nurl = "https://miss.acme.test/cargo/"\n'
            + '[[registries.cargo]]\nurl = "https://art.acme.test/cargo/"\n',
            encoding="utf-8",
        )
        assert _release.isolated_test(app_pkg, ws, resolution="latest") == {
            "app-rs": "0.1.0"
        }
        assert fetched_calls == [
            ("https://miss.acme.test/cargo/", "core-rs", "0.1.0"),
            ("https://art.acme.test/cargo/", "core-rs", "0.1.0"),
        ]
        # Verify _sparse_probes_for_prove keeps crates.io fallback after forge URL
        _n_forge, defs_forge = _release._sparse_probes_for_prove(ws, {})
        assert defs_forge[-1]._base == "https://index.crates.io"
        # Verify no duplicate crates.io when already configured
        (ws / "workshop.toml").write_text(
            BASE_WS + '[[registries.cargo]]\nurl = "https://index.crates.io/"\n',
            encoding="utf-8",
        )
        _n_cio, defs_cio = _release._sparse_probes_for_prove(ws, {})
        assert [p._base for p in defs_cio] == ["https://index.crates.io"]

    # _only_stamp_files_dirty allows conanfile.py alongside Cargo.toml
    with monkeypatch.context() as mp_dirty:
        mp_dirty.setattr(
            git,
            "call",
            lambda *_a, **_k: SimpleNamespace(
                code=0,
                stdout=" M packages/core-rs/conanfile.py\0",
                stderr="",
            ),
        )
        assert _release._only_stamp_files_dirty(ws, core_pkg) is True

    # Head leg with Cargo.lock succeeds
    (ws / "Cargo.lock").write_text("# lock\n", encoding="utf-8")
    monkeypatch.setattr(footman, "run", _mock_cargo_prove)
    assert _release.isolated_test(core_pkg, ws, resolution="head") == {
        "app-rs": "0.1.0"
    }

    # Head leg lockfile resolution failure refuses loudly
    monkeypatch.setattr(
        footman,
        "run",
        lambda argv, **_k: SimpleNamespace(
            code=101 if "metadata" in argv else 0,
            stdout="",
            stderr="lockfile prune failed",
        ),
    )
    with pytest.raises(Failed, match="head leg lockfile resolution failed"):
        _release.isolated_test(core_pkg, ws, resolution="head")
    monkeypatch.setattr(footman, "run", _mock_cargo_prove)

    # publish_rust context & step branches
    ctx_ro = _step_ctx(
        ws,
        core_pkg,
        phase="publish",
        step="rust",
        fn=_steps.publish_rust,
        reads=("version", "registry-target"),
        provides=(("rust-published", "bool"),),
        given={
            "version": "0.1.0",
            "registry-target": RegistryTarget(
                kind="cargo", url="", read_only=True
            ).to_table(),
        },
    )
    _steps.publish_rust(ctx_ro)
    assert ctx_ro.result("rust-published") is False

    ctx_priv_pub = _step_ctx(
        ws,
        priv_pkg,
        phase="publish",
        step="rust",
        fn=_steps.publish_rust,
        reads=("version", "registry-target"),
        provides=(("rust-published", "bool"),),
        given={
            "version": "0.1.0",
            "registry-target": RegistryTarget(kind="cargo", url="").to_table(),
        },
    )
    _steps.publish_rust(ctx_priv_pub)
    assert ctx_priv_pub.result("rust-published") is None
    assert _publish.isolated_publisher(priv_pkg) is None

    # store = "releases" upload_release_assets delegation
    monkeypatch.setattr(
        "livery.workshop.upload_release_assets",
        lambda *_a, **_k: True,
    )
    assert (
        _publish.publish_artifact(
            core_pkg,
            ws,
            version="0.1.0",
            target=RegistryTarget(kind="cargo", url="", releases=True),
        )
        is True
    )
    with pytest.raises(Failed, match="no Cargo distributions"):
        _publish.publish_artifact(
            priv_pkg,
            ws,
            version="0.1.0",
            target=RegistryTarget(kind="cargo", url="", releases=True),
        )

    # CargoIsolatedPublisher missing files, OIDC, HTTP upload, empty targets refusal
    pub_impl = _publish.isolated_publisher(core_pkg)
    assert pub_impl is not None
    assert (
        pub_impl.upload(
            core_pkg,
            ws,
            version="0.1.0",
            target=RegistryTarget(kind="cargo", url="", read_only=True),
        )
        is False
    )
    with pytest.raises(Failed, match="no Cargo registry target configured"):
        pub_impl.registry_for(ws, core_pkg, ())

    monkeypatch.setattr(
        _cargo_registry.CargoSparseRegistry, "versions", lambda self, name: ("0.1.0",)
    )
    pub_impl.validate_wave(
        ws,
        (core_pkg,),
        (
            RegistryTarget(
                kind="cargo",
                url="https://index.crates.io/",
                publish_url="https://crates.io",
                oidc=True,
            ),
        ),
        {},
    )
    monkeypatch.setattr(
        _cargo_registry.CargoSparseRegistry, "versions", lambda self, name: ()
    )
    monkeypatch.setenv("CARGO_REGISTRY_TOKEN", "boot-tok")
    pub_impl.validate_wave(
        ws,
        (core_pkg, core_pkg),
        (
            RegistryTarget(
                kind="cargo",
                url="https://index.crates.io/",
                publish_url="https://crates.io",
                oidc=True,
            ),
        ),
        {},
    )
    monkeypatch.delenv("CARGO_REGISTRY_TOKEN")
    with pytest.raises(Failed, match="RFC 3691"):
        pub_impl.upload(
            core_pkg,
            ws,
            version="0.1.0",
            target=RegistryTarget(
                kind="cargo",
                url="https://index.crates.io/",
                publish_url="https://crates.io",
                oidc=True,
            ),
        )
    monkeypatch.setattr(
        _publish, "exchange_crates_io_oidc_token", lambda *_a, **_k: "oidc-tok"
    )
    monkeypatch.setattr(_publish, "put_crate_new", lambda *_a, **_k: True)
    (core_dir / "dist" / "core-rs-0.1.0.cargo-publish.json").write_text(
        '{"name":"core-rs","vers":"0.1.0"}', encoding="utf-8"
    )
    assert (
        pub_impl.upload(
            core_pkg,
            ws,
            version="0.1.0",
            target=RegistryTarget(
                kind="cargo",
                url="https://art.acme.test/index/",
                publish_url="https://art.acme.test/pub",
                oidc=True,
            ),
        )
        is True
    )
    assert (
        _publish.publish_artifact(
            core_pkg,
            ws,
            version="0.1.0",
            target=RegistryTarget(
                kind="cargo",
                url="https://art.acme.test/index/",
                publish_url="https://art.acme.test/pub",
            ),
        )
        is True
    )

    (core_dir / "dist" / "core-rs-0.1.0.cargo-publish.json").unlink()
    with pytest.raises(Failed, match="missing Cargo publish metadata"):
        pub_impl.upload(
            core_pkg,
            ws,
            version="0.1.0",
            target=RegistryTarget(
                kind="cargo", url="", publish_url="https://crates.io"
            ),
        )
    (core_dir / "dist" / "core-rs-0.1.0.crate").unlink()
    with pytest.raises(Failed, match="missing built crate archive"):
        pub_impl.upload(
            core_pkg,
            ws,
            version="0.1.0",
            target=RegistryTarget(
                kind="cargo", url="", publish_url="https://crates.io"
            ),
        )


# --- 5. Live Cargo binary packaging + combined floor + local-registry --------


def test_live_cargo_build_release_combined_floor_and_local_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    if not _try_provision_rust(ws, monkeypatch):
        pytest.skip("rust 1.100.1 is not cached in the offline toolroom store")
    (ws / "workshop.toml").write_text(BASE_WS, encoding="utf-8")
    core_dir = ws / "packages" / "core"
    _make_crate(
        core_dir,
        crate_name="core-rs",
        version="0.1.0",
        lib_rs="/// Return two.\npub fn two() -> i32 { 2 }\n",
        test_rs="use core_rs::two;\n#[test]\nfn ok() { assert_eq!(two(), 2); }\n",
    )
    (core_dir / "workshop.toml").write_text("", encoding="utf-8")
    (ws / "Cargo.toml").write_text(
        '[workspace]\nresolver = "2"\nmembers = ["packages/core"]\n', encoding="utf-8"
    )
    _init_git(ws)
    _commit_all(ws, "init")

    core_pkg = Package(core_dir, "packages/core", "acme-core", (), extensions=("rust",))
    dist = _release.build_release(core_pkg, ws, epoch=1700000000)
    crate_file = dist / "core-rs-0.1.0.crate"
    meta_file = dist / "core-rs-0.1.0.cargo-publish.json"
    assert crate_file.is_file() and meta_file.is_file()
    meta = json.loads(meta_file.read_text("utf-8"))
    assert meta["name"] == "core-rs" and meta["vers"] == "0.1.0"

    # Run latest isolated_test on real cargo!
    resolved = _release.isolated_test(core_pkg, ws, resolution="latest")
    assert resolved["core-rs"] == "0.1.0"

    # Materialize into Cargo local-registry and prove fresh consumer builds against it
    local_reg = tmp_path / "local-reg"
    _cargo_registry.materialize_local_registry(
        local_reg, crate_path=crate_file, publish_json_path=meta_file
    )
    consumer = tmp_path / "consumer"
    _make_crate(
        consumer,
        crate_name="consumer-rs",
        version="0.1.0",
        lib_rs="pub fn double() -> i32 { core_rs::two() * 2 }\n",
        extra_toml='[dependencies]\ncore-rs = "0.1.0"\n',
        test_rs=(
            "use consumer_rs::double;\n"
            "#[test]\n"
            "fn works() { assert_eq!(double(), 4); }\n"
        ),
    )
    (consumer / ".cargo").mkdir()
    (consumer / ".cargo" / "config.toml").write_text(
        f'[source.crates-io]\nreplace-with = "local-reg"\n\n'
        f'[source.local-reg]\nlocal-registry = "{local_reg.as_posix()}"\n',
        encoding="utf-8",
    )
    cargo = _toolchain._resolve_rust_tool(ws, "cargo")
    res = subprocess.run(
        [str(cargo), "test", "--offline"],
        cwd=consumer,
        env=_toolchain.rust_env(ws),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"consumer failed:\n{res.stdout}\n{res.stderr}"

    # Verify combined floor failure on real cargo when declared floor fails to resolve
    bad_floor = tmp_path / "bad-floor-unpack"
    bad_floor.mkdir()
    (bad_floor / "src").mkdir()
    (bad_floor / "src" / "lib.rs").write_text("pub fn x() {}\n", encoding="utf-8")
    (bad_floor / "Cargo.toml").write_text(
        '[package]\nname = "bad-floor"\nversion = "0.1.0"\nedition = "2024"\n\n'
        '[dependencies]\ncore-rs = ">=0.0.1"\n',
        encoding="utf-8",
    )
    (bad_floor / ".cargo").mkdir()
    (bad_floor / ".cargo" / "config.toml").write_text(
        f'[source.crates-io]\nreplace-with = "local-reg"\n\n'
        f'[source.local-reg]\nlocal-registry = "{local_reg.as_posix()}"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        _cargo_registry.CargoSparseRegistry,
        "entries",
        lambda self, name: (
            ({"vers": "0.0.1", "yanked": False}, {"vers": "0.1.0", "yanked": False})
            if name == "core-rs"
            else ()
        ),
    )
    # Seed lock at 0.1.0 so update -p core-rs --precise 0.0.1 runs against Cargo!
    res_gen = subprocess.run(
        [str(cargo), "generate-lockfile", "--offline"],
        cwd=bad_floor,
        env=_toolchain.rust_env(ws),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_gen.returncode == 0
    bad_pkg = Package(
        bad_floor, "packages/bad-floor", "bad-floor", (), extensions=("rust",)
    )
    with pytest.raises(Failed, match=r"floor leg failed pinning core-rs to 0\.0\.1"):
        _release._apply_combined_floor(
            ws,
            bad_pkg,
            bad_floor,
            {
                "dependencies": {"core-rs": ">=0.0.1"},
            },
            set(),
            {},
        )


def test_reachable_patched_paths_filters_unused_and_handles_diamond(
    tmp_path: Path,
) -> None:
    b_dir = tmp_path / "b"
    c_dir = tmp_path / "c"
    u_dir = tmp_path / "unused"
    for d, content in (
        (
            b_dir,
            '[package]\nname = "b-rs"\nversion = "0.1.0"\n'
            '[dependencies]\nc-rs = "0.1.0"\nitoa = "1.0"\n',
        ),
        (c_dir, '[package]\nname = "c-rs"\nversion = "0.1.0"\n'),
        (u_dir, '[package]\nname = "unused-rs"\nversion = "0.1.0"\n'),
    ):
        d.mkdir()
        (d / "Cargo.toml").write_text(content, encoding="utf-8")
    root_toml = {
        "package": {"name": "a-rs", "version": "0.1.0"},
        "dependencies": {"b-rs": "0.1.0", "c-rs": "0.1.0", "serde": "1.0"},
    }
    filtered = _release._reachable_patched_paths(
        root_toml,
        {"b-rs": b_dir, "c-rs": c_dir, "unused-rs": u_dir},
    )
    assert filtered == {"b-rs": b_dir, "c-rs": c_dir}


def test_live_multicrate_unpublished_sibling_package_and_head_prove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    if not _try_provision_rust(ws, monkeypatch):
        pytest.skip("rust 1.100.1 is not cached in the offline toolroom store")
    (ws / "workshop.toml").write_text(BASE_WS, encoding="utf-8")
    core_dir = ws / "packages" / "core"
    cli_dir = ws / "packages" / "cli"
    extra_dir = ws / "packages" / "extra"
    _make_crate(
        core_dir,
        crate_name="mc-core-rs",
        version="0.1.0",
        lib_rs="/// Return answer.\npub fn answer() -> i32 { 7 }\n",
        test_rs=(
            "use mc_core_rs::answer;\n#[test]\nfn ok() { assert_eq!(answer(), 7); }\n"
        ),
    )
    _make_crate(
        cli_dir,
        crate_name="mc-cli-rs",
        version="0.1.0",
        extra_toml=(
            '[dependencies]\nmc-core-rs = { path = "../core", version = "0.1.0" }\n'
        ),
        test_rs=("#[test]\nfn bin_ok() { assert_eq!(mc_core_rs::answer(), 7); }\n"),
    )
    (cli_dir / "src" / "lib.rs").unlink()
    (cli_dir / "src" / "main.rs").write_text(
        'fn main() { println!("{}", mc_core_rs::answer()); }\n',
        encoding="utf-8",
    )
    _make_crate(
        extra_dir,
        crate_name="mc-extra-rs",
        version="0.1.0",
        lib_rs="/// Unrelated member.\npub fn extra() -> i32 { 9 }\n",
    )
    for d in (core_dir, cli_dir, extra_dir):
        (d / "workshop.toml").write_text("", encoding="utf-8")
    (ws / "Cargo.toml").write_text(
        '[workspace]\nresolver = "2"\n'
        'members = ["packages/core", "packages/cli", "packages/extra"]\n',
        encoding="utf-8",
    )
    _init_git(ws)
    _commit_all(ws, "init")
    cargo = _toolchain._resolve_rust_tool(ws, "cargo")
    lock_res = subprocess.run(
        [str(cargo), "generate-lockfile", "--offline"],
        cwd=ws,
        env=_toolchain.rust_env(ws),
        capture_output=True,
        text=True,
        check=False,
    )
    assert lock_res.returncode == 0, lock_res.stderr

    core_pkg = Package(core_dir, "packages/core", "mc-core", (), extensions=("rust",))
    cli_pkg = Package(cli_dir, "packages/cli", "mc-cli", (), extensions=("rust",))
    extra_pkg = Package(
        extra_dir, "packages/extra", "mc-extra", (), extensions=("rust",)
    )

    core_dist = _release.build_release(core_pkg, ws, epoch=1700000000)
    cli_dist = _release.build_release(cli_pkg, ws, epoch=1700000000)
    extra_dist = _release.build_release(extra_pkg, ws, epoch=1700000000)
    rdirs = (core_dist, cli_dist, extra_dist)

    with tarfile.open(cli_dist / "mc-cli-rs-0.1.0.crate", "r:gz") as tf:
        assert not any(name.endswith("/Cargo.lock") for name in tf.getnames())

    for pkg, expected_key in ((core_pkg, "mc-core-rs"), (cli_pkg, "mc-cli-rs")):
        for leg in ("floor", "latest", "head"):
            resolved = _release.isolated_test(
                pkg, ws, release_dirs=rdirs, resolution=leg
            )
            assert resolved[expected_key] == "0.1.0"


# --- 6. Acceptance scenarios: digest, OIDC 0.1.0, GitHub, fan-out, Tier-1 CLI ---


def test_acceptance_phase11_isolated_wave_oidc_dual_fanout_and_tier1_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered_rust: None
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        BASE_WS
        + '[forge]\nkind = "github"\nowner = "acme"\n\n'
        + '[[registries.cargo]]\nurl = "https://index.crates.io/"\n'
        + 'publish = "https://crates.io"\noidc = true\n',
        encoding="utf-8",
    )
    (ws / "packages" / "core").mkdir(parents=True)
    (ws / "packages" / "app").mkdir(parents=True)
    (ws / "packages" / "core" / "workshop.toml").write_text("", encoding="utf-8")
    (ws / "packages" / "app" / "workshop.toml").write_text(
        '[[depends]]\npath = "packages/core"\nkind = "runtime"\nfloor = "0.1.0"\n',
        encoding="utf-8",
    )
    _make_crate(ws / "packages" / "core", crate_name="core-rs", version="0.1.0")
    _make_crate(
        ws / "packages" / "app",
        crate_name="app-rs",
        version="0.2.0",
        extra_toml=(
            '[dependencies]\ncore-rs = { path = "../core", version = "0.1.0" }\n'
        ),
    )
    _init_git(ws)
    base_sha = _commit_all(ws, "chore: base")
    (ws / ".release-manifests").mkdir()
    (ws / ".release-manifests" / "wave.json").write_text(
        json.dumps(
            {
                "version": 1,
                "mined-at": base_sha,
                "members": [
                    {"dir": "core", "version": "0.1.0"},
                    {"dir": "app", "version": "0.2.0"},
                ],
            }
        ),
        encoding="utf-8",
    )
    head = _commit_all(
        ws,
        "chore(release): released acme-core 0.1.0, acme-app 0.2.0\n\n"
        f"Changelog-At: {base_sha}\n",
    )
    _add_bare_origin(tmp_path, ws)

    def _fake_build(pkg: Package, root: Path, *, epoch: int = 0) -> Path:
        del root, epoch
        dist = pkg.directory / "dist"
        dist.mkdir(parents=True, exist_ok=True)
        crate = _manifest.crate_name_of(pkg)
        ver = "0.1.0" if crate == "core-rs" else "0.2.0"
        _write_fake_crate(dist / f"{crate}-{ver}.crate", crate_name=crate, version=ver)
        (dist / f"{crate}-{ver}.cargo-publish.json").write_text(
            json.dumps({"name": crate, "vers": ver, "deps": [], "features": {}}),
            encoding="utf-8",
        )
        return dist

    monkeypatch.setattr(_release, "build_release", _fake_build)
    manifest_path = build_release_dists(ws, ref=head)
    assert manifest_path.is_file()

    # Acceptance 1: SHA-256 mismatch in .release-dists.json refuses BEFORE upload!
    app_crate = ws / "packages" / "app" / "dist" / "app-rs-0.2.0.crate"
    orig_bytes = app_crate.read_bytes()
    app_crate.write_bytes(b"tampered!")
    with pytest.raises(Failed, match="digest mismatch"):
        isolated_publish_wave(ws, ref=head, probe_timeout=2.0, probe_poll=0.01)
    app_crate.write_bytes(orig_bytes)

    # Wire in-memory crates.io + secondary endpoint + GitHub OIDC endpoint
    crates_io = _InMemoryCargoServer("https://crates.io", require_auth=True)
    # app-rs already exists on crates.io; core-rs is brand-new 0.1.0!
    crates_io.crates["app-rs"] = [
        {"name": "app-rs", "vers": "0.1.0", "deps": [], "cksum": "aa"}
    ]

    class _DispatchOpener:
        def __init__(self, *servers: _InMemoryCargoServer) -> None:
            self.servers = servers

        def open(self, req: urllib.request.Request, timeout: int = 30) -> Any:
            del timeout
            url = req.full_url
            if "oidc.gh.invalid" in url:
                return _fake_http_response(200, b'{"value":"gh-jwt"}', url)
            if url.endswith("/api/v1/trusted_publishing/tokens"):
                return _fake_http_response(200, b'{"token":"oidc-short-tok"}', url)
            for srv in self.servers:
                if url.startswith(srv.base) or (
                    srv.base == "https://crates.io"
                    and url.startswith("https://index.crates.io")
                ):
                    if req.get_method() == "PUT":
                        return srv.handle_put(req)
                    base_orig = srv.base
                    try:
                        if url.startswith("https://index.crates.io"):
                            srv.base = "https://index.crates.io"
                        return srv.handle_get(req)
                    finally:
                        srv.base = base_orig
            raise urllib.error.URLError(f"unexpected URL {url}")

    monkeypatch.setattr(
        _cargo_registry, "_default_opener", lambda: _DispatchOpener(crates_io)
    )

    # Acceptance 2a: Uncreated 0.1.0 crate with oidc=true and no token refuses pre-wave!
    monkeypatch.delenv("CARGO_REGISTRY_TOKEN", raising=False)
    monkeypatch.delenv("CARGO_ID_TOKEN", raising=False)
    with pytest.raises(Failed, match="RFC 3691") as caught:
        isolated_publish_wave(ws, ref=head, probe_timeout=2.0, probe_poll=0.01)
    assert "core-rs" in str(caught.value)
    assert "CARGO_REGISTRY_TOKEN" in str(caught.value)
    assert crates_io.uploads == []  # Zero uploads attempted before refusal!

    # Acceptance 2b: Setting CARGO_REGISTRY_TOKEN bootstraps 0.1.0; app uses OIDC!
    monkeypatch.setenv("CARGO_REGISTRY_TOKEN", "bootstrap-tok")
    monkeypatch.setenv("CARGO_ID_TOKEN", "oidc-jwt-for-existing")
    outcome = isolated_publish_wave(ws, ref=head, probe_timeout=2.0, probe_poll=0.01)
    assert len(outcome.receipts) == 2
    assert [(name, ver) for name, ver, _m, _b in crates_io.uploads] == [
        ("core-rs", "0.1.0"),
        ("app-rs", "0.2.0"),
    ]
    assert crates_io.auth_headers == ["bootstrap-tok", "oidc-short-tok"]
    tags = git.tags(ws)
    assert "packages/core/v0.1.0" in tags
    assert "packages/app/v0.2.0" in tags

    # Acceptance 4: [registries] source = "forge" on GitHub refuses Cargo crates!
    (ws / "workshop.toml").write_text(
        BASE_WS
        + '[forge]\nkind = "github"\nowner = "acme"\n[registries]\nsource = "forge"\n',
        encoding="utf-8",
    )
    with pytest.raises(Failed, match=r"github.*cargo|cargo.*github"):
        resolve_registries(ws, "cargo")
    with pytest.raises(Failed, match=r"github.*cargo|cargo.*github"):
        isolated_publish_wave(ws, ref=head, probe_timeout=2.0, probe_poll=0.01)

    # Acceptance 5a: Dual-target fan-out + duplicate-tolerant re-run!
    art_srv = _InMemoryCargoServer("https://art.acme.test/cargo", require_auth=True)
    kellnr_srv = _InMemoryCargoServer(
        "https://kellnr.acme.test/cargo", require_auth=True
    )
    (ws / "workshop.toml").write_text(
        BASE_WS
        + '[forge]\nkind = "github"\nowner = "acme"\n\n'
        + '[[registries.cargo]]\nurl = "https://art.acme.test/cargo/"\n'
        + 'publish = "https://art.acme.test/cargo"\ntoken-env = "ART_TOKEN"\n'
        + '[[registries.cargo]]\nurl = "https://kellnr.acme.test/cargo/"\n'
        + 'publish = "https://kellnr.acme.test/cargo"\ntoken-env = "KELLNR_TOKEN"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("ART_TOKEN", "art-secret")
    monkeypatch.setenv("KELLNR_TOKEN", "kellnr-secret")
    monkeypatch.setattr(
        _cargo_registry, "_default_opener", lambda: _DispatchOpener(art_srv, kellnr_srv)
    )
    # Delete existing receipt tags so wave uploads both packages to both HTTP registries
    for t in ("packages/core/v0.1.0", "packages/app/v0.2.0"):
        git.run(ws, "tag", "-d", t)
        git.run(ws, "push", "origin", f":refs/tags/{t}")

    outcome_dual = isolated_publish_wave(
        ws, ref=head, probe_timeout=2.0, probe_poll=0.01
    )
    assert len(outcome_dual.receipts) == 2
    assert [(n, v) for n, v, _m, _b in art_srv.uploads] == [
        ("core-rs", "0.1.0"),
        ("app-rs", "0.2.0"),
    ]
    assert [(n, v) for n, v, _m, _b in kellnr_srv.uploads] == [
        ("core-rs", "0.1.0"),
        ("app-rs", "0.2.0"),
    ]
    assert art_srv.auth_headers == ["Bearer art-secret", "Bearer art-secret"]
    assert kellnr_srv.auth_headers == ["Bearer kellnr-secret", "Bearer kellnr-secret"]

    # Acceptance 5b: Explicit store = "releases" upload & local-registry restore!
    fake_forge = FakeForge()
    fake_forge.create_repo("acme", "ws", private=False, description="ws")
    fake_repo = fake_forge.repository("acme", "ws")
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _r: fake_repo
    )
    monkeypatch.setattr(
        "livery.workshop._tokens.forge_token", lambda *_a, **_k: ("tok", "env")
    )
    (ws / "workshop.toml").write_text(
        BASE_WS
        + '[forge]\nkind = "github"\nowner = "acme"\n\n'
        + '[[registries.cargo]]\nstore = "releases"\n',
        encoding="utf-8",
    )
    for t in ("packages/core/v0.1.0", "packages/app/v0.2.0"):
        git.run(ws, "tag", "-d", t)
        git.run(ws, "push", "origin", f":refs/tags/{t}")

    from livery.workshop import _publish as workshop_publish

    orig_cut_tag = workshop_publish.cut_tag

    def _synced_cut_tag(root_path: Path, tag_name: str, target_ref: str) -> None:
        orig_cut_tag(root_path, tag_name, target_ref)
        fake_forge._require_repo("acme", "ws").tags[tag_name] = target_ref

    monkeypatch.setattr(workshop_publish, "cut_tag", _synced_cut_tag)
    outcome_rel = isolated_publish_wave(
        ws, ref=head, probe_timeout=2.0, probe_poll=0.01
    )
    assert len(outcome_rel.receipts) == 2
    assert fake_repo.release.get("packages/core/v0.1.0") is not None
    assert fake_repo.release.get("packages/app/v0.2.0") is not None

    restored_dir = tmp_path / "restored-local-registry"
    restored_crate = _cargo_registry.restore_from_releases(
        ws, "core-rs", "0.1.0", dest=restored_dir, crate_name="core-rs"
    )
    assert restored_crate == restored_dir / "core-rs-0.1.0.crate"
    assert (restored_dir / "index" / "co" / "re" / "core-rs").is_file()

    # Acceptance 6 (isolated subprocess): python -I executes without workspace hooks
    # such as tasks.py / setup.sh / .repo.env and without running cargo!
    (ws / "tasks.py").write_text(
        "raise RuntimeError('POISONED tasks.py!')\n", encoding="utf-8"
    )
    (ws / "setup.sh").write_text("exit 99\n", encoding="utf-8")
    (ws / ".repo.env").write_text("POISON=1\n", encoding="utf-8")
    (ws / "workshop.toml").write_text(
        BASE_WS
        + '[forge]\nkind = "github"\nowner = "acme"\n\n'
        + '[[registries.cargo]]\nurl = "https://art.acme.test/cargo/"\n'
        + 'publish = "https://art.acme.test/cargo"\n',
        encoding="utf-8",
    )
    sub_env = {
        k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")
    }
    sub_env["CARGO_REGISTRY_TOKEN"] = "sub-tok"
    # Subprocess cannot use _DispatchOpener, so verify --receipts-only when tags exist.
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "livery.workshop._publish_entry",
            "--root",
            str(ws),
            "--ref",
            head,
            "--receipts-only",
        ],
        cwd=ws,
        env=sub_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"_publish_entry failed:\n{proc.stdout}\n{proc.stderr}"
    assert "2 member(s) verified and tagged" in proc.stdout

    # Also verify CI trigger wires livery-extensions-rust and omits PYPI_TOKEN!
    from livery.workshop._ci_generate import generate
    from livery.workshop._isolated import PINS_DIR, pin_file_name

    (ws / "workshop.toml").write_text(
        BASE_WS
        + '[forge]\nkind = "github"\nowner = "acme"\n\n'
        + '[[registries.cargo]]\nurl = "https://index.crates.io/"\n'
        + 'publish = "https://crates.io"\noidc = true\n',
        encoding="utf-8",
    )
    (ws / "uv.lock").write_text(
        "version = 1\n\n"
        '[[package]]\nname = "livery-workshop"\nversion = "0.22.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        'wheels = [{ url = "https://pypi.org/livery_workshop-0.22.0-py3-none-any.whl", '
        'hash = "sha256:' + ("a" * 64) + '" }]\n\n'
        '[[package]]\nname = "livery-extensions-rust"\nversion = "0.1.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        "wheels = [{ url = "
        '"https://pypi.org/livery_extensions_rust-0.1.0-py3-none-any.whl", '
        'hash = "sha256:' + ("b" * 64) + '" }]\n',
        encoding="utf-8",
    )
    files = generate(ws)
    yml = files[".github/workflows/release.yml"]
    assert "PYPI_TOKEN" not in yml
    assert "CARGO_REGISTRY_TOKEN" in yml
    assert "id-token: write" in yml
    pin_rel = (
        f"{PINS_DIR}/{pin_file_name('livery-workshop', ('livery-extensions-rust',))}"
    )
    assert "livery-extensions-rust==0.1.0" in files[pin_rel]
    (ws / "workshop.toml").write_text(
        BASE_WS
        + '[forge]\nkind = "gitlab"\nowner = "acme"\nurl = "https://gitlab.example"\n\n'
        + '[[registries.cargo]]\nurl = "https://index.crates.io/"\n'
        + 'publish = "https://crates.io"\noidc = true\n',
        encoding="utf-8",
    )
    gl_files = generate(ws)
    assert "CARGO_ID_TOKEN" in gl_files[".gitlab-ci.yml"]


def test_live_gitea_lodge_cargo_wave_and_consumer_rehearsal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live Gitea lodge rehearsal: multi-crate wave + releases + consumer resolve."""
    from livery.forge import GiteaForge
    from livery.forge.testing import lodge_credentials

    creds = lodge_credentials("gitea", name="rust-p11-e2e")
    if not creds:
        pytest.skip("live Gitea lodge 'rust-p11-e2e' is not running")
    ws = tmp_path / "lodge-ws"
    ws.mkdir()
    if not _try_provision_rust(ws, monkeypatch):
        pytest.skip("rust 1.100.1 is not cached in the offline toolroom store")

    url = creds["GITEA_URL"].rstrip("/")
    token = creds["GITEA_TOKEN"]
    owner = "livery"
    forge = GiteaForge(f"{url}/api/v1", token=token)
    repo_name = f"rust-wave-{os.getpid()}"
    rel_repo_name = f"rust-rel-{os.getpid()}"
    forge.create_repo(owner, repo_name, private=False)
    forge.create_repo(owner, rel_repo_name, private=False)

    scheme, _, rest = url.partition("://")
    push_url = f"{scheme}://livery-admin:{token}@{rest}/{owner}/{repo_name}.git"
    rel_push_url = f"{scheme}://livery-admin:{token}@{rest}/{owner}/{rel_repo_name}.git"
    (ws / "workshop.toml").write_text(
        BASE_WS
        + f'[forge]\nkind = "gitea"\nowner = "{owner}"\nurl = "{url}"\n\n'
        + '[[registries.cargo]]\nstore = "forge"\n',
        encoding="utf-8",
    )
    (ws / "packages" / "core").mkdir(parents=True)
    (ws / "packages" / "app").mkdir(parents=True)
    (ws / "packages" / "core" / "workshop.toml").write_text("", encoding="utf-8")
    (ws / "packages" / "app" / "workshop.toml").write_text(
        '[[depends]]\npath = "packages/core"\nkind = "runtime"\nfloor = "0.1.0"\n',
        encoding="utf-8",
    )
    core_crate = f"core-rs-{os.getpid()}"
    app_crate = f"app-rs-{os.getpid()}"
    _make_crate(
        ws / "packages" / "core",
        crate_name=core_crate,
        version="0.1.0",
        lib_rs="/// Answer forty-two.\npub fn answer() -> i32 { 42 }\n",
    )
    _make_crate(
        ws / "packages" / "app",
        crate_name=app_crate,
        version="0.2.0",
        lib_rs=(
            "pub fn doubled() -> i32 {\n"
            f"    {core_crate.replace('-', '_')}::answer() * 2\n"
            "}\n"
        ),
        extra_toml=(
            "[dependencies]\n"
            f'{core_crate} = {{ path = "../core", version = "0.1.0", '
            'registry = "forge" }\n'
        ),
    )
    (ws / "Cargo.toml").write_text(
        '[workspace]\nresolver = "2"\nmembers = ["packages/core", "packages/app"]\n',
        encoding="utf-8",
    )
    (ws / ".cargo").mkdir()
    (ws / ".cargo" / "config.toml").write_text(
        _workspace.render_cargo_config(ws), encoding="utf-8"
    )
    cargo = _toolchain._resolve_rust_tool(ws, "cargo")
    lock_res = subprocess.run(
        [str(cargo), "generate-lockfile"],
        cwd=ws,
        env=_toolchain.rust_env(ws),
        capture_output=True,
        text=True,
        check=False,
    )
    assert lock_res.returncode == 0, lock_res.stderr

    _init_git(ws)
    git.run(ws, "remote", "add", "origin", push_url)
    base_sha = _commit_all(ws, "chore: seed rust workspace")
    (ws / ".release-manifests").mkdir()
    (ws / ".release-manifests" / "wave.json").write_text(
        json.dumps(
            {
                "version": 1,
                "mined-at": base_sha,
                "members": [
                    {"dir": "core", "version": "0.1.0"},
                    {"dir": "app", "version": "0.2.0"},
                ],
            }
        ),
        encoding="utf-8",
    )
    head = _commit_all(
        ws,
        "chore(release): released acme-core 0.1.0, acme-app 0.2.0\n\n"
        f"Changelog-At: {base_sha}\n",
    )
    git.run(ws, "push", "-q", "-u", "origin", "main")

    monkeypatch.setenv("GITEA_URL", url)
    monkeypatch.setenv("GITEA_TOKEN", token)
    monkeypatch.setenv("FORGE_TOKEN", token)
    build_release_dists(ws, ref=head)

    sub_env = {
        k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")
    }
    sub_env["GITEA_URL"] = url
    sub_env["GITEA_TOKEN"] = token
    sub_env["FORGE_TOKEN"] = token
    sub_env["CARGO_REGISTRY_TOKEN"] = token
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "livery.workshop._publish_entry",
            "--root",
            str(ws),
            "--ref",
            head,
            "--probe-timeout",
            "30",
        ],
        cwd=ws,
        env=sub_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"_publish_entry failed:\n{proc.stdout}\n{proc.stderr}"

    # Verify Gitea sparse index serves both published crates and receipt tags exist!
    live_probe = _cargo_registry.CargoSparseRegistry(
        f"{url}/api/packages/{owner}/cargo/", token=token
    )
    assert "0.1.0" in live_probe.versions(core_crate)
    assert "0.2.0" in live_probe.versions(app_crate)
    remote_tags = git.call(ws, "ls-remote", "--tags", "origin")
    assert "refs/tags/packages/core/v0.1.0" in remote_tags.stdout
    assert "refs/tags/packages/app/v0.2.0" in remote_tags.stdout

    # Verify store = "releases" against live Gitea release assets + verified restore!
    rel_ws = tmp_path / "rel-ws"
    rel_ws.mkdir()
    (rel_ws / "workshop.toml").write_text(
        BASE_WS
        + f'[forge]\nkind = "gitea"\nowner = "{owner}"\nurl = "{url}"\n\n'
        + '[[registries.cargo]]\nstore = "releases"\n',
        encoding="utf-8",
    )
    (rel_ws / "packages" / "core").mkdir(parents=True)
    (rel_ws / "packages" / "core" / "workshop.toml").write_text("", encoding="utf-8")
    _make_crate(rel_ws / "packages" / "core", crate_name=core_crate, version="0.1.0")
    shutil.copytree(
        ws / "packages" / "core" / "dist", rel_ws / "packages" / "core" / "dist"
    )
    _init_git(rel_ws)
    git.run(rel_ws, "remote", "add", "origin", rel_push_url)
    rel_sha = _commit_all(rel_ws, "chore: seed releases repo")
    git.run(rel_ws, "push", "-q", "-u", "origin", "main")
    git.run(rel_ws, "tag", "packages/core/v0.1.0", rel_sha)
    git.run(rel_ws, "push", "-q", "origin", "packages/core/v0.1.0")

    core_pkg_rel = Package(
        rel_ws / "packages" / "core",
        "packages/core",
        "acme-core",
        (),
        extensions=("rust",),
    )
    assert (
        _publish.publish_artifact(
            core_pkg_rel,
            rel_ws,
            version="0.1.0",
            target=RegistryTarget(kind="cargo", url="", releases=True),
        )
        is True
    )
    restored = _cargo_registry.restore_from_releases(
        rel_ws,
        "acme-core",
        "0.1.0",
        dest=tmp_path / "lodge-restored-reg",
        crate_name=core_crate,
    )
    assert restored.is_file()

    # Resolve & compile published crates from Gitea's sparse index in fresh consumer!
    consumer = tmp_path / "lodge-consumer"
    _make_crate(
        consumer,
        crate_name="lodge-consumer-rs",
        version="0.1.0",
        lib_rs=(
            f"pub fn out() -> i32 {{ {app_crate.replace('-', '_')}::doubled() }}\n"
        ),
        extra_toml=(
            "[dependencies]\n"
            f'{app_crate} = {{ version = "0.2.0", registry = "forge" }}\n'
        ),
        test_rs=(
            "use lodge_consumer_rs::out;\n#[test]\nfn ok() { assert_eq!(out(), 84); }\n"
        ),
    )
    (consumer / ".cargo").mkdir()
    (consumer / ".cargo" / "config.toml").write_text(
        f'[registries.forge]\nindex = "sparse+{url}/api/packages/{owner}/cargo/"\n',
        encoding="utf-8",
    )
    cons_env = _toolchain.rust_env(ws)
    cons_env["CARGO_REGISTRIES_FORGE_TOKEN"] = f"Bearer {token}"
    cons_res = subprocess.run(
        [str(cargo), "test"],
        cwd=consumer,
        env=cons_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert cons_res.returncode == 0, (
        f"consumer resolve/test failed:\n{cons_res.stdout}\n{cons_res.stderr}"
    )


def test_download_from_sparse_registry_variants(tmp_path: Path) -> None:
    """Exercise ``download_from_sparse_registry`` config, templates, and errors."""
    crate_bytes = b"fake-crate-archive-bytes"
    cksum = hashlib.sha256(crate_bytes).hexdigest()

    class _Opener:
        def __init__(self, handler: Any) -> None:
            self.handler = handler
            self.urls: list[str] = []

        def open(self, req: urllib.request.Request, timeout: int = 30) -> Any:
            del timeout
            self.urls.append(req.full_url)
            return self.handler(req)

    def _http_err(url: str, code: int) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(
            url, code, f"HTTP {code}", HTTPMessage(), io.BytesIO(b"")
        )

    def _index_body(vers: str, digest: str) -> bytes:
        return (
            json.dumps({"name": "core-rs", "vers": vers, "cksum": digest}).encode(
                "utf-8"
            )
            + b"\n"
        )

    # 1. Marker template expansion + SHA-256 verification
    def _marker_handler(req: urllib.request.Request) -> Any:
        if req.full_url.endswith("/co/re/core-rs"):
            return _fake_http_response(200, _index_body("0.2.0", cksum), req.full_url)
        if req.full_url.endswith("/config.json"):
            cfg = {
                "dl": "https://dl.acme.test/{lowerprefix}/{crate}/{version}/{sha256-checksum}.crate"
            }
            return _fake_http_response(
                200, json.dumps(cfg).encode("utf-8"), req.full_url
            )
        if req.full_url == f"https://dl.acme.test/co/re/core-rs/0.2.0/{cksum}.crate":
            return _fake_http_response(200, crate_bytes, req.full_url)
        raise _http_err(req.full_url, 404)

    op1 = _Opener(_marker_handler)
    got1 = _cargo_registry.download_from_sparse_registry(
        "https://idx.acme.test/",
        "core-rs",
        "0.2.0",
        dest=tmp_path / "d1",
        token="tok",
        opener=op1,
    )
    assert got1 == tmp_path / "d1" / "core-rs-0.2.0.crate"
    assert got1 is not None
    assert got1.read_bytes() == crate_bytes

    # 2. Missing version in index -> None
    assert (
        _cargo_registry.download_from_sparse_registry(
            "https://idx.acme.test/",
            "core-rs",
            "9.9.9",
            dest=tmp_path / "d2",
            opener=op1,
        )
        is None
    )

    # 3. config.json without markers appends /{crate}/{version}/download
    def _nomarker_handler(req: urllib.request.Request) -> Any:
        if req.full_url.endswith("/co/re/core-rs"):
            return _fake_http_response(200, _index_body("0.1.0", ""), req.full_url)
        if req.full_url.endswith("/config.json"):
            return _fake_http_response(
                200,
                json.dumps({"dl": "https://dl.acme.test/crates"}).encode("utf-8"),
                req.full_url,
            )
        if req.full_url == "https://dl.acme.test/crates/core-rs/0.1.0/download":
            return _fake_http_response(200, crate_bytes, req.full_url)
        raise _http_err(req.full_url, 404)

    got3 = _cargo_registry.download_from_sparse_registry(
        "https://idx.acme.test/",
        "core-rs",
        "0.1.0",
        dest=tmp_path / "d3",
        opener=_Opener(_nomarker_handler),
    )
    assert got3 == tmp_path / "d3" / "core-rs-0.1.0.crate"

    # 4. config.json 404 falls back to <base>/api/v1/crates; dl 404 -> None
    def _cfg404_dl404(req: urllib.request.Request) -> Any:
        if req.full_url.endswith("/co/re/core-rs"):
            return _fake_http_response(200, _index_body("0.1.0", cksum), req.full_url)
        raise _http_err(req.full_url, 404)

    assert (
        _cargo_registry.download_from_sparse_registry(
            "https://idx.acme.test/",
            "core-rs",
            "0.1.0",
            dest=tmp_path / "d4",
            opener=_Opener(_cfg404_dl404),
        )
        is None
    )

    # 5. config.json 500 -> ForgeError; bad JSON -> ForgeError; empty dl uses default
    def _cfg500(req: urllib.request.Request) -> Any:
        if req.full_url.endswith("/co/re/core-rs"):
            return _fake_http_response(200, _index_body("0.1.0", cksum), req.full_url)
        raise _http_err(req.full_url, 500)

    with pytest.raises(ForgeError, match="config refused"):
        _cargo_registry.download_from_sparse_registry(
            "https://idx.acme.test/",
            "core-rs",
            "0.1.0",
            dest=tmp_path / "d5",
            opener=_Opener(_cfg500),
        )

    def _cfg_bad_json(req: urllib.request.Request) -> Any:
        if req.full_url.endswith("/co/re/core-rs"):
            return _fake_http_response(200, _index_body("0.1.0", cksum), req.full_url)
        return _fake_http_response(200, b"{not-json", req.full_url)

    with pytest.raises(ForgeError, match=r"config at .* is unreadable"):
        _cargo_registry.download_from_sparse_registry(
            "https://idx.acme.test/",
            "core-rs",
            "0.1.0",
            dest=tmp_path / "d5b",
            opener=_Opener(_cfg_bad_json),
        )

    # 6. download 500 -> ForgeError; URLError -> ForgeError; checksum mismatch -> Failed
    def _dl500(req: urllib.request.Request) -> Any:
        if req.full_url.endswith("/co/re/core-rs"):
            return _fake_http_response(200, _index_body("0.1.0", cksum), req.full_url)
        if req.full_url.endswith("/config.json"):
            return _fake_http_response(200, b"{}", req.full_url)
        raise _http_err(req.full_url, 500)

    with pytest.raises(ForgeError, match="download refused"):
        _cargo_registry.download_from_sparse_registry(
            "https://idx.acme.test/",
            "core-rs",
            "0.1.0",
            dest=tmp_path / "d6",
            opener=_Opener(_dl500),
        )

    def _dl_urlerr(req: urllib.request.Request) -> Any:
        if req.full_url.endswith("/co/re/core-rs"):
            return _fake_http_response(200, _index_body("0.1.0", cksum), req.full_url)
        if req.full_url.endswith("/config.json"):
            raise _http_err(req.full_url, 404)
        raise urllib.error.URLError("offline")

    with pytest.raises(ForgeError, match=r"download at .* is unreachable"):
        _cargo_registry.download_from_sparse_registry(
            "https://idx.acme.test/",
            "core-rs",
            "0.1.0",
            dest=tmp_path / "d7",
            opener=_Opener(_dl_urlerr),
        )

    def _dl_bad_cksum(req: urllib.request.Request) -> Any:
        if req.full_url.endswith("/co/re/core-rs"):
            return _fake_http_response(
                200, _index_body("0.1.0", "0" * 64), req.full_url
            )
        if req.full_url.endswith("/config.json"):
            raise _http_err(req.full_url, 404)
        return _fake_http_response(200, crate_bytes, req.full_url)

    with pytest.raises(Failed, match="checksum mismatch"):
        _cargo_registry.download_from_sparse_registry(
            "https://idx.acme.test/",
            "core-rs",
            "0.1.0",
            dest=tmp_path / "d8",
            opener=_Opener(_dl_bad_cksum),
        )

    def _cfg_non_dict(req: urllib.request.Request) -> Any:
        if req.full_url.endswith("/co/re/core-rs"):
            return _fake_http_response(200, _index_body("0.1.0", cksum), req.full_url)
        if req.full_url.endswith("/config.json"):
            return _fake_http_response(200, b"[]", req.full_url)
        return _fake_http_response(200, crate_bytes, req.full_url)

    non_dict_out = _cargo_registry.download_from_sparse_registry(
        "https://idx.acme.test/",
        "core-rs",
        "0.1.0",
        dest=tmp_path / "d9",
        opener=_Opener(_cfg_non_dict),
    )
    assert non_dict_out == tmp_path / "d9" / "core-rs-0.1.0.crate"
