"""Hermetic branch-and-statement coverage tests for _host, _lifecycle, and _docker."""

from __future__ import annotations

import io
import platform
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from livery import git
from livery.footman import Failed, Result
from livery.forge import ForgeError, GiteaForge, GitlabForge
from livery.forge.testing import FakeForge
from livery.lodge import _docker as docker_mod
from livery.lodge import _host as host_mod
from livery.lodge import _lifecycle as lifecycle_mod
from livery.lodge import _populate as populate_mod
from livery.lodge import _runners as runners_mod
from livery.lodge._paths import host_qualifier, lodge, workshop_config_cache_dir
from livery.lodge._runners import RunnerSpec, parse_runners


class _FakeHTTPResp:
    def __init__(self, status: int = 200) -> None:
        self.status = status

    def __enter__(self) -> _FakeHTTPResp:
        return self

    def __exit__(self, *_a: Any) -> None:
        return None


def _setup_data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_root = tmp_path / "data"
    wc_cache = tmp_path / "wc-cache"
    monkeypatch.setenv("WORKSHOP_CONFIG_CACHE_DIR", str(wc_cache))
    monkeypatch.setattr("livery.lodge._paths.data_dir", lambda: data_root)
    monkeypatch.setattr("livery.lodge._tools.data_dir", lambda: data_root)
    return data_root


# --- _host.py ----------------------------------------------------------------


def test_host_probes_start_bootstrap_runner_and_restart_edges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover _host probes, start, bootstrap, runner, up_host, and restart edges."""
    _setup_data_root(tmp_path, monkeypatch)
    monkeypatch.setattr(host_mod, "this_host", lambda: "macos-arm64")
    monkeypatch.setattr(runners_mod, "this_host", lambda: "macos-arm64")

    # _healthy True and _token_works 200 / 401.
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *_a, **_kw: _FakeHTTPResp(200)
    )
    assert host_mod._healthy("http://127.0.0.1:9") is True
    assert host_mod._token_works("http://127.0.0.1:9", "tok") is True
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *_a, **_kw: _FakeHTTPResp(401)
    )
    assert host_mod._token_works("http://127.0.0.1:9", "tok") is False

    target = lodge("host-edges")
    fake_exe = tmp_path / "gitea"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")

    # Pre-create app.ini so _start_gitea skips writing it, explicit free port,
    # then process dies before answering health check.
    target.app_ini.parent.mkdir(parents=True, exist_ok=True)
    target.app_ini.write_text("# existing\n", encoding="utf-8")
    monkeypatch.setattr(host_mod, "port_in_use", lambda _p, host="127.0.0.1": False)
    monkeypatch.setattr(host_mod, "SPAWN", lambda *_a, **_kw: 41001)
    monkeypatch.setattr(host_mod, "HEALTHY", lambda _u: False)
    monkeypatch.setattr(host_mod, "ALIVE", lambda _p: False)
    with pytest.raises(Failed, match="exited before answering"):
        host_mod._start_gitea(target, fake_exe, port=52111)

    # Process stays alive, sleeps, then times out.
    monkeypatch.setattr(host_mod, "ALIVE", lambda _p: True)
    monkeypatch.setattr(host_mod, "HEALTH_TIMEOUT", 0.05)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    # Drive monotonic so first loop iteration sleeps and second exits the while loop.
    ticks = iter([0.0, 0.01, 1.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks))
    with pytest.raises(Failed, match="did not answer"):
        host_mod._start_gitea(target, fake_exe, port=52111)
    monkeypatch.undo()

    _setup_data_root(tmp_path, monkeypatch)
    monkeypatch.setattr(host_mod, "this_host", lambda: "macos-arm64")
    monkeypatch.setattr(runners_mod, "this_host", lambda: "macos-arm64")
    target = lodge("host-boot")

    # _bootstrap_admin_token: admin user creation failure.
    monkeypatch.setattr(host_mod, "TOKEN_WORKS", lambda _u, _t: False)
    monkeypatch.setattr(
        "livery.lodge._host.footman.run",
        lambda *_a, **_kw: Result(code=1, stdout="", stderr="db locked"),
    )
    with pytest.raises(Failed, match="admin user creation failed"):
        host_mod._bootstrap_admin_token(target, fake_exe, "http://localhost:52112")

    # _bootstrap_admin_token: user create ok (or already exists), token mint fails.
    def _mint_fail(argv: list[str], **_kw: Any) -> Result:
        if "generate-access-token" in argv:
            return Result(code=1, stdout="", stderr="mint boom")
        return Result(code=1, stdout="", stderr="user already exists")

    monkeypatch.setattr("livery.lodge._host.footman.run", _mint_fail)
    with pytest.raises(Failed, match="API token generation failed"):
        host_mod._bootstrap_admin_token(target, fake_exe, "http://localhost:52112")

    # start_host_gitea_runner: registration failure and with_docker=True spawn.
    monkeypatch.setattr(host_mod, "ALIVE", lambda _p: False)
    monkeypatch.setattr(
        "livery.lodge._host.footman.run",
        lambda *_a, **_kw: Result(code=1, stdout="", stderr="bad reg token"),
    )
    with pytest.raises(Failed, match="registration failed"):
        host_mod.start_host_gitea_runner(
            target, fake_exe, 1, "http://localhost:52112", "regtok"
        )

    spawn_kwargs: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "livery.lodge._host.footman.run",
        lambda *_a, **_kw: Result(code=0, stdout="", stderr=""),
    )

    def _record_host_spawn(_argv: Any, **kw: Any) -> int:
        spawn_kwargs.append(kw)
        return 41002

    monkeypatch.setattr(host_mod, "SPAWN", _record_host_spawn)
    label, pid = host_mod.start_host_gitea_runner(
        target, fake_exe, 1, "http://localhost:52112", "regtok", with_docker=True
    )
    assert pid == 41002 and label.endswith("-01")
    assert spawn_kwargs[-1]["allow_docker"] is True

    # up_host: ForgeError during admin seeding, and seed_config=False.
    monkeypatch.setattr(
        host_mod,
        "SYNC_TOOLS",
        lambda _t, *, tools, **_kw: dict.fromkeys(tools, "1.0.0"),
    )
    monkeypatch.setattr(host_mod, "BINARY", lambda _t, _n, **_kw: fake_exe)
    monkeypatch.setattr(host_mod, "HEALTHY", lambda _u: True)
    monkeypatch.setattr(host_mod, "TOKEN_WORKS", lambda _u, _t: True)
    monkeypatch.setattr(
        "livery.lodge._host.footman.run",
        lambda argv, **_kw: Result(
            code=0,
            stdout="tok123\n" if "generate-access-token" in argv else "ok\n",
            stderr="",
        ),
    )

    class _BadAdminForge(FakeForge):
        @property
        def admin(self) -> Any:
            raise ForgeError("admin forbidden")

    monkeypatch.setattr(host_mod, "FORGE_FACTORY", lambda _u, _t: _BadAdminForge())
    with pytest.raises(Failed, match="admin seeding failed"):
        host_mod.up_host(
            lodge("host-adm-fail"),
            parse_runners("host", native_host="macos-arm64"),
            push_config=False,
        )

    monkeypatch.setattr(host_mod, "FORGE_FACTORY", lambda _u, _t: FakeForge())
    monkeypatch.setattr(
        host_mod,
        "start_preview",
        lambda _t: ("http://localhost:52199", 52199, 41099),
    )
    no_seed = lodge("host-noseed")
    host_mod.up_host(
        no_seed,
        parse_runners("host", native_host="macos-arm64"),
        seed_config=False,
        push_config=False,
    )
    assert no_seed.exists

    # restart_runners_host: missing url/token, no runners, and dead PID restart.
    empty_lodge = lodge("host-empty")
    with pytest.raises(Failed, match="has no URL or token"):
        host_mod.restart_runners_host(empty_lodge)

    no_runners = lodge("host-norunners")
    no_runners.write_meta({"name": "host-norunners", "url": "http://localhost:52200"})
    no_runners.write_secrets({"FORGE_TOKEN": "tok"})
    with pytest.raises(Failed, match="no runners registered"):
        host_mod.restart_runners_host(no_runners)

    r1 = no_runners.runner_dir(1)
    r1.mkdir(parents=True)
    (r1 / ".runner").write_text("{}", encoding="utf-8")
    (r1 / "runner.pid").write_text("49999\n", encoding="utf-8")
    monkeypatch.setattr(host_mod, "ALIVE", lambda _p: False)
    restarted = host_mod.restart_runners_host(no_runners)
    assert any("restarted (pid 41002)" in line for line in restarted)


# --- _lifecycle.py -----------------------------------------------------------


def test_lifecycle_edges_and_log_follow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover _lifecycle edges: forge conflict, docker create, down/rm, logs, cred."""
    _setup_data_root(tmp_path, monkeypatch)
    monkeypatch.setattr(runners_mod, "this_host", lambda: "macos-arm64")

    # Forge conflict on existing docker lodge.
    existing = lodge("forge-conflict")
    existing.write_meta({"name": "forge-conflict", "mode": "docker", "forge": "gitea"})
    with pytest.raises(Failed, match="already exists with forge gitea"):
        lifecycle_mod.up("forge-conflict", mode="docker", forge="gitlab")

    # up() when web_url and preview_url are empty.
    monkeypatch.setattr("livery.lodge._host.up_host", lambda *_a, **_kw: FakeForge())
    lifecycle_mod.up("quiet-up", mode="host", forge="gitea")

    # create() with URL source and mode="docker", with empty web_url and preview_url.
    monkeypatch.setattr(
        "livery.lodge._docker.up_docker", lambda *_a, **_kw: FakeForge()
    )
    monkeypatch.setattr(
        populate_mod,
        "populate_repository",
        lambda _t, _f, _s, *, into, **_kw: into,
    )
    created_path = lifecycle_mod.create(
        "https://example.invalid/org/sample.git",
        mode="docker",
        forge="gitea",
        into=str(tmp_path / "sample-co"),
    )
    assert created_path == tmp_path / "sample-co"

    # config_text missing cached file fails.
    no_cfg = lodge("no-cfg")
    no_cfg.write_meta(
        {
            "name": "no-cfg",
            "mode": "host",
            "forge": "gitea",
            "url": "http://localhost:52301",
        }
    )
    with pytest.raises(Failed, match="cached workshop-config not found"):
        lifecycle_mod.config_text("no-cfg")

    # down() on host lodge that also owns compose.yaml calls down_docker.
    mixed = lodge("mixed-host")
    mixed.write_meta({"name": "mixed-host", "mode": "host", "forge": "gitea"})
    (mixed.directory / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    monkeypatch.setattr(
        "livery.lodge._host.down_host", lambda _t: ["  mixed-host: host stopped"]
    )
    monkeypatch.setattr(
        "livery.lodge._docker.down_docker",
        lambda _t: ["  mixed-host: containers stopped"],
    )
    down_lines = lifecycle_mod.down("mixed-host")
    assert "containers stopped" in "\n".join(down_lines)

    # _check_checkout_clean catches git.GitError from git.unpushed.
    co = tmp_path / "co-unpushed-err"
    (co / ".git").mkdir(parents=True)
    mixed.write_meta({"checkout": str(co)})
    monkeypatch.setattr(git, "dirty_paths", lambda _p: [])

    def _raise_git_err(_p: Path) -> list[str]:
        raise git.GitError("no upstream")

    monkeypatch.setattr(git, "unpushed", _raise_git_err)
    lifecycle_mod._check_checkout_clean(mixed)

    # remove() nonexistent lodge + purge_caches=True.
    rm_ghost = lifecycle_mod.remove("does-not-exist", purge_caches=True)
    assert any("no such lodge" in line for line in rm_ghost)
    assert any("cache:" in line for line in rm_ghost)

    # remove() lodge with empty URL (skips workshop-config cleanup).
    no_url = lodge("no-url-rm")
    no_url.write_meta({"name": "no-url-rm", "mode": "host", "forge": "gitea"})
    rm_no_url = lifecycle_mod.remove("no-url-rm", force=True)
    assert any("removed" in line for line in rm_no_url)

    # remove() with non-empty workshop-config parent (rmdir raises OSError).
    with_sibling = lodge("wc-sibling")
    with_sibling.write_meta(
        {
            "name": "wc-sibling",
            "mode": "host",
            "forge": "gitea",
            "url": "http://localhost:52302",
            "org": "livery",
        }
    )
    wc_dir = workshop_config_cache_dir(
        host_qualifier("http://localhost:52302"), "livery"
    )
    wc_dir.mkdir(parents=True)
    (wc_dir / "config.toml").write_text("x = 1\n", encoding="utf-8")
    (wc_dir.parent / "keep-me.txt").write_text("stay\n", encoding="utf-8")
    rm_sib = lifecycle_mod.remove("wc-sibling", force=True)
    assert any("removed" in line for line in rm_sib)
    assert (wc_dir.parent / "keep-me.txt").is_file()

    # remove() when remove_tree leaves files behind fails.
    stuck = lodge("stuck-rm")
    stuck.write_meta({"name": "stuck-rm", "mode": "host", "forge": "gitea"})
    monkeypatch.setattr(lifecycle_mod, "remove_tree", lambda _p: ["/stuck: busy"])
    with pytest.raises(Failed, match="is not removed whole"):
        lifecycle_mod.remove("stuck-rm", force=True)
    monkeypatch.undo()
    _setup_data_root(tmp_path, monkeypatch)

    # _host_log_files missing gitea.log and runner dir without runner.log.
    log_lodge = lodge("log-cov")
    log_lodge.write_meta({"name": "log-cov", "mode": "host", "forge": "gitea"})
    (log_lodge.runners_dir / "01").mkdir(parents=True)
    assert lifecycle_mod._host_log_files(log_lodge, "forge") == []
    assert lifecycle_mod._host_log_files(log_lodge, "runner") == []

    # lodge_logs(follow=True): read_bytes OSError, unchanged size, interrupt.
    gitea_log = log_lodge.gitea_dir / "gitea.log"
    gitea_log.parent.mkdir(parents=True)
    gitea_log.write_text("line1\n", encoding="utf-8")
    sleep_calls = [0]
    orig_read_bytes = Path.read_bytes

    def _sleep_script(_sec: float) -> None:
        sleep_calls[0] += 1
        if sleep_calls[0] >= 3:
            raise KeyboardInterrupt

    def _flaky_read_bytes(self: Path) -> bytes:
        if self == gitea_log and sleep_calls[0] == 1:
            raise OSError("rotated")
        return orig_read_bytes(self)

    monkeypatch.setattr(time, "sleep", _sleep_script)
    monkeypatch.setattr(Path, "read_bytes", _flaky_read_bytes)
    assert lifecycle_mod.lodge_logs("log-cov", service="forge", follow=True) == []
    assert sleep_calls[0] == 3

    # credential_helper: action != "get" and missing/tokenless lodge.
    out = io.StringIO()
    lifecycle_mod.credential_helper(
        "log-cov", action="store", stdin=io.StringIO(""), stdout=out
    )
    assert out.getvalue() == ""
    lifecycle_mod.credential_helper(
        "log-cov", action="get", stdin=io.StringIO("host=localhost:52301\n"), stdout=out
    )
    assert out.getvalue() == ""


# --- _docker.py --------------------------------------------------------------


def test_docker_helpers_images_run_factory_http_and_compose(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover image overrides, _default_docker_run, factory, _http_ok, compose."""
    _setup_data_root(tmp_path, monkeypatch)

    # Image overrides & x86_64 gitlab_image.
    monkeypatch.setenv("LODGE_GITEA_IMAGE", "custom/gitea:1")
    assert docker_mod.gitea_image() == "custom/gitea:1"
    monkeypatch.setenv("GITLAB_IMAGE", "custom/gitlab:1")
    assert docker_mod.gitlab_image() == "custom/gitlab:1"
    monkeypatch.delenv("GITLAB_IMAGE")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    assert docker_mod.gitlab_image() == "gitlab/gitlab-ce:latest"

    # _default_docker_run without docker binary and with docker binary.
    monkeypatch.setattr(shutil, "which", lambda _n: None)
    res_missing = docker_mod._default_docker_run(["info"])
    assert res_missing.code == 127

    monkeypatch.setattr(shutil, "which", lambda _n: "/usr/bin/docker")
    monkeypatch.setattr(
        "livery.lodge._docker.footman.run",
        lambda argv, **_kw: Result(code=0, stdout=" ".join(argv), stderr=""),
    )
    res_ok = docker_mod._default_docker_run(["info"])
    assert res_ok.code == 0 and "/usr/bin/docker info" in res_ok.stdout

    # _docker_forge_factory for both gitea and gitlab.
    assert isinstance(
        docker_mod._docker_forge_factory("gitlab", "http://localhost:5001", "t"),
        GitlabForge,
    )
    assert isinstance(
        docker_mod._docker_forge_factory("gitea", "http://localhost:5001", "t"),
        GiteaForge,
    )

    # _http_ok 200, 500, and URLError.
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *_a, **_kw: _FakeHTTPResp(200)
    )
    assert docker_mod._http_ok("http://localhost:5001") is True
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *_a, **_kw: _FakeHTTPResp(500)
    )
    assert docker_mod._http_ok("http://localhost:5001") is False

    def _raise_urlerr(*_a: Any, **_kw: Any) -> Any:
        raise urllib.error.URLError("down")

    monkeypatch.setattr(urllib.request, "urlopen", _raise_urlerr)
    assert docker_mod._http_ok("http://localhost:5001") is False

    # render_compose_yaml: gitlab container runner, version arg, empty volumes.
    target = lodge("compose-edges")
    gl_spec = RunnerSpec(
        kind="container",
        arch="linux-arm64",
        emulated=False,
        raw="container:linux-arm64",
    )
    gl_yaml = docker_mod.render_compose_yaml(
        target,
        forge_kind="gitlab",
        include_forge=True,
        port=52400,
        public_host="localhost",
        container_runners=[(1, gl_spec, "compose-edges-linux-arm64-01")],
        gitlab_runner_version="19.2.0",
    )
    assert "GITLAB_RUNNER_VERSION: 19.2.0" in gl_yaml
    assert 'entrypoint: ["gitlab-runner"]' in gl_yaml
    assert "GITEA_INSTANCE_URL" not in gl_yaml
    assert "/etc/gitlab-runner" in gl_yaml

    empty_yaml = docker_mod.render_compose_yaml(
        target,
        forge_kind="gitea",
        include_forge=False,
        port=52400,
        public_host="localhost",
        container_runners=[],
    )
    assert "volumes:" not in empty_yaml

    # any_container_runner helper.
    assert docker_mod.any_container_runner([gl_spec]) is True
    assert (
        docker_mod.any_container_runner(
            [RunnerSpec(kind="host", arch="macos-arm64", emulated=False, raw="host")]
        )
        is False
    )


def test_docker_wait_bootstrap_runners_and_container_helpers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover health wait, docker bootstraps, gitlab runners, host-forge runners."""
    _setup_data_root(tmp_path, monkeypatch)
    target = lodge("dk-helpers")
    target.directory.mkdir(parents=True)

    # _wait_for_health timeout for gitea and gitlab.
    monkeypatch.setattr(docker_mod, "HTTP_OK", lambda *_a, **_kw: False)
    monkeypatch.setattr(docker_mod, "GITEA_HEALTH_TIMEOUT", 0.05)
    monkeypatch.setattr(docker_mod, "GITLAB_HEALTH_TIMEOUT", 0.05)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    ticks_gt = iter([0.0, 0.01, 1.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks_gt))
    with pytest.raises(Failed, match="did not answer /api/healthz"):
        docker_mod._wait_for_health(
            "http://localhost:52500", forge_kind="gitea", lodge_name="dk"
        )
    ticks_gl = iter([0.0, 0.01, 1.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks_gl))
    with pytest.raises(Failed, match="did not answer /-/readiness"):
        docker_mod._wait_for_health(
            "http://localhost:52500", forge_kind="gitlab", lodge_name="dk"
        )
    monkeypatch.undo()
    _setup_data_root(tmp_path, monkeypatch)
    target = lodge("dk-helpers")

    # _bootstrap_docker_gitea: existing valid token, create fail, mint fail.
    target.write_secrets({"FORGE_TOKEN": "existing-gt"})
    monkeypatch.setattr(docker_mod, "HTTP_OK", lambda *_a, **_kw: True)
    assert (
        docker_mod._bootstrap_docker_gitea(target, "http://localhost:52501")
        == "existing-gt"
    )

    monkeypatch.setattr(docker_mod, "HTTP_OK", lambda *_a, **_kw: False)
    monkeypatch.setattr(
        docker_mod,
        "DOCKER_RUN",
        lambda *_a, **_kw: Result(code=1, stdout="", stderr="create err"),
    )
    with pytest.raises(Failed, match="docker gitea admin creation failed"):
        docker_mod._bootstrap_docker_gitea(target, "http://localhost:52501")

    monkeypatch.setattr(
        docker_mod,
        "DOCKER_RUN",
        lambda args, **_kw: Result(
            code=1 if "generate-access-token" in args else 0,
            stdout="",
            stderr="mint err",
        ),
    )
    with pytest.raises(Failed, match="docker gitea token mint failed"):
        docker_mod._bootstrap_docker_gitea(target, "http://localhost:52501")

    # _bootstrap_docker_gitlab: existing valid token and mint failure.
    monkeypatch.setattr(docker_mod, "HTTP_OK", lambda *_a, **_kw: True)
    assert (
        docker_mod._bootstrap_docker_gitlab(target, "http://localhost:52501")
        == "existing-gt"
    )
    monkeypatch.setattr(docker_mod, "HTTP_OK", lambda *_a, **_kw: False)
    monkeypatch.setattr(
        docker_mod,
        "DOCKER_RUN",
        lambda *_a, **_kw: Result(code=1, stdout="", stderr="rails boom"),
    )
    with pytest.raises(Failed, match="gitlab PAT mint failed"):
        docker_mod._bootstrap_docker_gitlab(target, "http://localhost:52501")

    # _start_host_gitlab_runner: alive, register fail, no concurrent=1, docker.
    exe = tmp_path / "gitlab-runner"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    spec = RunnerSpec(kind="host", arch="macos-arm64", emulated=False, raw="host")
    r1 = target.runner_dir(1)
    r1.mkdir(parents=True)
    (r1 / "runner.pid").write_text("51001\n", encoding="utf-8")
    monkeypatch.setattr(docker_mod, "ALIVE", lambda pid: pid == 51001)
    assert docker_mod._start_host_gitlab_runner(
        target, exe, 1, "http://localhost:52501", "reg", spec
    ) == ("dk-helpers-macos-arm64-01", 51001)

    monkeypatch.setattr(docker_mod, "ALIVE", lambda _p: False)
    monkeypatch.setattr(
        "livery.lodge._docker.footman.run",
        lambda *_a, **_kw: Result(code=1, stdout="", stderr="reg fail"),
    )
    with pytest.raises(
        Failed, match="gitlab-runner dk-helpers-macos-arm64-01 registration failed"
    ):
        docker_mod._start_host_gitlab_runner(
            target, exe, 1, "http://localhost:52501", "reg", spec
        )

    def _reg_no_concurrent(argv: list[str], **_kw: Any) -> Result:
        cfg = Path(argv[argv.index("--config") + 1])
        cfg.write_text(
            'concurrent = 8\n[[runners]]\n  url = "http://localhost/"\n',
            encoding="utf-8",
        )
        return Result(code=0, stdout="", stderr="")

    spawned_kw: list[dict[str, Any]] = []

    def _record_gl_spawn(_argv: Any, **kw: Any) -> int:
        spawned_kw.append(kw)
        return 51002

    monkeypatch.setattr("livery.lodge._docker.footman.run", _reg_no_concurrent)
    monkeypatch.setattr(docker_mod, "SPAWN", _record_gl_spawn)
    _, pid2 = docker_mod._start_host_gitlab_runner(
        target, exe, 1, "http://localhost:52501", "reg", spec, with_docker=True
    )
    assert pid2 == 51002 and spawned_kw[-1]["allow_docker"] is True

    # _register_container_gitlab_runner: already registered, register ok, register fail.
    monkeypatch.setattr(
        docker_mod,
        "DOCKER_RUN",
        lambda *_a, **_kw: Result(
            code=0, stdout='url = "http://gitlab:52501/"\n', stderr=""
        ),
    )
    docker_mod._register_container_gitlab_runner(
        target, "runner-01", port=52501, registration_token="tok"
    )

    calls: list[list[str]] = []

    def _reg_ok(args: list[str], **_kw: Any) -> Result:
        calls.append(list(args))
        return Result(code=0, stdout="", stderr="")

    monkeypatch.setattr(docker_mod, "DOCKER_RUN", _reg_ok)
    docker_mod._register_container_gitlab_runner(
        target, "runner-01", port=52501, registration_token="tok"
    )
    assert any("register" in c for c in calls)

    monkeypatch.setattr(
        docker_mod,
        "DOCKER_RUN",
        lambda args, **_kw: Result(
            code=1 if "register" in args else 0, stdout="", stderr="gl reg fail"
        ),
    )
    with pytest.raises(
        Failed, match="container gitlab-runner runner-01 registration failed"
    ):
        docker_mod._register_container_gitlab_runner(
            target, "runner-01", port=52501, registration_token="tok"
        )

    # up_container_runners_for_host_forge: empty runners & compose failure.
    docker_mod.up_container_runners_for_host_forge(
        target,
        forge_kind="gitea",
        port=52501,
        public_host="localhost",
        registration="tok",
        container_runners=[],
    )
    c_spec = RunnerSpec(
        kind="container",
        arch="linux-arm64",
        emulated=False,
        raw="container:linux-arm64",
    )
    monkeypatch.setattr(
        docker_mod,
        "DOCKER_RUN",
        lambda args, **_kw: Result(
            code=0 if args[0] == "info" else 1, stdout="ok", stderr="up err"
        ),
    )
    with pytest.raises(Failed, match="container runner startup failed"):
        docker_mod.up_container_runners_for_host_forge(
            target,
            forge_kind="gitea",
            port=52501,
            public_host="localhost",
            registration="tok",
            container_runners=[(1, c_spec, "dk-linux-arm64-01")],
        )


def test_docker_up_down_remove_restart_summary_and_logs_edges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover up_docker, down_docker, remove_docker_resources, restart, and logs."""
    _setup_data_root(tmp_path, monkeypatch)
    monkeypatch.setattr(docker_mod, "this_host", lambda: "macos-arm64")
    monkeypatch.setattr(host_mod, "this_host", lambda: "macos-arm64")
    monkeypatch.setattr(runners_mod, "this_host", lambda: "macos-arm64")
    monkeypatch.setattr(runners_mod, "HOST_DOCKER_INTERNAL_RESOLVES", lambda: False)

    fake_exe = tmp_path / "runner-bin"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(
        docker_mod,
        "SYNC_TOOLS",
        lambda _t, *, tools, **_kw: dict.fromkeys(tools, "1.0.0"),
    )
    monkeypatch.setattr(docker_mod, "BINARY", lambda _t, _n, **_kw: fake_exe)
    monkeypatch.setattr(docker_mod, "HTTP_OK", lambda *_a, **_kw: True)

    def refused(*_a: Any, **_kw: Any) -> Any:
        raise urllib.error.URLError(ConnectionRefusedError())

    monkeypatch.setattr(urllib.request, "urlopen", refused)
    monkeypatch.setattr(docker_mod, "ALIVE", lambda _p: False)
    monkeypatch.setattr(docker_mod, "SPAWN", lambda *_a, **_kw: 52001)
    monkeypatch.setattr(docker_mod, "STOP", lambda _p, **_kw: True)
    monkeypatch.setattr(docker_mod, "port_in_use", lambda _p, host="127.0.0.1": False)
    monkeypatch.setattr(
        docker_mod, "start_preview", lambda _t: ("http://localhost:52999", 52999, 52099)
    )
    monkeypatch.setattr(docker_mod, "stop_preview", lambda _t: [])
    monkeypatch.setattr(host_mod, "ALIVE", lambda _p: False)
    monkeypatch.setattr(host_mod, "SPAWN", lambda *_a, **_kw: 52002)
    monkeypatch.setattr(
        "livery.lodge._host.footman.run",
        lambda argv, **kw: (
            (kw["cwd"] / ".runner").write_text("{}", encoding="utf-8")
            if "register" in argv and isinstance(kw.get("cwd"), Path)
            else None,
            Result(code=0, stdout="ok\n", stderr=""),
        )[1],
    )

    def _ok_docker(args: list[str], **_kw: Any) -> Result:
        if args[0] == "info":
            return Result(code=0, stdout="29.0\n", stderr="")
        if "generate-access-token" in args:
            return Result(code=0, stdout="tok-dk\n", stderr="")
        return Result(code=0, stdout="ok\n", stderr="")

    monkeypatch.setattr(docker_mod, "DOCKER_RUN", _ok_docker)
    monkeypatch.setattr(docker_mod, "FORGE_FACTORY", lambda _k, _u, _t: FakeForge())

    # 1. Leftover files without lodge.toml refuses.
    leftover = lodge("dk-leftover")
    leftover.directory.mkdir(parents=True)
    (leftover.directory / "junk").write_text("x", encoding="utf-8")
    with pytest.raises(Failed, match=r"holds leftover files without lodge\.toml"):
        docker_mod.up_docker(
            leftover,
            forge_kind="gitea",
            specs=parse_runners("host", native_host="macos-arm64"),
            push_config=False,
        )

    # 2. Docker Gitea + host runner + explicit port + seed_config=False.
    gt_host = lodge("dk-gt-host")
    docker_mod.up_docker(
        gt_host,
        forge_kind="gitea",
        specs=parse_runners("host", native_host="macos-arm64"),
        port=52601,
        seed_config=False,
        push_config=False,
    )
    assert gt_host.port == 52601

    # 3. Docker GitLab + container runner (covers lines 778-789 happy path).
    gl_c = lodge("dk-gl-c")
    docker_mod.up_docker(
        gl_c,
        forge_kind="gitlab",
        specs=parse_runners("container:linux-arm64", native_host="macos-arm64"),
        push_config=False,
    )
    assert gl_c.exists

    # 4. up_docker error paths:
    # 4a. forge container fails to start.
    monkeypatch.setattr(
        docker_mod,
        "DOCKER_RUN",
        lambda args, **_kw: Result(
            code=0 if args[0] == "info" else 1, stdout="", stderr="forge start err"
        ),
    )
    with pytest.raises(Failed, match="gitea container failed to start"):
        docker_mod.up_docker(
            lodge("dk-e1"),
            forge_kind="gitea",
            specs=parse_runners("host", native_host="macos-arm64"),
            push_config=False,
        )

    # 4b. admin org seeding ForgeError.
    monkeypatch.setattr(docker_mod, "DOCKER_RUN", _ok_docker)

    class _FailOrgForge(FakeForge):
        @property
        def admin(self) -> Any:
            raise ForgeError("org fail")

    monkeypatch.setattr(docker_mod, "FORGE_FACTORY", lambda _k, _u, _t: _FailOrgForge())
    with pytest.raises(Failed, match="admin org seeding failed"):
        docker_mod.up_docker(
            lodge("dk-e2"),
            forge_kind="gitea",
            specs=parse_runners("host", native_host="macos-arm64"),
            push_config=False,
        )

    # 4c. runner_registration_token ForgeError for gitea/gitlab/host runners.
    class _FailTokAdmin:
        def ensure_org(self, _org: str) -> None:
            return None

        def runner_registration_token(self) -> str:
            raise ForgeError("token fail")

    class _FailTokForge(FakeForge):
        @property
        def admin(self) -> Any:
            return _FailTokAdmin()

    monkeypatch.setattr(docker_mod, "FORGE_FACTORY", lambda _k, _u, _t: _FailTokForge())
    with pytest.raises(Failed, match="runner token mint failed"):
        docker_mod.up_docker(
            lodge("dk-e3"),
            forge_kind="gitea",
            specs=parse_runners("container:linux-arm64", native_host="macos-arm64"),
            push_config=False,
        )
    with pytest.raises(Failed, match="gitlab runner token failed"):
        docker_mod.up_docker(
            lodge("dk-e4"),
            forge_kind="gitlab",
            specs=parse_runners("container:linux-arm64", native_host="macos-arm64"),
            push_config=False,
        )
    with pytest.raises(Failed, match="runner token mint failed"):
        docker_mod.up_docker(
            lodge("dk-e5"),
            forge_kind="gitea",
            specs=parse_runners("host", native_host="macos-arm64"),
            push_config=False,
        )

    # 4d. container runners compose up failure.
    monkeypatch.setattr(docker_mod, "FORGE_FACTORY", lambda _k, _u, _t: FakeForge())
    monkeypatch.setattr(
        docker_mod,
        "DOCKER_RUN",
        lambda args, **_kw: Result(
            code=1 if "--build" in args else 0,
            stdout="tok\n" if "generate-access-token" in args else "29.0\n",
            stderr="runner up fail",
        ),
    )
    with pytest.raises(Failed, match="container runners failed to start"):
        docker_mod.up_docker(
            lodge("dk-e6"),
            forge_kind="gitea",
            specs=parse_runners("container:linux-arm64", native_host="macos-arm64"),
            push_config=False,
        )

    # 5. Stale PID, down_docker with no compose.yaml, and stop error.
    stale_lodge = lodge("dk-stale")
    stale_lodge.write_meta({"name": "dk-stale", "mode": "docker", "forge": "gitea"})
    r1 = stale_lodge.runner_dir(1)
    r1.mkdir(parents=True)
    (r1 / "runner.pid").write_text("59998\n", encoding="utf-8")
    assert docker_mod.down_docker(stale_lodge) == ["  dk-stale: nothing was running"]
    assert not (r1 / "runner.pid").exists()

    (stale_lodge.directory / "compose.yaml").write_text(
        "services: {}\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        docker_mod,
        "DOCKER_RUN",
        lambda *_a, **_kw: Result(code=1, stdout="", stderr="stop fail"),
    )
    with pytest.raises(Failed, match="docker compose stop failed"):
        docker_mod.down_docker(stale_lodge)

    # 6. remove_docker_resources: win32 builds cleanup, no compose, down fail.
    win_rm = lodge("dk-win-rm")
    win_rm.write_meta({"name": "dk-win-rm", "mode": "docker", "forge": "gitlab"})
    h1 = win_rm.runner_dir(1)
    h1.mkdir(parents=True)
    h2 = win_rm.runner_dir(2)
    h2.mkdir(parents=True)
    (win_rm.runners_dir / "note.txt").write_text("ignore\n", encoding="utf-8")
    monkeypatch.setattr(sys, "platform", "win32")
    ext1 = docker_mod._gitlab_builds_dir(h1)
    ext1.mkdir(parents=True, exist_ok=True)
    (ext1 / "artifact.txt").write_text("x", encoding="utf-8")
    # h2's external builds dir does not exist; no compose.yaml either.
    assert docker_mod.remove_docker_resources(win_rm) == []
    assert not ext1.exists()
    monkeypatch.setattr(sys, "platform", "darwin")

    (win_rm.directory / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    with pytest.raises(Failed, match="docker compose down failed"):
        docker_mod.remove_docker_resources(win_rm)

    # 7. restart_runners_docker: out-of-range, dead PID, missing, compose fail.
    with pytest.raises(Failed, match="runner 99 is not registered"):
        docker_mod.restart_runners_docker(gt_host, runner=99)

    # gt_host has host gitea runner 01 with dead PID.
    res_gt = docker_mod.restart_runners_docker(gt_host)
    assert any("restarted (pid 52002)" in line for line in res_gt)

    # Runners recorded in meta, no host files, no compose.yaml -> fails.
    ghost_r = lodge("dk-ghost-r")
    ghost_r.write_meta(
        {
            "name": "dk-ghost-r",
            "mode": "docker",
            "forge": "gitea",
            "runners": ["container:linux-arm64"],
            "labels": ["dk-ghost-r-linux-arm64-01"],
        }
    )
    with pytest.raises(Failed, match="no runners registered"):
        docker_mod.restart_runners_docker(ghost_r)

    # Compose restart failure.
    (ghost_r.directory / "compose.yaml").write_text(
        "services:\n  runner-01:\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        docker_mod,
        "DOCKER_RUN",
        lambda *_a, **_kw: Result(code=1, stdout="", stderr="restart err"),
    )
    with pytest.raises(Failed, match="docker compose restart runner-01 failed"):
        docker_mod.restart_runners_docker(ghost_r)

    # 8. docker_running_summary when ps fails.
    assert docker_mod.docker_running_summary(ghost_r) == "0/0 service(s) running"

    # 9. docker_logs: no compose, follow=True, empty runners, and error.
    no_comp = lodge("dk-nocomp")
    no_comp.write_meta({"name": "dk-nocomp", "mode": "docker", "forge": "gitea"})
    assert docker_mod.docker_logs(no_comp) == []

    (no_comp.directory / "compose.yaml").write_text(
        "services:\n  gitea:\n", encoding="utf-8"
    )
    assert docker_mod.docker_logs(no_comp, service="runner") == []

    seen_log_args: list[list[str]] = []

    def _ok_logs(args: list[str], **_kw: Any) -> Result:
        seen_log_args.append(list(args))
        return Result(code=0, stdout="log-line\n", stderr="")

    monkeypatch.setattr(docker_mod, "DOCKER_RUN", _ok_logs)
    assert docker_mod.docker_logs(no_comp, service="all", follow=True) == ["log-line"]
    assert "-f" in seen_log_args[-1]

    monkeypatch.setattr(
        docker_mod,
        "DOCKER_RUN",
        lambda *_a, **_kw: Result(code=1, stdout="", stderr="logs err"),
    )
    with pytest.raises(Failed, match="docker compose logs failed"):
        docker_mod.docker_logs(no_comp, service="all")


def test_ensure_gitlab_runner_tags_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    """_ensure_gitlab_runner_tags handles non-lists, bad items, and tag overflow."""
    import io
    import json
    import urllib.request

    from livery.lodge import _docker as docker_mod

    puts: list[tuple[str, dict[str, Any]]] = []
    payloads: list[bytes] = [
        b'{"error": "unexpected"}',
        json.dumps(["bad", {"name": "no-id"}, {"id": 11}, {"id": 22}]).encode("utf-8"),
    ]

    class _Resp(io.BytesIO):
        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *_exc: object) -> None:
            self.close()

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 10) -> _Resp:
        assert timeout == 10
        if req.get_method() == "PUT":
            raw = req.data if isinstance(req.data, bytes) else b"{}"
            puts.append((req.full_url, json.loads(raw.decode("utf-8"))))
            return _Resp(b"{}")
        return _Resp(payloads.pop(0))

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    # First call: JSON dict (isinstance(runners, list) is False).
    docker_mod._ensure_gitlab_runner_tags("http://gl.test/", "tok", ("r-01",))
    assert puts == []

    # Second call: list with invalid items + idx < len(labels) and idx >= len(labels).
    docker_mod._ensure_gitlab_runner_tags("http://gl.test/", "tok", ("r-01",))
    assert len(puts) == 2
    assert puts[0] == (
        "http://gl.test/api/v4/runners/11",
        {"tag_list": ["r-01", "ubuntu-latest"], "run_untagged": True},
    )
    assert puts[1] == (
        "http://gl.test/api/v4/runners/22",
        {"tag_list": ["r-01", "ubuntu-latest"], "run_untagged": True},
    )
