"""Refusal-first tests for Docker mode, runner specs, GitLab lodges, and concurrency."""

from __future__ import annotations

import socket
import stat
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from livery.footman import Failed, Result
from livery.forge.testing import FakeForge
from livery.lodge import _docker as docker_mod
from livery.lodge import _host as host_mod
from livery.lodge import _lifecycle as lifecycle_mod
from livery.lodge import _preview as preview_mod
from livery.lodge import _proc as proc_mod
from livery.lodge import _runners as runners_mod
from livery.lodge._docker import (
    compose_project,
    ensure_docker_available,
    gitea_image,
    render_compose_yaml,
)
from livery.lodge._lifecycle import config_text, describe, down, remove, restart, up
from livery.lodge._paths import host_qualifier, lodge, workshop_config_cache_dir
from livery.lodge._runners import (
    RunnerSpec,
    forge_bind_and_public_host,
    needs_mixed_networking,
    parse_runners,
)


@pytest.fixture
def docker_lodge_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[FakeForge, list[list[str]], list[int]]:
    """Isolate data_dir, docker CLI calls, process spawning, and Forge clients."""
    data_root = tmp_path / "data"
    wc_cache = tmp_path / "wc-cache"
    monkeypatch.setenv("WORKSHOP_CONFIG_CACHE_DIR", str(wc_cache))
    monkeypatch.setattr("livery.lodge._paths.data_dir", lambda: data_root)
    monkeypatch.setattr("livery.lodge._tools.data_dir", lambda: data_root)
    monkeypatch.setattr(runners_mod, "this_host", lambda: "macos-arm64")
    monkeypatch.setattr(runners_mod, "DOCKER_BRIDGE_IP", lambda: "")
    monkeypatch.setattr(host_mod, "this_host", lambda: "macos-arm64")
    monkeypatch.setattr(docker_mod, "this_host", lambda: "macos-arm64")

    fake_forge = FakeForge()
    docker_calls: list[list[str]] = []
    alive_pids: set[int] = set()
    spawned: list[int] = []
    next_pid = [50000]

    def _fake_docker(
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        timeout: float = 600.0,
    ) -> Result:
        del env, timeout
        docker_calls.append(list(args))
        if args and args[0] == "info":
            return Result(code=0, stdout="29.6.2\n", stderr="")
        if "generate-access-token" in args:
            return Result(code=0, stdout="gitea-docker-tok-123\n", stderr="")
        if "ps" in args:
            return Result(code=0, stdout="running\nrunning\n", stderr="")
        return Result(code=0, stdout="ok\n", stderr="")

    def _fake_sync_tools(_target: Any, *, tools: Any, **_kwargs: Any) -> dict[str, str]:
        return {str(name): "1.0.0" for name in tools}

    def _fake_binary(_target: Any, name: str, **_kwargs: Any) -> Path:
        exe = tmp_path / "bin" / name
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_text("#!/bin/sh\n", encoding="utf-8")
        return exe

    def _fake_spawn(_argv: Any, *, cwd: Path, log: Path, **_kwargs: Any) -> int:
        del cwd
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("started\n", encoding="utf-8")
        next_pid[0] += 1
        pid = next_pid[0]
        alive_pids.add(pid)
        spawned.append(pid)
        return pid

    def _fake_alive(pid: int) -> bool:
        return pid in alive_pids

    def _fake_stop(pid: int, **_kwargs: Any) -> bool:
        alive_pids.discard(pid)
        return True

    def _fake_footman_run(argv: list[str], **kwargs: Any) -> Result:
        cwd = kwargs.get("cwd")
        if "register" in argv and isinstance(cwd, Path):
            if "--config" in argv:
                cfg_path = Path(argv[argv.index("--config") + 1])
                cfg_path.write_text(
                    'concurrent = 1\n[[runners]]\n  url = "http://localhost/"\n',
                    encoding="utf-8",
                )
            else:
                (cwd / ".runner").write_text('{"id": 1}\n', encoding="utf-8")
        if "generate-access-token" in argv:
            return Result(code=0, stdout="host-gitea-tok\n", stderr="")
        return Result(code=0, stdout="ok\n", stderr="")

    monkeypatch.setattr(docker_mod, "DOCKER_RUN", _fake_docker)
    monkeypatch.setattr(docker_mod, "HTTP_OK", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        docker_mod, "FORGE_FACTORY", lambda _kind, _url, _tok: fake_forge
    )
    monkeypatch.setattr(docker_mod, "SYNC_TOOLS", _fake_sync_tools)
    monkeypatch.setattr(docker_mod, "BINARY", _fake_binary)
    monkeypatch.setattr(docker_mod, "SPAWN", _fake_spawn)
    monkeypatch.setattr(docker_mod, "ALIVE", _fake_alive)
    monkeypatch.setattr(docker_mod, "STOP", _fake_stop)
    monkeypatch.setattr("livery.lodge._docker.footman.run", _fake_footman_run)

    monkeypatch.setattr(host_mod, "SYNC_TOOLS", _fake_sync_tools)
    monkeypatch.setattr(host_mod, "BINARY", _fake_binary)
    monkeypatch.setattr(host_mod, "SPAWN", _fake_spawn)
    monkeypatch.setattr(host_mod, "ALIVE", _fake_alive)
    monkeypatch.setattr(host_mod, "STOP", _fake_stop)
    monkeypatch.setattr(host_mod, "HEALTHY", lambda _url: True)
    monkeypatch.setattr(host_mod, "TOKEN_WORKS", lambda _url, tok: bool(tok))
    monkeypatch.setattr(host_mod, "FORGE_FACTORY", lambda _url, _tok: fake_forge)
    monkeypatch.setattr("livery.lodge._host.footman.run", _fake_footman_run)

    monkeypatch.setattr(lifecycle_mod, "ALIVE", _fake_alive)
    monkeypatch.setattr(proc_mod, "ALIVE", _fake_alive)
    monkeypatch.setattr(preview_mod, "SPAWN", _fake_spawn)
    monkeypatch.setattr(preview_mod, "ALIVE", _fake_alive)
    monkeypatch.setattr(preview_mod, "STOP", _fake_stop)
    monkeypatch.setattr(preview_mod, "HEALTHY", lambda _url: True)

    # GitLab's runner tags are asked for over HTTP. Nobody listens on the
    # port, and Windows takes two seconds to say so for each address.
    def refused(*_a: Any, **_kw: Any) -> Any:
        raise urllib.error.URLError(ConnectionRefusedError())

    monkeypatch.setattr(urllib.request, "urlopen", refused)
    return fake_forge, docker_calls, spawned


# --- Refusals first ----------------------------------------------------------


def test_refuses_missing_docker_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        docker_mod,
        "DOCKER_RUN",
        lambda *_a, **_kw: Result(code=1, stdout="", stderr="Cannot connect to daemon"),
    )
    with pytest.raises(Failed, match="docker daemon is not reachable"):
        ensure_docker_available()


def test_refuses_rosetta_on_non_apple_silicon() -> None:
    with pytest.raises(Failed, match="requires an Apple Silicon"):
        parse_runners("host:macos-x64", native_host="linux-x64")
    with pytest.raises(Failed, match="requires an Apple Silicon"):
        parse_runners("host:macos-x64", native_host="windows-x64")
    # On an Intel Mac, host:macos-x64 is native (not emulated).
    intel = parse_runners("host:macos-x64", native_host="macos-x64")
    assert intel[0].arch == "macos-x64" and intel[0].emulated is False


def test_refuses_host_mode_gitlab_and_docker_port_collision(
    docker_lodge_env: tuple[FakeForge, list[list[str]], list[int]],
) -> None:
    del docker_lodge_env
    with pytest.raises(Failed, match="gitlab requires --mode=docker"):
        up("gl-bad", forge="gitlab", mode="host", push_config=False)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        busy = int(sock.getsockname()[1])
        with pytest.raises(Failed, match=f"port {busy} is already in use"):
            up("dk-busy", mode="docker", port=busy, push_config=False)


# --- Runner spec parsing, opt-in emulation, and mixed networking -------------


def test_runner_specs_emulation_and_networking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # On Apple Silicon (macos-arm64):
    native = parse_runners("host*2", native_host="macos-arm64")
    assert len(native) == 2
    assert all(
        s.kind == "host" and s.arch == "macos-arm64" and not s.emulated for s in native
    )
    assert native[0].cache_suffix == ""

    rosetta = parse_runners("host:macos-x64", native_host="macos-arm64")
    assert rosetta == (
        RunnerSpec(kind="host", arch="macos-x64", emulated=True, raw="host:macos-x64"),
    )
    assert rosetta[0].cache_suffix == "-macos-x64"

    # Container default matches machine arch (no forced amd64 emulation!).
    c_default = parse_runners("container", native_host="macos-arm64")
    assert c_default[0].arch == "linux-arm64"
    assert c_default[0].emulated is False

    c_x64 = parse_runners("container:linux-x64", native_host="macos-arm64")
    assert c_x64[0].emulated is True
    assert c_x64[0].docker_platform == "linux/amd64"
    assert c_x64[0].cache_suffix == "-linux-x64"

    # Pure host binds 127.0.0.1; Docker lodges publish on 127.0.0.1 only;
    # host forges with container runners bind the Docker bridge IP when
    # discoverable and fall back to 0.0.0.0 only when undiscoverable.
    assert not needs_mixed_networking("host", native)
    assert forge_bind_and_public_host("host", native) == ("127.0.0.1", "localhost")
    assert needs_mixed_networking("host", c_default)
    assert needs_mixed_networking("docker", native)
    monkeypatch.setattr(runners_mod, "HOST_DOCKER_INTERNAL_RESOLVES", lambda: True)
    assert forge_bind_and_public_host("docker", native) == (
        "127.0.0.1",
        "host.docker.internal",
    )
    assert forge_bind_and_public_host("docker", c_default) == (
        "127.0.0.1",
        "host.docker.internal",
    )
    monkeypatch.setattr(runners_mod, "DOCKER_BRIDGE_IP", lambda: "172.17.0.1")
    assert forge_bind_and_public_host("host", c_default) == (
        "172.17.0.1",
        "172.17.0.1",
    )
    monkeypatch.setattr(runners_mod, "DOCKER_BRIDGE_IP", lambda: "")
    assert forge_bind_and_public_host("host", c_default) == (
        "0.0.0.0",
        "host.docker.internal",
    )
    monkeypatch.setattr(runners_mod, "HOST_DOCKER_INTERNAL_RESOLVES", lambda: False)
    assert forge_bind_and_public_host("docker", c_default) == (
        "127.0.0.1",
        "localhost",
    )
    assert forge_bind_and_public_host("host", c_default) == ("0.0.0.0", "localhost")
    monkeypatch.setattr(runners_mod, "DOCKER_BRIDGE_IP", lambda: "172.17.0.1")
    assert forge_bind_and_public_host("host", c_default) == (
        "172.17.0.1",
        "172.17.0.1",
    )


def test_compose_yaml_omits_platform_for_native_and_sets_for_emulated(
    docker_lodge_env: tuple[FakeForge, list[list[str]], list[int]],
) -> None:
    del docker_lodge_env
    target = lodge("compose-check")
    native_spec = parse_runners("container:linux-arm64", native_host="macos-arm64")[0]
    emu_spec = parse_runners("container:linux-x64", native_host="macos-arm64")[0]

    yaml_native = render_compose_yaml(
        target,
        forge_kind="gitea",
        include_forge=True,
        port=54321,
        public_host="localhost",
        container_runners=[(1, native_spec, "compose-check-linux-arm64-01")],
        with_docker=False,
    )
    assert f"name: {compose_project('compose-check')}" in yaml_native
    assert f"image: {gitea_image()}" in yaml_native
    assert '- "127.0.0.1:54321:3000"' in yaml_native
    assert '- "54321:3000"' not in yaml_native
    assert 'GITEA__service__REQUIRE_SIGNIN_VIEW: "true"' in yaml_native
    assert "platform:" not in yaml_native
    assert "host.docker.internal:host-gateway" in yaml_native
    assert "/var/run/docker.sock" not in yaml_native

    yaml_emu = render_compose_yaml(
        target,
        forge_kind="gitea",
        include_forge=True,
        port=54321,
        public_host="localhost",
        container_runners=[(1, emu_spec, "compose-check-linux-x64-01")],
        with_docker=True,
    )
    assert "platform: linux/amd64" in yaml_emu
    assert "footman-linux-x64:/cache/footman" in yaml_emu
    assert "/var/run/docker.sock:/var/run/docker.sock" in yaml_emu


# --- Docker Gitea, GitLab + host gitlab-runner, and concurrent lodges --------


def test_docker_gitea_and_gitlab_host_runner_lifecycle(
    docker_lodge_env: tuple[FakeForge, list[list[str]], list[int]],
) -> None:
    fake_forge, docker_calls, spawned = docker_lodge_env

    # 1. Docker Gitea lodge with container runner.
    gt = up(
        "gt-dk",
        forge="gitea",
        mode="docker",
        runners="container",
        push_config=False,
    )
    assert gt.mode == "docker"
    assert gt.forge_kind == "gitea"
    assert gt.runner_labels == ("gt-dk-linux-arm64-01",)
    assert (gt.directory / "compose.yaml").is_file()
    assert fake_forge.get_repo("livery", "workshop-config") is not None
    assert "gt-dk: docker/gitea" in describe(gt)
    assert "2/2 service(s) running" in describe(gt)
    assert any(
        "container runner runner-01 restarted" in line for line in restart("gt-dk")
    )
    assert any("containers stopped" in line for line in down("gt-dk"))

    # 2. Docker GitLab lodge with native host gitlab-runner (shell executor).
    gl = up(
        "gl-smoke",
        forge="gitlab",
        mode="docker",
        runners="host",
        push_config=False,
    )
    assert gl.mode == "docker"
    assert gl.forge_kind == "gitlab"
    assert gl.runner_labels == ("gl-smoke-macos-arm64-01",)
    # gt-dk preview + gl-smoke host runner + gl-smoke preview.
    assert len(spawned) == 3
    assert 'host = "gitlab-ci"' in config_text("gl-smoke")
    assert "concurrent = 4" in (gl.runner_dir(1) / "config.toml").read_text("utf-8")
    assert (gl.runner_dir(1) / "work").is_dir()
    assert docker_mod._gitlab_builds_dir(  # pyright: ignore[reportPrivateUsage]
        gl.runner_dir(1)
    ).is_dir()

    # Restart host gitlab-runner without touching GitLab container.
    restarted = restart("gl-smoke", runner=1)
    assert any("gl-smoke-macos-arm64-01 restarted" in line for line in restarted)

    # Concurrent isolation: distinct ports, projects, and workshop-config caches.
    assert gt.port != gl.port
    assert compose_project(gt.name) != compose_project(gl.name)
    gt_wc = workshop_config_cache_dir(host_qualifier(gt.url), gt.org)
    gl_wc = workshop_config_cache_dir(host_qualifier(gl.url), gl.org)
    assert gt_wc != gl_wc
    assert gt_wc.is_dir() and gl_wc.is_dir()

    # Removing gt-dk tears down its compose volumes without disturbing gl-smoke.
    removed_gt = remove("gt-dk")
    assert any("containers and volumes removed" in line for line in removed_gt)
    assert not gt.directory.exists()
    assert gl.exists and gl_wc.is_dir()
    assert any("down" in call and "--volumes" in call for call in docker_calls)

    # Removing gl-smoke stops host gitlab-runner and tears down GitLab volumes.
    removed_gl = remove("gl-smoke")
    assert any("containers and volumes removed" in line for line in removed_gl)
    assert not gl.directory.exists()


def test_host_forge_with_mixed_container_and_rosetta_runners(
    docker_lodge_env: tuple[FakeForge, list[list[str]], list[int]],
) -> None:
    _, docker_calls, _ = docker_lodge_env
    mixed = up(
        "mixed",
        forge="gitea",
        mode="host",
        runners="host:macos-x64,container:linux-x64",
        push_config=False,
    )
    assert mixed.runner_labels == (
        "mixed-macos-x64-01",
        "mixed-linux-x64-02",
    )
    assert (mixed.directory / "compose.yaml").is_file()
    compose_body = (mixed.directory / "compose.yaml").read_text("utf-8")
    assert "http://host.docker.internal:" in compose_body
    assert "platform: linux/amd64" in compose_body
    assert any("up" in call and "runner-02" in call for call in docker_calls)
    assert "footman-macos-x64" in (mixed.runner_dir(1) / "config.yaml").read_text(
        "utf-8"
    )

    # Docker logs route through docker compose logs for forge, runner, and all.
    from livery.lodge._lifecycle import lodge_logs

    lodge_logs("mixed", service="forge", lines=20)
    assert any(
        "logs" in call and "--tail=20" in call and "gitea" in call
        for call in docker_calls
    )
    lodge_logs("mixed", service="runner", lines=10)
    assert any(
        "logs" in call and "--tail=10" in call and "runner-02" in call
        for call in docker_calls
    )

    assert any("removed" in line for line in remove("mixed"))


def test_gitlab_compose_whitelists_monitoring_and_health_falls_back_to_sign_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Docker GitLab binds loopback, uses a random password, and probes sign_in."""
    monkeypatch.setattr("livery.lodge._paths.data_dir", lambda: tmp_path / "data")
    first_lodge = lodge("gl-probe")
    second_lodge = lodge("gl-probe-two")
    compose = render_compose_yaml(
        first_lodge,
        forge_kind="gitlab",
        include_forge=True,
        port=8929,
        public_host="localhost",
        container_runners=(),
    )
    compose_two = render_compose_yaml(
        second_lodge,
        forge_kind="gitlab",
        include_forge=True,
        port=8930,
        public_host="localhost",
        container_runners=(),
    )
    assert "gitlab_rails['monitoring_whitelist'] = ['0.0.0.0/0', '::/0']" in compose
    assert '- "127.0.0.1:8929:8929"' in compose
    assert '- "8929:8929"' not in compose
    assert "livery-lodge-password" not in compose
    assert first_lodge.admin_password
    assert second_lodge.admin_password
    assert first_lodge.admin_password != second_lodge.admin_password
    assert (
        f"gitlab_rails['initial_root_password'] = '{first_lodge.admin_password}'"
        in compose
    )
    assert (
        f"gitlab_rails['initial_root_password'] = '{second_lodge.admin_password}'"
        in compose_two
    )
    if sys.platform != "win32":
        assert stat.S_IMODE(first_lodge.env_file.stat().st_mode) == 0o600

    seen: list[str] = []

    def _sign_in_only(url: str, **_kwargs: Any) -> bool:
        seen.append(url)
        return url.endswith("/users/sign_in")

    monkeypatch.setattr(docker_mod, "HTTP_OK", _sign_in_only)
    docker_mod._wait_for_health(  # pyright: ignore[reportPrivateUsage]
        "http://localhost:8929", forge_kind="gitlab", lodge_name="gl-probe"
    )
    assert seen == [
        "http://localhost:8929/-/readiness",
        "http://localhost:8929/users/sign_in",
    ]


def test_discover_docker_bridge_ip_and_docker_gitea_random_password(
    docker_lodge_env: tuple[FakeForge, list[list[str]], list[int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bridge IP discovery checks bindability and Docker Gitea uses random passwords."""
    import shutil

    _, docker_calls, _ = docker_lodge_env

    # Bridge discovery returns empty when docker is absent, fails, or IP is unbindable.
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    assert runners_mod._discover_docker_bridge_ip() == ""  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/docker")
    monkeypatch.setattr(
        "livery.lodge._runners.footman.run",
        lambda *_a, **_kw: Result(code=0, stdout="127.0.0.1\n", stderr=""),
    )
    monkeypatch.setattr(runners_mod, "_can_bind_host", lambda _ip: True)
    assert runners_mod._discover_docker_bridge_ip() == "127.0.0.1"  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(runners_mod, "_can_bind_host", lambda _ip: False)
    assert runners_mod._discover_docker_bridge_ip() == ""  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(
        "livery.lodge._runners.footman.run",
        lambda *_a, **_kw: Result(code=0, stdout="not-an-ip\n", stderr=""),
    )
    assert runners_mod._discover_docker_bridge_ip() == ""  # pyright: ignore[reportPrivateUsage]

    # Docker Gitea up writes 0o600 compose.yaml and passes per-lodge random password.
    gt = up(
        "gt-pw",
        forge="gitea",
        mode="docker",
        runners="container",
        push_config=False,
    )
    assert gt.admin_password
    assert gt.admin_password != "livery-lodge-password"
    if sys.platform != "win32":
        assert stat.S_IMODE((gt.directory / "compose.yaml").stat().st_mode) == 0o600
    create_calls = [c for c in docker_calls if "user" in c and "create" in c]
    assert create_calls
    pw_idx = create_calls[0].index("--password") + 1
    assert str(create_calls[0][pw_idx]) == gt.admin_password


def test_windows_runner_paths_git_bash_and_longpaths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows helpers format MSYS2 paths, prepend Git Bash, and enable longpaths."""
    import os
    import shutil
    import sys

    from livery.lodge import _proc as proc_mod

    monkeypatch.setattr(sys, "platform", "win32")

    assert (
        docker_mod._gitlab_runner_shell_path(  # pyright: ignore[reportPrivateUsage]
            Path("C:\\Users\\demo\\builds")
        )
        == "/c/Users/demo/builds"
    )
    short_builds = docker_mod._gitlab_builds_dir(  # pyright: ignore[reportPrivateUsage]
        tmp_path / "envs" / "very-long-lodge-name" / "runners" / "01"
    )
    assert short_builds.parent.name == "lg" and len(short_builds.name) == 8

    git_root = tmp_path / "Git"
    (git_root / "cmd").mkdir(parents=True)
    (git_root / "bin").mkdir(parents=True)
    (git_root / "usr" / "bin").mkdir(parents=True)
    git_exe = git_root / "cmd" / "git.exe"
    git_exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(shutil, "which", lambda *_a, **_kw: str(git_exe))

    env = proc_mod.daemon_environment({"PATH": r"C:\Windows\System32"})
    parts = env["PATH"].split(os.pathsep)
    assert parts[0] == str(git_root / "bin")
    assert parts[1] == str(git_root / "usr" / "bin")
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert env["GIT_CONFIG_KEY_0"] == "core.longpaths"
    assert env["GIT_CONFIG_VALUE_0"] == "true"

    # Missing git on PATH leaves PATH untouched while still setting longpaths.
    monkeypatch.setattr(shutil, "which", lambda *_a, **_kw: None)
    no_git_env = proc_mod.daemon_environment({"PATH": r"C:\Windows\System32"})
    assert no_git_env["PATH"] == r"C:\Windows\System32"
    assert no_git_env["GIT_CONFIG_COUNT"] == "1"
