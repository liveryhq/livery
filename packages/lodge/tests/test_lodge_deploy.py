"""Tests for lodge local deploys, static preview server, and Docker bind-mount."""

from __future__ import annotations

import os
import sys
import threading
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from livery import git
from livery.footman import Failed
from livery.lodge import _preview as preview_mod
from livery.lodge._config import (
    render_workshop_config,
    sync_local_workshop_config_cache,
)
from livery.lodge._docker import render_compose_yaml
from livery.lodge._lifecycle import describe, lodge_logs, open_lodge
from livery.lodge._paths import Lodge
from livery.lodge._preview import (
    list_deployed_targets,
    make_preview_server,
    start_preview,
    stop_preview,
)
from livery.lodge._runners import parse_runners
from livery.workshop import (
    DeployResult,
    ResolvedDestination,
    deploy_destinations,
    resolve_destinations,
)
from livery.workshop._destinations import (
    LOCAL_FOLDER_PROVIDER,
    DestinationFieldSpec,
    DestinationKindSpec,
    DestinationProviderSpec,
    register_destination_kind,
    register_destination_provider,
)
from livery.workshop._forge_config import CACHE_DIR_ENV


def _init_repo(path: Path, *, origin: str, contract: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    env = {
        **dict(os.environ),
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "t@e.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "t@e.invalid",
    }
    git.run(path, "init", "-q", "--initial-branch=main", env=env)
    git.run(path, "remote", "add", "origin", origin, env=env)
    (path / "workshop.toml").write_text(contract, encoding="utf-8")
    return path


def test_lodge_local_deploy_site_bucket_custom_local_and_fail_closed_http_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: lodge workshop-config -> fm deploy -> HTTP 200 static preview."""
    data_root = tmp_path / "data"
    wc_cache = tmp_path / "wc-cache"
    monkeypatch.setenv(CACHE_DIR_ENV, str(wc_cache))
    monkeypatch.setattr("livery.lodge._paths.data_dir", lambda: data_root)

    # Register destination kinds (neutral site, bucket, custom webhook, non-file dns).
    register_destination_kind(DestinationKindSpec(kind="site", extension="test-site"))
    register_destination_kind(
        DestinationKindSpec(
            kind="bucket",
            fields=(
                DestinationFieldSpec(name="prefix", types=("str",)),
                DestinationFieldSpec(name="immutable", types=("strs",)),
                DestinationFieldSpec(name="last", types=("strs",)),
                DestinationFieldSpec(name="delete-stale", types=("bool",)),
            ),
            extension="test-bucket",
        )
    )
    register_destination_kind(DestinationKindSpec(kind="webhook", extension="test-ext"))
    register_destination_kind(DestinationKindSpec(kind="dns", extension="test-ext"))
    register_destination_provider(
        DestinationProviderSpec(name="prod-site", kind="site", extension="test-site")
    )
    register_destination_provider(
        DestinationProviderSpec(
            name="prod-bucket", kind="bucket", extension="test-bucket"
        )
    )
    register_destination_provider(
        DestinationProviderSpec(
            name="prod-webhook", kind="webhook", extension="test-ext"
        )
    )
    register_destination_provider(
        DestinationProviderSpec(name="prod-dns", kind="dns", extension="test-ext")
    )

    # Synthetic third-party local=true provider for webhook.
    hook_calls: list[str] = []
    mod = types.ModuleType("_test_lodge_synth")

    def _run_hook(
        root: Path, target: ResolvedDestination, *, dry_run: bool = False
    ) -> DeployResult:
        del root
        hook_calls.append(target.name)
        return DeployResult(
            target_name=target.name,
            kind=target.kind,
            provider="local-webhook",
            mode="local",
            files_written=1,
            dry_run=dry_run,
        )

    mod.run_hook = _run_hook  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "_test_lodge_synth", mod)
    register_destination_provider(
        DestinationProviderSpec(
            name="local-webhook",
            kind="webhook",
            local=True,
            main="_test_lodge_synth:run_hook",
            extension="test-ext",
        )
    )

    # Start a real in-process preview HTTP server serving <lodge>/deploys/.
    target = Lodge(name="demo", directory=data_root / "lodge" / "envs" / "demo")
    server = make_preview_server(target.deploys_dir)
    preview_port = int(server.server_address[1])
    preview_url = f"http://127.0.0.1:{preview_port}"
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        target.write_meta(
            {
                "name": "demo",
                "mode": "host",
                "forge": "gitea",
                "port": 51234,
                "preview_port": preview_port,
                "url": "http://localhost:51234",
                "org": "livery",
            }
        )
        cfg_toml = render_workshop_config(
            "demo",
            forge_kind="gitea",
            url="http://localhost:51234",
            owner="livery",
            runners=("demo-macos-arm64-01",),
            hosts=("macos-arm64",),
            local_root=str(target.deploys_dir),
            local_url=preview_url,
        )
        sync_local_workshop_config_cache(target, cfg_toml)

        # Workspace with site, bucket, webhook (has local=true), and dns (non-file).
        repo = _init_repo(
            tmp_path / "repo",
            origin="http://localhost:51234/livery/app.git",
            contract=(
                '[workspace]\nname = "app"\n'
                '[forge]\nkind = "github"\nowner = "prod-org"\n'
                '[[destinations.site]]\nname = "docs"\npath = "site"\n'
                'provider = "prod-site"\n'
                '[[destinations.bucket]]\nname = "tools"\npath = "dist"\n'
                'provider = "prod-bucket"\nprefix = "v1"\n'
                'immutable = ["objects/**"]\nlast = ["pointer.json"]\n'
                "delete-stale = true\n"
                '[[destinations.webhook]]\nname = "notify"\nprovider = "prod-webhook"\n'
                '[[destinations.dns]]\nname = "apex"\nprovider = "prod-dns"\n'
            ),
        )
        (repo / "site").mkdir()
        (repo / "site" / "index.html").write_text("<h1>Hello Lodge</h1>", "utf-8")
        (repo / "dist" / "objects").mkdir(parents=True)
        (repo / "dist" / "objects" / "a.bin").write_text("v1-blob", "utf-8")
        (repo / "dist" / "pointer.json").write_text('{"rev": 1}', "utf-8")
        (repo / "dist" / "old.txt").write_text("stale", "utf-8")

        resolved = {item.name: item for item in resolve_destinations(repo)}
        assert resolved["docs"].mode == "local"
        assert resolved["docs"].effective_provider == LOCAL_FOLDER_PROVIDER
        assert resolved["tools"].mode == "local"
        assert resolved["tools"].effective_provider == LOCAL_FOLDER_PROVIDER
        assert resolved["notify"].mode == "local"
        assert resolved["notify"].effective_provider == "local-webhook"
        assert resolved["apex"].mode == "skipped"
        assert "no local provider for kind 'dns'" in resolved["apex"].skip_reason

        results = {item.target_name: item for item in deploy_destinations(repo)}
        assert results["docs"].files_written == 1
        assert results["tools"].files_written == 3
        assert hook_calls == ["notify"]
        assert results["apex"].mode == "skipped"

        # Second deploy tests immutable skip + stale deletion.
        (repo / "dist" / "objects" / "a.bin").write_text("TAMPERED", "utf-8")
        (repo / "dist" / "pointer.json").write_text('{"rev": 2}', "utf-8")
        (repo / "dist" / "old.txt").unlink()
        res2 = {item.target_name: item for item in deploy_destinations(repo)}
        assert res2["tools"].files_skipped == 1
        assert res2["tools"].files_written == 1
        assert res2["tools"].files_deleted == 1

        # Verify HTTP 200 on root index, deployed site, and deployed bucket objects!
        with urllib.request.urlopen(f"{preview_url}/", timeout=5) as root_resp:
            assert root_resp.status == 200
            root_html = root_resp.read().decode("utf-8")
            assert "app/docs" in root_html
            assert "app/tools" in root_html

        with urllib.request.urlopen(f"{preview_url}/app/docs/", timeout=5) as site_resp:
            assert site_resp.status == 200
            assert "<h1>Hello Lodge</h1>" in site_resp.read().decode("utf-8")

        with urllib.request.urlopen(
            f"{preview_url}/app/tools/v1/objects/a.bin", timeout=5
        ) as blob_resp:
            assert blob_resp.status == 200
            assert blob_resp.read().decode("utf-8") == "v1-blob"

        with urllib.request.urlopen(
            f"{preview_url}/app/tools/v1/pointer.json", timeout=5
        ) as ptr_resp:
            assert ptr_resp.status == 200
            assert ptr_resp.read().decode("utf-8") == '{"rev": 2}'

        with pytest.raises(urllib.error.HTTPError) as not_found:
            urllib.request.urlopen(f"{preview_url}/app/tools/v1/old.txt", timeout=5)
        assert not_found.value.code == 404

        # list_deployed_targets reads receipt manifests cleanly.
        deployed = list_deployed_targets(target)
        assert [(d.repo, d.name, d.kind) for d in deployed] == [
            ("app", "docs", "site"),
            ("app", "tools", "bucket"),
        ]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_preview_lifecycle_docker_bind_mount_open_and_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preview daemon lifecycle, Docker bind-mount, open --preview, and logs."""
    data_root = tmp_path / "data"
    monkeypatch.setattr("livery.lodge._paths.data_dir", lambda: data_root)
    target = Lodge(name="pv", directory=data_root / "lodge" / "envs" / "pv")

    # Docker Compose mounts <lodge>/deploys at the identical path into runners.
    specs = parse_runners("container:linux-arm64")
    compose = render_compose_yaml(
        target,
        forge_kind="gitea",
        include_forge=True,
        port=51234,
        public_host="localhost",
        container_runners=[(1, specs[0], "pv-linux-arm64-01")],
    )
    assert f"- {target.deploys_dir}:{target.deploys_dir}" in compose

    # Preview lifecycle: start, idempotent reuse, stop, and exit-early refusal.
    alive: set[int] = set()
    spawned: list[list[str]] = []

    def _spawn(argv: list[str], *, cwd: Path, log: Path) -> int:
        del cwd
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("[preview] serving\n", encoding="utf-8")
        spawned.append(list(argv))
        pid = 51000 + len(spawned)
        alive.add(pid)
        return pid

    def _stop(pid: int) -> bool:
        alive.discard(pid)
        return True

    monkeypatch.setattr(preview_mod, "SPAWN", _spawn)
    monkeypatch.setattr(preview_mod, "ALIVE", lambda pid: pid in alive)
    monkeypatch.setattr(preview_mod, "STOP", _stop)
    monkeypatch.setattr(preview_mod, "HEALTHY", lambda _url: True)

    url, port, pid = start_preview(target)
    assert url == f"http://localhost:{port}"
    assert pid == 51001
    target.write_meta(
        {
            "name": "pv",
            "mode": "host",
            "forge": "gitea",
            "port": 51234,
            "preview_port": port,
            "url": "http://localhost:51234",
        }
    )

    # Second call reuses running preview daemon without spawning again.
    url2, port2, pid2 = start_preview(target)
    assert (url2, port2, pid2) == (url, port, pid)
    assert len(spawned) == 1

    # open_lodge(preview=True), describe(), and lodge_logs(service="preview").
    opened: list[str] = []
    monkeypatch.setattr("livery.lodge._lifecycle.OPEN_BROWSER", opened.append)
    open_url, _, _ = open_lodge("pv", preview=True, open_browser=True)
    assert open_url == url
    assert opened == [url]
    assert f"preview {url}" in describe(target)
    log_lines = lodge_logs("pv", service="preview")
    assert any("[preview] serving" in line for line in log_lines)

    stopped = stop_preview(target)
    assert any("preview 51001 stopped" in line for line in stopped)
    assert not target.preview_pid_file.exists()

    # Refusal when preview process exits before answering health check.
    monkeypatch.setattr(preview_mod, "HEALTHY", lambda _url: False)
    monkeypatch.setattr(preview_mod, "ALIVE", lambda _pid: False)
    with pytest.raises(Failed, match="exited before answering"):
        start_preview(target)

    # Timeout refusal when preview stays alive without answering.
    monkeypatch.setattr(preview_mod, "ALIVE", lambda _pid: True)
    monkeypatch.setattr(preview_mod, "PREVIEW_HEALTH_TIMEOUT", 0.05)
    with pytest.raises(Failed, match="did not answer"):
        start_preview(target)

    # Empty deploys root renders helpful placeholder; malformed manifests ignored.
    empty_lodge = Lodge(name="empty", directory=data_root / "lodge" / "envs" / "empty")
    empty_lodge.write_meta({"name": "empty", "mode": "host", "forge": "gitea"})
    assert list_deployed_targets(empty_lodge) == ()
    with pytest.raises(Failed, match="no preview URL"):
        open_lodge("empty", preview=True, open_browser=False)
    bad_dir = empty_lodge.deploys_dir / ".manifests" / "app"
    bad_dir.mkdir(parents=True)
    (bad_dir / "bad.json").write_text("{not json", encoding="utf-8")
    (bad_dir / "list.json").write_text("[]", encoding="utf-8")
    assert list_deployed_targets(empty_lodge) == ()
    assert b"No targets deployed yet" in preview_mod._render_root_index(
        empty_lodge.deploys_dir
    )

    # _default_healthy probes a real server and returns False for a refusal.
    srv = make_preview_server(empty_lodge.deploys_dir)
    srv_port = int(srv.server_address[1])
    t = threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True)
    t.start()
    try:
        assert preview_mod._default_healthy(f"http://127.0.0.1:{srv_port}") is True
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)

    def refused(*_a: object, **_kw: object) -> object:
        raise urllib.error.URLError(ConnectionRefusedError())

    with monkeypatch.context() as closed:
        closed.setattr(urllib.request, "urlopen", refused)
        assert preview_mod._default_healthy("http://127.0.0.1:1") is False

    # CLI main() exits cleanly on KeyboardInterrupt.
    class _FakeServer:
        def serve_forever(self) -> None:
            raise KeyboardInterrupt

        def server_close(self) -> None:
            pass

    monkeypatch.setattr(
        preview_mod, "make_preview_server", lambda *_a, **_kw: _FakeServer()
    )
    assert (
        preview_mod.main(["--root", str(empty_lodge.deploys_dir), "--port", "0"]) == 0
    )
